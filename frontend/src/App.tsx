import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { Me } from './api';
import { addAsset, downloadTop, getConfig, getLatest, getSync, getTradfiStatus, runSync, getUiState, putUiState, refreshCandles, removeAsset, runBacktest } from './api';
import EquityChart from './components/EquityChart';
import Help from './components/Help';
import MetricsBar from './components/MetricsBar';
import MonteCarloPanel from './components/MonteCarloPanel';
import WalkForwardPanel from './components/WalkForwardPanel';
import RunsPanel from './components/RunsPanel';
import ParamsPanel from './components/ParamsPanel';
import PriceChart from './components/PriceChart';
import StatsPanel from './components/StatsPanel';
import Toasts from './components/Toasts';
import UserMenu from './components/UserMenu';
import TopPanel from './components/TopPanel';
import TradfiNowBar from './components/TradfiNowBar';
import TradesTable from './components/TradesTable';
import { CONFIG_FORMAT, LEGACY_OFF, PENDING_CONFIG_KEY, parseConfig } from './configIO';
import { downloadText, tradesCsv, tradesCsvName } from './tradesCsv';
import { fmtDate, fmtPrice, metricsStr, fmtTs, fmtUsd, signClass, tfLabel, tfSeconds } from './format';
import { HELP } from './helpTexts';
import { askNotificationPermission, isActive, notifyBrowser, useJobs } from './jobs';
import { visibleInterval } from './visibleInterval';
import { BOOK_SOURCE_NAMES, TRADFI_PREFIX, defaultTradfi, isTradfiSymbol, normalizeTradfi } from './tradfi';
import { toPlatform } from './platform';
import type { AppConfig, BacktestResult, EntryMode, Job, LatestSource, Params, PendingSignal, SavedRun, Signal, SyncStatus, TfMode, Trade, TradfiStatus, UiState } from './types';

const profileKey = (source: string, symbol: string) => `${source}|${symbol}`;

/** Что запоминаем для связки «источник + актив»: все параметры, кроме самих source/symbol, и выбранный ТФ графика. */
function splitProfile(p: Params): Partial<Params> {
  const { source: _s, symbol: _y, ...rest } = p;
  void _s;
  void _y;
  return rest;
}

/** Параметры для связки: умолчания из env, поверх них сохранённый профиль (с отбраковкой исчезнувших источников). */
function loadProfile(cfg: AppConfig, source: string, symbol: string, st: UiState): { params: Params; tf: TfMode } {
  const prof = st.profiles?.[profileKey(source, symbol)];
  const saved: Partial<Params> & { tp_pct?: number } = { ...(prof?.params ?? {}) };
  // профили старого формата хранили один тейк в tp_pct
  if (saved.tp_pct != null && !saved.tps) saved.tps = [{ pct: saved.tp_pct, share: 100 }];
  delete saved.tp_pct;
  if (saved.liq_source && !cfg.data.sources.some((s) => s.id === saved.liq_source)) delete saved.liq_source;
  const legacy = prof ? Object.fromEntries(Object.entries(LEGACY_OFF).filter(([k]) => !(k in saved))) : {};     // профиль сохранён до появления этих возможностей
  const params: Params = { ...cfg.defaults, ...legacy, ...saved, source, symbol };
  if (isTradfiSymbol(symbol)) {                                  // символ «tradfi:…» — режим TradFi со своими настройками; без базы режим выключен
    params.entry_mode = 'tradfi';
    params.tradfi = normalizeTradfi(saved.tradfi);
    const max = cfg.tradfi?.instruments.find((i) => i.symbol === symbol)?.max_leverage;
    if (max && params.leverage > max) params.leverage = max;
  } else {
    if (params.entry_mode === 'tradfi') params.entry_mode = 'deep';
    delete params.tradfi;
  }
  return { params, tf: prof?.tf ?? 'auto' };
}

const NO_TRADES: Trade[] = [];
const NO_SIGNALS: Signal[] = [];
const NO_PENDING: PendingSignal[] = [];

interface AppProps {
  me: Me;
  authEnabled: boolean;
  botUsername: string | null;
  onProfileChanged: () => void;
  onLogout: () => void;
}

/** Сколько секунд идёт текущий расчёт (обновляется 4 раза в секунду, пока active). */
function useElapsed(active: boolean): number {
  const [sec, setSec] = useState(0);
  useEffect(() => {
    if (!active) {
      setSec(0);
      return;
    }
    const t0 = Date.now();
    const id = setInterval(() => setSec(Math.floor((Date.now() - t0) / 1000)), 250);
    return () => clearInterval(id);
  }, [active]);
  return sec;
}

export default function App({ me, authEnabled, botUsername, onProfileChanged, onLogout }: AppProps) {
  const [config, setConfig] = useState<AppConfig | null>(null);
  const [params, setParams] = useState<Params | null>(null);
  const [result, setResult] = useState<BacktestResult | null>(null);
  const [loading, setLoading] = useState(false);
  const elapsed = useElapsed(loading);
  const [error, setError] = useState<string | null>(null);
  const [chartError, setChartError] = useState<string | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [selectedTop, setSelectedTop] = useState<number | null>(null);
  const [latest, setLatest] = useState<LatestSource[]>([]);
  const [sync, setSync] = useState<SyncStatus | null>(null);
  const [tab, setTab] = useState<'main' | 'top'>('main');
  const [focusKey, setFocusKey] = useState(0); // растёт при каждом явном выборе сделки: график возвращается к ней, даже если она уже выбрана
  const [showLevels, setShowLevels] = useState(true);
  const [showSkipped, setShowSkipped] = useState(false);
  const [showPending, setShowPending] = useState(true);
  const [reloadKey, setReloadKey] = useState(0);
  const [tfMode, setTfMode] = useState<TfMode>('auto');
  const [effTf, setEffTf] = useState<{ tf: number; truncated: boolean } | null>(null);
  const [tradfiStatus, setTradfiStatus] = useState<TradfiStatus | null>(null);   // режим TradFi: до какого момента дошли свечи и стакан
  const [tradfiStale, setTradfiStale] = useState(false);                          // пришли новые данные, а автопересчёт выключен
  const [tradfiAuto, setTradfiAuto] = useState(true);                             // пересчитывать само, когда приходят новые данные
  const [refreshKey, setRefreshKey] = useState(0);                                // растёт при автообновлении: график подтягивает новые свечи, не сбивая масштаб

  const uiState = useRef<UiState>({}); // последнее известное состояние, хранящееся на сервере
  const ready = useRef(false);
  const runSeq = useRef(0);
  const paramsRef = useRef<Params | null>(null);
  const tradfiCandles = useRef<{ symbol: string; until: number | null } | null>(null);   // до какой минуты дошли свечи в прошлый опрос: изменились — график перечитывается без пересчёта
  const tradfiVersion = useRef<string | null>(null);   // версия данных, по которым посчитан показанный результат
  const autoRef = useRef(true);
  const loadingRef = useRef(false);
  const leaving = useRef(false); // страница закрывается: прерванные запросы сохранения — не ошибка

  // ---------- сохранение выбора на сервере ----------
  const buildState = useCallback((p: Params, tf: TfMode): UiState => {
    const st = uiState.current;
    const here = { source: p.source, symbol: p.symbol };
    return {
      version: 1,
      last: here,
      // последние связки отдельно для обычных режимов и для TradFi: по ним переключается «Вход по»
      last_regular: isTradfiSymbol(p.symbol) ? st.last_regular : here,
      last_tradfi: isTradfiSymbol(p.symbol) ? here : st.last_tradfi,
      tradfi_auto: st.tradfi_auto,
      profiles: { ...(st.profiles ?? {}), [profileKey(p.source, p.symbol)]: { params: splitProfile(p), tf } },
    };
  }, []);

  const saveNow = useCallback(
    (p: Params, tf: TfMode, keepalive = false) => {
      const st = buildState(p, tf);
      uiState.current = st;
      putUiState(st, keepalive).catch((e) => {
        if (!leaving.current) console.warn('не удалось сохранить состояние', e);
      });
    },
    [buildState],
  );

  useEffect(() => {
    if (!params || !ready.current) return;
    const t = setTimeout(() => saveNow(params, tfMode), 600);
    return () => clearTimeout(t);
  }, [params, tfMode, saveNow]);

  useEffect(() => {
    // не потерять последние правки при закрытии вкладки
    const flush = () => {
      leaving.current = true;
      if (params && ready.current) saveNow(params, tfMode, true);
    };
    window.addEventListener('pagehide', flush);
    return () => window.removeEventListener('pagehide', flush);
  }, [params, tfMode, saveNow]);

  // ---------- фоновые загрузки свечей и уведомления ----------
  const onJobFinished = useCallback(
    (job: Job, restored: boolean) => {
      const ok = job.status === 'done';
      if (job.kind === 'top') {
        const partial = ok && !!job.warning;
        jobsApi.current?.push({
          kind: ok && !partial ? 'success' : 'error',
          jobId: job.id,
          text: ok
            ? `Свечи топ-коинов загружены (монет: ${job.total})${restored ? ' — пока вы были не здесь' : ''}.${partial ? ` ${job.warning}` : ''}`
            : `Не удалось скачать свечи топ-коинов: ${job.error ?? 'неизвестная ошибка'}. Повторить можно кнопкой «Скачать свечи» на вкладке «Топ-коины».`,
          action: ok ? { label: 'Открыть «Топ-коины»', onClick: () => setTab('top') } : undefined,
        });
        if (restored) return;
        notifyBrowser(ok ? 'Свечи топ-коинов загружены' : 'Ошибка загрузки свечей топ-коинов', ok ? `монет: ${job.total}` : job.error ?? '');
        if (ok) {
          setReloadKey((k) => k + 1);
          if (paramsRef.current) void runRef.current?.(paramsRef.current);       // сделки по скачанным окнам считаются заново
        }
        return;
      }
      const here = paramsRef.current?.symbol === job.symbol;
      jobsApi.current?.push({
        kind: ok ? 'success' : 'error',
        jobId: job.id,
        text: ok
          ? `Свечи ${job.symbol} загружены (${job.count.toLocaleString('ru-RU')} шт.)${restored ? ' — пока вы были не здесь' : ''}.`
          : `Не удалось скачать свечи ${job.symbol}: ${job.error ?? 'неизвестная ошибка'}. Повторить можно кнопкой «Обновить свечи».`,
        action: ok && !here && configRef.current?.data.assets.some((x) => x.symbol === job.symbol)
          ? { label: `Открыть ${job.symbol}`, onClick: () => switchRef.current?.({ symbol: job.symbol }) }
          : undefined,
      });
      if (restored) return;
      notifyBrowser(ok ? 'Свечи загружены' : 'Ошибка загрузки свечей', ok ? `${job.symbol}: ${job.count} свечей` : `${job.symbol}: ${job.error ?? ''}`);
      // данные появились на диске: обновляем список активов; если это текущий актив — перерисовываем график и пересчитываем
      getConfig().then((c) => {
        setConfig(c);
        if (ok && paramsRef.current?.symbol === job.symbol) {
          setReloadKey((k) => k + 1);
          void runRef.current?.(paramsRef.current);
        }
      }).catch(() => undefined);
    },
    [],
  );
  const jobsApi = useRef<ReturnType<typeof useJobs> | null>(null);
  const jobsState = useJobs(onJobFinished);
  jobsApi.current = jobsState;
  const { jobs, toasts, push, dismiss, track } = jobsState;
  const activeJobs = jobs.filter(isActive);
  const configRef = useRef<AppConfig | null>(null);
  const switchRef = useRef<((t: { source?: string; symbol?: string }) => void) | null>(null);
  const runRef = useRef<((p: Params, keep?: boolean) => Promise<void>) | null>(null);

  // ---------- текущие метрики и подгрузка истории ----------
  const syncSeen = useRef<Map<string, number> | null>(null);
  /** Режим TradFi: узнаём, не пришли ли в базу новые получасовые данные стакана (раз в 30 минут); пришли — пересчитываем (если включено) или говорим об этом. Минутные свечи только обновляют график. */
  const pollTradfi = useCallback(async () => {
    const p = paramsRef.current;
    if (!p || p.entry_mode !== 'tradfi') return;
    try {
      const st = await getTradfiStatus(p.symbol.slice(TRADFI_PREFIX.length));
      if (paramsRef.current?.symbol !== p.symbol) return;            // пока ждали ответ, выбрали другой инструмент
      setTradfiStatus(st);
      const known = tradfiVersion.current;
      const candles = tradfiCandles.current;
      tradfiCandles.current = { symbol: p.symbol, until: st.candles_until };
      if (known && st.version === known && candles && candles.symbol === p.symbol && candles.until !== st.candles_until && !loadingRef.current) {
        setRefreshKey((k) => k + 1);                                  // пришли минутные свечи: график подтягивает их, а стратегию пересчитывать рано — вход возможен только на новой получасовке
      }
      if (known && st.version !== known && !loadingRef.current) {
        if (autoRef.current) {
          tradfiVersion.current = st.version;                          // чтобы следующий опрос не запустил второй расчёт, пока идёт этот
          setRefreshKey((k) => k + 1);
          void runRef.current?.(p, true);
          jobsApi.current?.push({ kind: 'info', autoCloseMs: 6000, text: 'Пришла новая получасовка стакана — расчёт и график обновлены.' });
        } else {
          setTradfiStale(true);
        }
      }
    } catch {
      /* сервер временно недоступен — повторим */
    }
  }, []);
  const pollMetrics = useCallback(async () => {
    if (paramsRef.current?.entry_mode === 'tradfi') {                 // метрики Maverick и подгрузка отчётов к режиму TradFi не относятся
      await pollTradfi();
      return;
    }
    try {
      const [l, s] = await Promise.all([getLatest(), getSync()]);
      setLatest(l);
      setSync(s);
      // сервер подтянул новые сообщения: говорим об этом один раз
      const seen = syncSeen.current;
      const next = new Map(s.sources.map((x) => [x.id, x.added_total]));
      if (seen) {
        const fresh = s.sources.filter((x) => x.added_total > (seen.get(x.id) ?? 0));
        if (fresh.length) {
          const n = fresh.reduce((a, x) => a + (x.added_total - (seen.get(x.id) ?? 0)), 0);
          jobsApi.current?.push({
            kind: 'info',
            autoCloseMs: 20000,
            text: `Подгружены новые сообщения ботов (${fresh.map((x) => x.label).join(', ')}): +${n}. Чтобы учесть их в расчёте — «Пересчитать»; свечи докачайте кнопкой «Обновить свечи».`,
            action: { label: 'Пересчитать', onClick: () => paramsRef.current && void runRef.current?.(paramsRef.current) },
          });
        }
      }
      syncSeen.current = next;
    } catch {
      /* бэкенд временно недоступен — повторим */
    }
  }, [pollTradfi]);
  useEffect(() => {
    void pollMetrics();
    return visibleInterval(() => void pollMetrics(), 20000);              // в скрытой вкладке не опрашиваем; вернулись — сразу обновляем
  }, [pollMetrics]);
  useEffect(() => {
    if (params?.entry_mode === 'tradfi') void pollTradfi();       // сразу показать, до какого момента дошли данные нового инструмента
  }, [params?.symbol, params?.entry_mode, pollTradfi]);
  const onSyncNow = async () => {
    try {
      setSync(await runSync());
      setTimeout(() => void pollMetrics(), 1500);
      setTimeout(() => void pollMetrics(), 6000);
    } catch (e) {
      setError(`Не удалось запустить обновление истории: ${e instanceof Error ? e.message : e}`);
    }
  };

  // ---------- расчёт ----------
  const run = useCallback(async (p: Params, keep = false) => {
    const seq = ++runSeq.current;
    setLoading(true);
    loadingRef.current = true;
    setError(null);
    try {
      const r = await runBacktest(p);
      if (seq !== runSeq.current) return; // пока считали, пользователь переключил источник/актив
      setResult(r);
      if (!keep) {
        setSelected(null);
        setSelectedTop(null);
      }
      if (r.tradfi) {                                // версия данных, по которым посчитано: по ней опрос поймёт, что пришли новые
        tradfiVersion.current = r.tradfi.data.version;
        setTradfiStale(false);
        setTradfiStatus(r.tradfi.data.status);
      }
    } catch (e) {
      if (seq === runSeq.current) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (seq === runSeq.current) {
        setLoading(false);
        loadingRef.current = false;
      }
    }
  }, []);

  useEffect(() => {
    Promise.all([getConfig(), getUiState().catch(() => ({}) as UiState)])
      .then(([c, st]) => {
        uiState.current = st;
        setConfig(c);
        // последний выбор: источник и актив, если они всё ещё есть в конфиге
        const source = c.data.sources.some((s) => s.id === st.last?.source) ? st.last!.source! : c.defaults.source;
        const known = (sym: string) => c.symbols.includes(sym) || !!c.tradfi?.instruments.some((i) => i.symbol === sym);
        const symbol = known(st.last?.symbol ?? '') ? st.last!.symbol! : c.defaults.symbol;
        setTradfiAuto(st.tradfi_auto ?? true);
        const { params: p, tf } = loadProfile(c, source, symbol, st);
        setParams(p);
        setTfMode(tf);
        ready.current = true;
        void run(p);
      })
      .catch((e) => setError(`Не удалось связаться с бэкендом: ${e instanceof Error ? e.message : e}`));
  }, [run]);

  const switchTo = (t: { source?: string; symbol?: string; mode?: EntryMode }) => {
    if (!params || !config) return;
    saveNow(params, tfMode); // текущие настройки остаются за прежней связкой
    const loaded = loadProfile(config, t.source ?? params.source, t.symbol ?? params.symbol, uiState.current);
    const tf = loaded.tf;
    let np = loaded.params;
    if (t.mode && np.entry_mode !== 'tradfi') np.entry_mode = t.mode;
    // PLATFORM не привязан к активу: смена актива оставляет режим и выбранные индикаторы (пороги — из профиля нового актива)
    const stay = params.entry_mode === 'platform' && !t.mode && np.entry_mode !== 'tradfi';
    if (stay || np.entry_mode === 'platform') np = toPlatform(stay ? { ...np, platform_exchange: params.platform_exchange, platform_tf: params.platform_tf } : np, config.platform);
    tradfiVersion.current = null;
    setTradfiStatus(null);
    setTradfiStale(false);
    setParams(np);
    setTfMode(tf);
    setResult(null);
    setSelected(null);
    setSelectedTop(null);
    setEffTf(null);
    setChartError(null);
    void run(np);
  };

  /** «Вход по»: режим TradFi работает на своих инструментах (символ «tradfi:…»), поэтому вход в него и выход из него меняют и актив — на последний выбранный в том режиме. */
  const switchMode = (mode: EntryMode) => {
    if (!params || !config) return;
    if (mode === 'tradfi') {
      const list = config.tradfi?.instruments ?? [];
      const last = uiState.current.last_tradfi?.symbol;
      const symbol = list.find((i) => i.symbol === last)?.symbol ?? list[0]?.symbol;
      if (symbol) switchTo({ symbol });
      return;
    }
    const last = uiState.current.last_regular;
    const symbol = config.symbols.includes(last?.symbol ?? '') ? last!.symbol! : config.defaults.symbol;
    const source = config.data.sources.some((x) => x.id === last?.source) ? last!.source : undefined;
    switchTo({ symbol, source, mode });
  };

  // режим PLATFORM: файл могли положить на сервер, пока страница открыта — при входе в режим спрашиваем заново
  const reloadPlatform = useCallback(() => {
    getConfig().then(setConfig).catch(() => undefined);
  }, []);
  useEffect(() => {
    if (params?.entry_mode === 'platform') reloadPlatform();
  }, [params?.entry_mode, reloadPlatform]);

  configRef.current = config;
  autoRef.current = tradfiAuto;
  paramsRef.current = params;
  switchRef.current = switchTo;
  runRef.current = run;

  const onTradfiAuto = (on: boolean) => {
    setTradfiAuto(on);
    uiState.current = { ...uiState.current, tradfi_auto: on };
    if (params) saveNow(params, tfMode);
    if (on && tradfiStale && params) void run(params, true);
  };

  /** Применение вставленного/загруженного конфига: возвращает текст ошибки или null; недоступные источник/актив заменяются текущими. */
  const onImportConfig = (text: string): string | null => {
    if (!params || !config) return 'Интерфейс ещё загружается';
    try {
      const { params: imp, tf, ignored, preset } = parseConfig(text, config.defaults);
      const notes: string[] = [...(preset?.notes ?? [])];
      let np: Params;
      if (imp.entry_mode === 'tradfi') {
        // режим TradFi: инструмент — из конфига, если он есть в базе; набор tradfi_smart инструмента не содержит — остаётся текущий
        const list = config.tradfi?.instruments ?? [];
        if (!config.tradfi?.available || !list.length) return 'Режим «TradFi» недоступен: на сервере нет базы marketdata.db (TRADFI_DB в backend/.env).';
        let symbol = imp.symbol;
        if (!list.some((i) => i.symbol === symbol)) {
          const fallback = isTradfiSymbol(params.symbol) && list.some((i) => i.symbol === params.symbol) ? params.symbol : (list.find((i) => i.symbol === uiState.current.last_tradfi?.symbol) ?? list[0]).symbol;
          notes.push(preset ? `в наборе нет инструмента — выбран ${fallback}` : `инструмент ${imp.symbol} недоступен — выбран ${fallback}`);
          symbol = fallback;
        }
        const max = list.find((i) => i.symbol === symbol)!.max_leverage;
        if (imp.leverage > max) {
          notes.push(`плечо ${imp.leverage}× больше максимума инструмента — поставлено ${max}×`);
          imp.leverage = max;
        }
        np = { ...imp, source: params.source, symbol };
      } else {
        let source = imp.source;
        let symbol = imp.symbol;
        if (!config.data.sources.some((s) => s.id === source && s.exists)) {
          notes.push(`источник «${source}» недоступен — оставлен «${params.source}»`);
          source = params.source;
        }
        if (!config.symbols.includes(symbol)) {
          const keep = isTradfiSymbol(params.symbol) ? config.defaults.symbol : params.symbol;
          notes.push(`актив ${symbol} не добавлен — оставлен ${keep} (добавьте его через «＋ Добавить актив…» и загрузите конфиг ещё раз)`);
          symbol = keep;
        }
        if (imp.liq_source && !config.data.sources.some((s) => s.id === imp.liq_source)) imp.liq_source = null;
        np = { ...imp, source, symbol };
      }
      saveNow(params, tfMode);
      tradfiVersion.current = null;
      setTradfiStatus(null);
      setParams(np);
      setTfMode(tf ?? 'auto');
      setResult(null);
      setSelected(null);
      setSelectedTop(null);
      setEffTf(null);
      setChartError(null);
      void run(np);
      push({
        kind: 'success',
        autoCloseMs: 12000,
        text: `${preset ? `Набор tradfi_smart${preset.name ? ` «${preset.name}»` : ''} применён` : 'Конфиг применён'}${notes.length ? `. Внимание: ${notes.join('; ')}` : ''}${ignored.length ? `. Пропущены неизвестные поля: ${ignored.join(', ')}` : ''}.`,
      });
      return null;
    } catch (e) {
      return e instanceof Error ? e.message : String(e);
    }
  };

  /** Конфиг, который страница мониторинга велела открыть в бэктесте («В бэктест» у конфига TradFi): применяется один раз, когда страница загрузилась. */
  const pendingApplied = useRef(false);
  useEffect(() => {
    if (!config || !params || pendingApplied.current) return;
    pendingApplied.current = true;
    let text: string | null = null;
    try {
      text = sessionStorage.getItem(PENDING_CONFIG_KEY);
      sessionStorage.removeItem(PENDING_CONFIG_KEY);
    } catch {
      /* sessionStorage недоступен — ничего не применяем */
    }
    if (!text) return;
    const err = onImportConfig(text);
    if (err) jobsApi.current?.push({ kind: 'error', autoCloseMs: 15000, text: `Не удалось применить конфиг: ${err}` });
  }, [config, params]);                                              // eslint-disable-line react-hooks/exhaustive-deps

  /** Набор tradfi_smart из библиотеки -> параметры бэктеста для сигналов в Telegram, без применения к странице. Инструмент — выбранный, плечо не выше максимума инструмента. */
  const watchPresetParams = (text: string, symbol: string): { params: Params; name: string | null } => {
    if (!config) throw new Error('Интерфейс ещё загружается');
    const { params: imp, preset } = parseConfig(text, config.defaults);
    if (imp.entry_mode !== 'tradfi') throw new Error('Это не набор режима TradFi');
    const max = config.tradfi?.instruments.find((i) => i.symbol === symbol)?.max_leverage;
    return { params: { ...imp, symbol, leverage: max != null ? Math.min(imp.leverage, max) : imp.leverage }, name: preset?.name ?? null };
  };

  /** Загрузка сохранённого прогона: параметры применяются так же, как импортированный конфиг (в том числе совместимость со старыми ключами). */
  const onLoadRun = (r: SavedRun) => {
    const err = onImportConfig(JSON.stringify({ format: CONFIG_FORMAT, version: 1, tf: r.tf, params: r.params }));
    if (err) push({ kind: 'error', autoCloseMs: 8000, text: `Не удалось загрузить прогон «${r.name}»: ${err}` });
  };

  const resetParams = () => {
    if (!params || !config) return;
    const np: Params = { ...config.defaults, source: params.source, symbol: params.symbol };
    if (params.entry_mode === 'tradfi') {
      np.entry_mode = 'tradfi';
      np.tradfi = defaultTradfi();
      const max = config.tradfi?.instruments.find((i) => i.symbol === params.symbol)?.max_leverage;
      if (max && np.leverage > max) np.leverage = max;
    }
    setParams(np);
    setTfMode('auto');
    void run(np);
  };

  /** «Обновить/скачать свечи»: ставит загрузку в фон и сразу возвращает управление; о завершении придёт уведомление. */
  const onRefresh = async () => {
    if (!params) return;
    setError(null);
    askNotificationPermission();
    try {
      const { job, created } = await refreshCandles(params.symbol);
      track(job);
      push({
        kind: 'info',
        autoCloseMs: 10000,
        text: created
          ? `Загрузка свечей ${params.symbol} запущена в фоне. Можно продолжать работу — как только она завершится, придёт уведомление.`
          : `Свечи ${params.symbol} уже загружаются — дождитесь уведомления.`,
      });
    } catch (e) {
      setError(`Не удалось запустить загрузку свечей: ${e instanceof Error ? e.message : e}`);
    }
  };

  /** «Скачать свечи» топ-коинов: окна «момент сигнала + N суток», недостающие в кеше. Идёт в фоне. */
  const onDownloadTop = async () => {
    if (!params) return;
    setError(null);
    askNotificationPermission();
    try {
      const r = await downloadTop(params);
      if (!r.job) {
        push({ kind: 'info', autoCloseMs: 6000, text: 'Скачивать нечего — все нужные свечи уже есть.' });
        void run(params);
        return;
      }
      track(r.job);
      push({
        kind: 'info',
        autoCloseMs: 14000,
        text: r.created
          ? `Свечи топ-коинов (монет: ${r.job.total}) скачиваются в фоне. Как только загрузка завершится, придёт уведомление и сделки пересчитаются.`
          : 'Свечи топ-коинов уже загружаются — дождитесь уведомления.',
      });
    } catch (e) {
      setError(`Не удалось запустить загрузку свечей топ-коинов: ${e instanceof Error ? e.message : e}`);
    }
  };

  /** Добавление нового актива из интерфейса. Возвращает текст ошибки для формы или null при успехе. */
  const onAddAsset = async (raw: string): Promise<string | null> => {
    askNotificationPermission();
    try {
      const r = await addAsset(raw);
      setConfig(await getConfig());                       // новый актив сразу появляется в списке
      if (r.job) {
        track(r.job);
        push({
          kind: 'info',
          autoCloseMs: 14000,
          text: `${r.symbol} ${r.added ? 'добавлен' : 'уже в списке'}. Свечи скачиваются в фоне — как только загрузка завершится, придёт уведомление; тогда актив можно будет выбрать. Это может занять несколько минут.`,
        });
      } else {
        push({ kind: 'info', autoCloseMs: 8000, text: `${r.symbol} уже есть и свечи загружены — выбираю его.` });
        switchTo({ symbol: r.symbol });
      }
      return null;
    } catch (e) {
      return e instanceof Error ? e.message : String(e);
    }
  };

  const onRemoveAsset = async (sym: string) => {
    try {
      await removeAsset(sym);
      const c = await getConfig();
      setConfig(c);
      if (params?.symbol === sym) switchTo({ symbol: c.defaults.symbol });
      push({ kind: 'info', autoCloseMs: 6000, text: `${sym} убран из списка (файл со свечами остался на диске).` });
    } catch (e) {
      setError(`Не удалось убрать актив: ${e instanceof Error ? e.message : e}`);
    }
  };

  // ---------- сделки: выбор и навигация ----------
  const topSec = result?.top?.enabled ? result.top : null;
  const view: 'main' | 'top' = tab === 'top' && topSec ? 'top' : 'main';
  const selectTrade = useCallback(
    (n: number) => {
      if (view === 'top') setSelectedTop(n);
      else setSelected(n);
      setFocusKey((k) => k + 1);
    },
    [view],
  );

  const mainTrades = result?.trades ?? NO_TRADES;
  const topTrades = topSec?.trades ?? NO_TRADES;
  const trades = view === 'top' ? topTrades : mainTrades;
  const sel = view === 'top' ? selectedTop : selected;
  const selIdx = trades.findIndex((t) => t.n === sel);
  const selTrade = selIdx >= 0 ? trades[selIdx] : null;
  const step = useCallback(
    (d: number) => {
      if (!trades.length) return;
      const i = selIdx < 0 ? (d > 0 ? 0 : trades.length - 1) : Math.min(trades.length - 1, Math.max(0, selIdx + d));
      selectTrade(trades[i].n);
    },
    [trades, selIdx, selectTrade],
  );
  const pickCoin = (sym: string) => {
    const t = topTrades.find((x) => x.symbol === sym);
    if (t) selectTrade(t.n);
  };

  // ← / → переключают сделки (если фокус не в поле ввода)
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      if (el && ['INPUT', 'SELECT', 'TEXTAREA'].includes(el.tagName)) return;
      if (e.key === 'ArrowRight') step(1);
      else if (e.key === 'ArrowLeft') step(-1);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [step]);

  // ---------- производные ----------
  const symbol = params?.symbol ?? config?.symbol ?? '';
  const asset = config?.data.assets.find((a) => a.symbol === symbol);
  const tradfiOn = params?.entry_mode === 'tradfi';
  const platformOn = params?.entry_mode === 'platform';
  const platformSet = platformOn ? config?.platform?.datasets.find((d) => d.exchange === params.platform_exchange && d.tf === params.platform_tf) : undefined;
  const tfInst = tradfiOn ? config?.tradfi?.instruments.find((i) => i.symbol === symbol) : undefined;
  const tfLast = tradfiStatus?.candles_until ?? tfInst?.last_ts ?? null;
  const dataRange = useMemo(
    () => {
      if (tradfiOn) return tfInst?.first_ts != null && tfLast != null ? { first: tfInst.first_ts, last: tfLast, nativeTf: 60 } : null;     // свечи TradFi — из базы, минутные
      return asset && asset.count > 0 && config ? { first: asset.first_ts! / 1000, last: asset.last_ts! / 1000, nativeTf: tfSeconds(config.tf) } : null;
    },
    [asset, config, tradfiOn, tfInst, tfLast],
  );
  // вкладка «Топ-коины»: график показывает монету выбранной (или первой) сделки, только окна, по которым есть свечи
  const topChartSymbol = selTrade?.symbol ?? topTrades[0]?.symbol ?? symbol;
  const chartSymbol = view === 'top' ? topChartSymbol : symbol;
  const chartTrades = useMemo(() => (view === 'top' ? topTrades.filter((t) => t.symbol === topChartSymbol) : mainTrades), [view, topTrades, mainTrades, topChartSymbol]);
  const chartRange = useMemo(() => {
    if (view !== 'top' || !config) return dataRange;
    if (!chartTrades.length) return null;
    return {
      first: Math.min(...chartTrades.map((t) => t.entry_ts)) / 1000,
      last: Math.max(...chartTrades.map((t) => t.window_end ?? t.exit_ts)) / 1000,
      nativeTf: tfSeconds(config.tf),
    };
  }, [view, chartTrades, config, dataRange]);
  const topDownloading = activeJobs.some((j) => j.kind === 'top');
  const curSrc = config?.data.sources.find((s) => s.id === (params?.source ?? config.defaults.source));
  const tfOptions = tradfiOn ? tfInst?.timeframes ?? [] : (config && config.timeframes[symbol]) || [];
  const downloadingSym = (sym: string) => activeJobs.some((j) => j.kind === 'candles' && j.symbol === sym);

  return (
    <div className="app" aria-busy={loading}>
      <div className={`progress-bar${loading ? ' on' : ''}`} role="progressbar" aria-hidden={!loading} aria-label="Идёт расчёт" />
      <header>
        <h1>Maverick <span>· бэктест</span></h1>
        {config && tradfiOn && (
          <div className="chips" data-testid="tf-chips">
            <span className="chip">TradFi · {tfInst?.label ?? symbol} · 1m</span>
            {tfLast != null && <span className="chip" title="Минутные свечи в базе marketdata.db">свечи до {fmtTs(tfLast * 1000)}</span>}
            {result?.tradfi && tradfiStatus?.book_until[result.tradfi.source] != null && (
              <span className="chip" title="Последний снимок стакана в базе">стакан ({BOOK_SOURCE_NAMES[result.tradfi.source]}) до {fmtTs(tradfiStatus.book_until[result.tradfi.source]! * 1000)}</span>
            )}
            {tradfiStale && (
              <span className="chip warn" data-testid="tf-stale" title="В базе появилась новая получасовка стакана, а автопересчёт выключен">
                есть новые данные <button type="button" className="link" onClick={() => params && void run(params, true)}>пересчитать</button>
              </span>
            )}
            {tradfiStatus?.sync && !tradfiStatus.sync.enabled && <span className="chip warn" data-testid="tf-sync-off" title={tradfiStatus.sync.reason ?? undefined}>данные не обновляются сами</span>}
            {tradfiStatus?.sync?.enabled && tradfiStatus.sync.last_error && <span className="chip warn" data-testid="tf-sync-error" title={tradfiStatus.sync.last_error}>обновление данных: ошибка</span>}
            {tradfiStatus?.sync?.enabled && !tradfiStatus.sync.last_error && (tradfiStatus.sync.catching_up || tradfiStatus.sync.repairing) && (
              <span className="chip" title="Сервер догружает пропущенное: стакан за время простоя и пропуски внутри истории">догружаются данные…</span>
            )}
          </div>
        )}
        {config && !tradfiOn && (
          <div className="chips">
            <span className="chip">{config.exchange} · {symbol} · {config.tf}</span>
            {!platformOn && curSrc && curSrc.count > 0 && <span className="chip">{curSrc.label} · отчётов {curSrc.count.toLocaleString('ru-RU')} · {fmtDate(curSrc.first_ts!)} … {fmtDate(curSrc.last_ts!)}</span>}
            {platformSet && <span className="chip" data-testid="platform-chip">PLATFORM {platformSet.exchange} {platformSet.tf} · значений {platformSet.count.toLocaleString('ru-RU')} · {fmtDate(platformSet.first_ts)} … {fmtDate(platformSet.last_ts)}</span>}
            {asset && asset.count > 0 && <span className="chip">свечей {asset.count.toLocaleString('ru-RU')} · до {fmtDate(asset.last_ts!)}</span>}
            {activeJobs.map((j) => (
              <span className="chip chip-job" key={j.id} title="Фоновая загрузка свечей — по завершении придёт уведомление">
                ⬇ {j.kind === 'top' ? `Топ-коины ${j.done}/${j.total}` : j.symbol} · {j.status === 'queued' ? 'в очереди' : `${j.count.toLocaleString('ru-RU')} св.${j.last_ts ? ` · до ${fmtDate(j.last_ts)}` : ''}`}
              </span>
            ))}
            <button type="button" className="ghost" disabled={downloadingSym(symbol)} onClick={onRefresh}>
              {downloadingSym(symbol) ? 'Качаю свечи…' : 'Обновить свечи'}
            </button>
            <Help text={HELP.refresh} />
          </div>
        )}
        <a className="ghost nav-mon" href="/monitor.html" data-testid="nav-monitor" title="Открытые позиции и автомод — отдельная страница">📡 Мониторинг</a>
        <UserMenu me={me} authEnabled={authEnabled} botUsername={botUsername} onChanged={onProfileChanged} onLogout={onLogout} />
      </header>

      {tradfiOn && result?.tradfi?.now && result.symbol === symbol && <TradfiNowBar now={result.tradfi.now} depths={result.tradfi.depths} stale={tradfiStale} />}
      {params && latest.length > 0 && !tradfiOn && !platformOn && <MetricsBar latest={latest} sync={sync} params={params} onSync={() => void onSyncNow()} />}
      {error && <div className="banner error">{error}</div>}
      {(result?.warnings ?? []).map((w) => <div className="banner warn" key={w}>{w}</div>)}
      {config && !tradfiOn && !platformOn && !config.data.sources.some((s) => s.exists) && <div className="banner error">Нет ни одного файла истории — выгрузите историю (python cli.py export …) и проверьте SOURCE_*_FILE в backend/.env</div>}
      {(chartError || asset?.error) && (
        <div className="banner warn">
          {downloadingSym(symbol)
            ? `Свечи ${symbol} загружаются в фоне — как только закончится, придёт уведомление.`
            : (chartError ?? asset?.error)}
          {!tradfiOn && (
            <button type="button" className="ghost" disabled={downloadingSym(symbol)} onClick={onRefresh}>
              {downloadingSym(symbol) ? 'Качаю…' : 'Скачать свечи'}
            </button>
          )}
        </div>
      )}

      <main className={loading ? 'calc' : ''}>
        {loading && <div className="calc-badge" role="status"><span className="spinner" /> Считаю… {elapsed > 0 ? `${elapsed} с` : ''}</div>}
        {params && config ? (
          <ParamsPanel
            params={params}
            sources={config.data.sources}
            assets={config.data.assets}
            activeJobs={activeJobs}
            onAddAsset={onAddAsset}
            onRemoveAsset={(s) => void onRemoveAsset(s)}
            loading={loading}
            elapsed={elapsed}
            onChange={setParams}
            onRun={() => void run(params)}
            onSwitch={switchTo}
            onReset={resetParams}
            onImportConfig={onImportConfig}
            onWatchPreset={watchPresetParams}
            tfMode={tfMode}
            tradfi={config.tradfi}
            tradfiStatus={tradfiStatus}
            result={result}
            onMode={switchMode}
            platform={config.platform}
            onPlatformReload={reloadPlatform}
          />
        ) : (
          <aside className="params"><div className="empty">{error ? '' : 'Загрузка…'}</div></aside>
        )}

        <section className="center">
          {topSec && (
            <div className="tabs-row">
              <div className="seg" role="tablist">
                <button type="button" role="tab" aria-selected={view === 'main'} className={view === 'main' ? 'on' : ''} onClick={() => setTab('main')}>
                  Основная стратегия · {mainTrades.length}
                </button>
                <button type="button" role="tab" aria-selected={view === 'top'} className={view === 'top' ? 'on' : ''} onClick={() => setTab('top')}>
                  Топ-коины · {topTrades.length}{topSec.pending.windows > 0 ? ' ⏬' : ''}
                </button>
              </div>
              <Help text={HELP.tab_top} />
            </div>
          )}
          <div className="chart-bar">
            <div className="seg">
              <button type="button" className={tfMode === 'auto' ? 'on' : ''} onClick={() => setTfMode('auto')}>
                Авто{tfMode === 'auto' && effTf ? ` · ${tfLabel(effTf.tf)}` : ''}
              </button>
              {tfOptions.map((t) => (
                <button type="button" key={t} className={tfMode === t ? 'on' : ''} onClick={() => setTfMode(t)}>
                  {tfLabel(t)}
                </button>
              ))}
            </div>
            <Help text={HELP.tf} />
            <div className="nav">
              <button type="button" className="ghost" onClick={() => step(-1)} disabled={!trades.length} title="Предыдущая сделка (←)">◀</button>
              <button type="button" className="ghost" onClick={() => step(1)} disabled={!trades.length} title="Следующая сделка (→)">▶</button>
            </div>
            <Help text={HELP.nav} />
            <label><input type="checkbox" checked={showLevels} onChange={(e) => setShowLevels(e.target.checked)} /> уровни TP / SL<Help text={HELP.levels} /></label>
            {view === 'main' && <label><input type="checkbox" checked={showPending} onChange={(e) => setShowPending(e.target.checked)} /> ждут подтверждения<Help text={HELP.pending} /></label>}
            {view === 'main' && <label><input type="checkbox" checked={showSkipped} onChange={(e) => setShowSkipped(e.target.checked)} /> пропущенные сигналы<Help text={HELP.skipped} /></label>}
            <span className="legend">
              <i className="dot up" /> лонг ▲ <i className="dot down" /> шорт ▼ · выход: <b className="pos">TP</b> <b className="neg">SL</b> <b className="rev">REV</b> <b className="neg">LIQ</b> <b className="muted">WKND</b> <b className="muted">DS</b> <b className="muted">{view === 'top' ? 'TIME' : 'OPEN'}</b>
            </span>
            {result?.dual && view === 'main' && <span className="chip" data-testid="dual-chip" title="Режим «Два источника»: отчёты двух источников склеены по времени">Два источника: {result.dual.source} + {result.dual.source2}: пар отчётов {result.dual.pairs} из {result.dual.primary_reports} (окно {result.dual.pair_min} мин){result.dual.primary_ok != null ? ` · основной подходит в ${result.dual.primary_ok}, вместе со вторым — в ${result.dual.both_ok}` : ''}</span>}
            {result?.coin_index && view === 'main' && <span className="chip" data-testid="coin-index-chip" title="Режим входа с Coin Index: монета из блока Top Coin отчёта">{result.coin_index.mode === 'deep_coin' ? 'Deep + ' : ''}Coin Index {result.coin_index.coin} ≥ {result.coin_index.min}: отчётов с монетой {result.coin_index.with_coin} из {result.coin_index.reports}, проходят порог {result.coin_index.passing}{result.coin_index.max != null ? ` · максимум ${result.coin_index.max}` : ''}{result.coin_index.mode === 'deep_coin' && result.coin_index.deep_reports != null ? ` · Deep подходит в ${result.coin_index.deep_reports}, из них с монетой ${result.coin_index.deep_with_coin}` : ''}</span>}
            {tradfiOn && (
              <label data-testid="tf-auto"><input type="checkbox" checked={tradfiAuto} onChange={(e) => onTradfiAuto(e.target.checked)} /> автопересчёт<Help text={HELP.tradfi_auto} /></label>
            )}
            {result?.tradfi && view === 'main' && result.tradfi.missing > 0 && <span className="chip warn" title="Для этих входов нет минутной свечи не дальше 5 минут до отчёта">входов без свечи: {result.tradfi.missing}</span>}
            {result?.trend?.enabled && view === 'main' && <span className="chip">тренд: отсечено {result.trend.blocked} из {result.trend.confirmed} сигналов</span>}
            {effTf?.truncated && <span className="chip warn">окно слишком широкое для {tfLabel(effTf.tf)} — показана последняя часть, приблизьте или возьмите ТФ крупнее</span>}
            {result?.signals_truncated && <span className="chip warn">сигналов слишком много, показаны первые 5000</span>}
          </div>
          {view === 'main' && result && result.ready_now.length > 0 && (
            <div className="ready-info" data-testid="ready-now">
              {result.ready_now.map((r) => (
                <div key={r.side}>
                  <b>⏳ Готов к {r.add ? 'добору' : r.side === 'long' ? 'ЛОНГУ' : 'ШОРТУ'}, ждёт подтверждения</b> <Help text={HELP.ready_now} />
                  <span className="muted"> · отчёт {fmtTs(r.ts)}</span>
                  <ul>{r.lines.map((l, i) => <li key={i}>{l}</li>)}</ul>
                </div>
              ))}
            </div>
          )}
          {selTrade && (
            <div className="sel-info">
              <b>#{selTrade.n}</b>{selTrade.symbol && <b> {selTrade.symbol.split('/')[0]}</b>} <span className={selTrade.side === 'long' ? 'pos' : 'neg'}>{selTrade.side === 'long' ? 'лонг' : 'шорт'}</span>
              {' · '}{fmtTs(selTrade.entry_ts)} → {fmtTs(selTrade.exit_ts)}{selTrade.adds_n ? ` · вход ${fmtPrice(selTrade.entry)} (средняя из ${selTrade.adds_n + 1} входов, первый ${fmtPrice(selTrade.entry_first ?? selTrade.entry)})` : ''}
              {selTrade.tradfi && (
                <span className="muted"> · <b>сигнал</b> {selTrade.tradfi.rules.join('; ') || '–'}{selTrade.tradfi.values.length ? ` (${selTrade.tradfi.values.map((v) => `${v.depth} % → ${v.value == null ? '–' : v.value.toFixed(2)}`).join(', ')})` : ''}{selTrade.tradfi.streak.length != null ? ` · серия ${selTrade.tradfi.streak.length} из ${selTrade.tradfi.streak.need ?? '–'}` : ''}</span>
              )}
              {selTrade.ambiguous && <span className="warn-text" title="В одной минуте были и стоп, и тейк (или безубыток): порядок цен неизвестен, засчитан худший исход"> · порядок цен в минуте неизвестен</span>}
              {selTrade.local != null && <span className="muted"> · <b>вход</b> {metricsStr({ dg: selTrade.global ?? null, dl: selTrade.local, ds: selTrade.scalp ?? 0 }, !!result?.platform)}</span>}
              {selTrade.fills.map((f, i) => (
                <span className="fills" key={i}> · <b>{f.label}</b> {Math.round(f.share * 100)}% @ {fmtPrice(f.price)}{f.metrics ? ` — ${metricsStr(f.metrics, !!result?.platform)}` : ''}{f.label === 'SL' && f.metrics?.strong != null ? (f.metrics.strong ? ' (метрики в зоне входа — стоп должен быть снят)' : ' (метрики вне зоны входа — стоп действовал)') : ''}</span>
              ))}
              {selTrade.notional != null && <span className="muted"> · объём {fmtUsd(selTrade.notional).replace(/^\+/, '')}</span>}
              {' · '}<b className={signClass(selTrade.pnl_usd)}>{fmtUsd(selTrade.pnl_usd)}</b>
              {selTrade.coin && <span className="muted"> · в отчёте {selTrade.coin} {selTrade.top_value?.toFixed(2)}</span>}
              {selTrade.partial && <span className="warn-text"> · окно ещё не закончилось</span>}
            </div>
          )}
          <div className="price">
            {/* график создаём, когда известен актив: иначе первый запрос свечей уходит с пустым символом */}
            {symbol ? <PriceChart
              trades={chartTrades}
              signals={view === 'main' ? result?.signals ?? NO_SIGNALS : NO_SIGNALS}
              showLevels={showLevels}
              showSkipped={showSkipped && view === 'main'}
              pending={view === 'main' ? result?.pending ?? NO_PENDING : NO_PENDING}
              showPending={showPending && view === 'main'}
              selected={sel}
              onSelect={selectTrade}
              focusKey={focusKey}
              symbol={chartSymbol}
              tfMode={tfMode}
              dataRange={chartRange}
              reloadKey={reloadKey}
              refreshKey={refreshKey}
              onLoadError={setChartError}
              onTfInfo={(tf, truncated) => setEffTf({ tf, truncated })}
            /> : <div className="empty">Загрузка…</div>}
          </div>
          <div className="equity-title">Капитал, $ (накопленный результат по закрытым сделкам{view === 'top' ? ' с топ-коинами' : ''})</div>
          <div className="equity">
            {view === 'top' && topSec ? (
              topSec.equity.length > 1 ? <EquityChart key="top" equity={topSec.equity} splitTs={null} /> : <div className="empty">нет данных</div>
            ) : result && result.equity.length > 1 ? (
              <EquityChart key="main" equity={result.equity} splitTs={result.range.split_ts} />
            ) : (
              <div className="empty">нет данных</div>
            )}
          </div>
          <TradesTable trades={trades} selected={sel} onSelect={selectTrade} top={view === 'top'} platform={!!result?.platform && view === 'main'}
            onExport={params && trades.length ? () => downloadText(tradesCsvName(params, view === 'top'), tradesCsv(trades, view === 'top', !!result?.platform && view === 'main')) : undefined} />
        </section>

        <section className="right">
          {result && view === 'top' && topSec && params ? (
            <TopPanel top={topSec} params={params} downloading={topDownloading} onDownload={() => void onDownloadTop()} onPickCoin={pickCoin} />
          ) : result ? (
            <>
              <StatsPanel result={result} />
              {params && (
                <>
                  <MonteCarloPanel params={params} result={result} />
                  {!tradfiOn && <WalkForwardPanel key={(result.params ?? params).entry_mode === 'platform' ? 'platform' : 'deep'} params={result.params ?? params} />}
                  <RunsPanel params={params} tf={tfMode} result={result} onLoad={onLoadRun} />
                </>
              )}
            </>
          ) : (
            <div className="empty">{loading ? <span className="busy"><span className="spinner" /> Считаю…</span> : 'Нет результата'}</div>
          )}
        </section>
      </main>
      <Toasts toasts={toasts} onClose={dismiss} />
    </div>
  );
}
