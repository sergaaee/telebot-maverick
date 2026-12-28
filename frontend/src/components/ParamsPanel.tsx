import { useState, type FormEvent } from 'react';
import { fmtDate } from '../format';
import { HELP } from '../helpTexts';
import { ATR_TFS, MAX_TPS, fillRemainder, resizeTps, sumShares, validateTps } from '../tps';
import type { AssetInfo, BacktestResult, Cross, CrossMetric, EntryMode, Job, Only, Params, PlatformInfo, Side, SourceInfo, TfMode, TpLevel, TradfiConfig, TradfiStatus } from '../types';
import { importBotConfigs } from '../api';
import { configFileName, exportConfig } from '../configIO';
import { paramsToPreset, presetFileName, tradfiProblem } from '../tradfi';
import { toPlatform } from '../platform';
import Help from './Help';
import { Label, Num, Section, UnitSwitch } from './fields';
import TradfiPanel from './TradfiPanel';

interface Props {
  params: Params;
  sources: SourceInfo[];
  assets: AssetInfo[];
  /** идущие сейчас загрузки свечей: такие активы пока нельзя выбрать */
  activeJobs: Job[];
  /** добавить актив: возвращает текст ошибки или null; свечи качаются в фоне, о завершении придёт уведомление */
  onAddAsset: (symbol: string) => Promise<string | null>;
  onRemoveAsset: (symbol: string) => void;
  loading: boolean;
  /** сколько секунд идёт расчёт */
  elapsed?: number;
  onChange: (p: Params) => void;
  onRun: () => void;
  /** смена источника или актива: App сохраняет текущие настройки и подхватывает сохранённые для новой связки */
  onSwitch: (target: { source?: string; symbol?: string }) => void;
  onReset: () => void;
  /** применить конфиг (JSON-текст): возвращает текст ошибки или null */
  onImportConfig: (text: string) => string | null;
  /** набор tradfi_smart (JSON-текст) -> параметры бэктеста без применения к странице (для «Следить за набором»); при ошибке бросает исключение */
  onWatchPreset: (text: string, symbol: string) => { params: Params; name: string | null };
  tfMode: TfMode;
  /** режим TradFi: что есть в базе, состояние данных, последний результат и смена режима входа (меняет и актив: TradFi — свои инструменты) */
  tradfi?: TradfiConfig;
  tradfiStatus?: TradfiStatus | null;
  result?: BacktestResult | null;
  onMode?: (mode: EntryMode) => void;
  /** режим PLATFORM: что прочитано из файла на сервере и «проверить снова» (файл положили, пока страница открыта) */
  platform?: PlatformInfo;
  onPlatformReload?: () => void;
}

const ADD_ASSET = '__add_asset__';
const EMAS = [5, 10, 20, 50, 100, 200];

type NumKey = {
  [K in keyof Params]-?: Params[K] extends number | null ? K : never;
}[keyof Params];

/** Тейк-профиты частями: число уровней (1–3), расстояние и доля позиции на каждом, перенос стопа в безубыток после первого. */
function TpEditor({ tps, be, onChange, unit = 'pct', onUnit }: { tps: TpLevel[]; be: boolean; onChange: (t: TpLevel[], be: boolean) => void; unit?: 'pct' | 'atr'; onUnit?: (u: 'pct' | 'atr') => void }) {
  const n = tps.length;
  const err = validateTps(tps);
  const sum = sumShares(tps);
  const setLevel = (i: number, patch: Partial<TpLevel>) => onChange(tps.map((l, k) => (k === i ? { ...l, ...patch } : l)), be);
  const setCount = (k: number) => onChange(resizeTps(tps, k), k > 1 && be);       // одним вызовом: два подряд затирали бы друг друга
  return (
    <div className="tp-editor">
      <div className="field">
        <Label text="Тейк-профитов" help="tp_count" />
        <div className="seg seg-sm">
          {Array.from({ length: MAX_TPS }, (_, i) => i + 1).map((k) => (
            <button type="button" key={k} className={n === k ? 'on' : ''} onClick={() => setCount(k)}>{k}</button>
          ))}
        </div>
      </div>
      {onUnit && (
        <div className="field">
          <Label text="Тейки в" help="tp_unit" />
          <UnitSwitch value={unit} onChange={onUnit} testId="tp-unit" />
        </div>
      )}
      <div className="tp-head">
        <span />
        <span>расстояние <Help text={HELP.tp_level_pct} /></span>
        <span>закрыть <Help text={HELP.tp_level_share} /></span>
      </div>
      {tps.map((l, i) => (
        <div className="tp-row" key={i}>
          <b>TP{i + 1}</b>
          <span className="input-wrap">
            <input type="number" step={unit === 'atr' ? 0.25 : 0.5} min={0} value={Number.isFinite(l.pct) ? l.pct : ''} onChange={(e) => setLevel(i, { pct: e.target.value === '' ? NaN : Number(e.target.value) })} data-testid={`tp-level-${i + 1}`} />
            <em>{unit === 'atr' ? 'ATR' : '%'}</em>
          </span>
          <span className="input-wrap">
            <input type="number" step={5} min={0} max={100} value={Number.isFinite(l.share) ? l.share : ''} onChange={(e) => setLevel(i, { share: e.target.value === '' ? NaN : Number(e.target.value) })} />
            <em>%</em>
          </span>
        </div>
      ))}
      <div className={`tp-sum ${err ? 'bad' : 'ok'}`}>
        Σ долей: {sum}%{err ? ` — ${err}` : ''}
        {n > 1 && Math.abs(sum - 100) > 0.001 && (
          <button type="button" className="link" onClick={() => onChange(fillRemainder(tps), be)}>дополнить до 100%</button>
        )}
      </div>
      <label className="field check">
        <input type="checkbox" checked={be && n > 1} disabled={n < 2} onChange={(e) => onChange(tps, e.target.checked)} />
        <Label text="В безубыток после 1-го тейка" help="be_after_tp1" />
      </label>
    </div>
  );
}

const CROSS_MODES: [Cross, string][] = [['level', 'по уровню'], ['up', 'при пересечении вверх'], ['down', 'при пересечении вниз']];
const CROSS_METRICS: [CrossMetric, string][] = [['scalp', 'Scalp'], ['local', 'Local'], ['global', 'Global']];
const PLATFORM_CROSS_METRICS: [CrossMetric, string][] = [['scalp', 'Scalp'], ['local', 'Delta Index']];      // в движке Delta Index стоит на месте Local

/** Момент входа стороны: по уровню или при пересечении порога выбранной метрики вверх / вниз (только бэктест). issue — почему выбор не сработает (метрика без порога). */
function CrossPicker({ side, mode, metric, issue, onChange, metrics = CROSS_METRICS }: { side: 'long' | 'short'; mode: Cross; metric: CrossMetric; issue: string | null; onChange: (mode: Cross, metric: CrossMetric) => void; metrics?: [CrossMetric, string][] }) {
  return (
    <>
      <label className="field">
        <Label text="Момент входа" help={`${side}_cross`} />
        <select value={mode} onChange={(e) => onChange(e.target.value as Cross, metric)} data-testid={`${side}-cross`}>
          {CROSS_MODES.map(([k, t]) => <option key={k} value={k}>{t}</option>)}
        </select>
      </label>
      {mode !== 'level' && (
        <label className="field">
          <Label text="Пересечение метрики" help={`${side}_cross_metric`} />
          <select value={metric} onChange={(e) => onChange(mode, e.target.value as CrossMetric)} data-testid={`${side}-cross-metric`}>
            {metrics.map(([k, t]) => <option key={k} value={k}>{t}</option>)}
          </select>
        </label>
      )}
      {mode !== 'level' && issue && <div className="src-info warn-text" data-testid={`${side}-cross-issue`}>{issue}</div>}
    </>
  );
}

/** Пересекать нечего: у выбранной метрики нет порога входа на этой стороне (Global не задан или метрика выключена режимом «только …»). */
function crossIssue(p: Params, side: 'long' | 'short'): string | null {
  if (p.entry_mode === 'coin_index') return 'В режиме Coin Index вход идёт по монете — пересечение порогов недоступно.';
  const metric = side === 'long' ? p.long_cross_metric : p.short_cross_metric;
  const names = { scalp: 'Scalp', local: p.entry_mode === 'platform' ? 'Delta Index' : 'Local', global: 'Global' };
  if (p.only && p.only !== metric) return `Режим «только ${names[p.only]}»: ${names[metric]} не участвует в условии входа — выберите ${names[p.only]}.`;
  if (metric === 'global' && (side === 'long' ? p.global_min : p.short_global_max) == null) return 'У Global не задан порог — заполните поле «Global» этой секции.';
  return null;
}

export default function ParamsPanel({ params: p, sources, assets, activeJobs, onAddAsset, onRemoveAsset, loading, elapsed = 0, onChange, onRun, onSwitch, onReset, onImportConfig, onWatchPreset, tfMode, tradfi, tradfiStatus = null, result = null, onMode, platform, onPlatformReload }: Props) {
  const set = <K extends keyof Params>(k: K, v: Params[K]) => onChange({ ...p, [k]: v });
  // две опции выходных; прежнее поле weekdays_only держим равным «обе включены» (так его понимает старый код и сторонние читатели конфига)
  const setWeekend = (patch: Partial<Pick<Params, 'weekend_no_entry' | 'weekend_close'>>) => {
    const next = { ...p, ...patch };
    onChange({ ...next, weekdays_only: next.weekend_no_entry && next.weekend_close });
  };
  const num = (k: NumKey) => (v: number | null) => onChange({ ...p, [k]: v } as Params);
  const coolMode: 'off' | 'drop' | 'declines' = p.cool_drop != null ? 'drop' : p.cool_declines != null ? 'declines' : 'off';
  const setCoolMode = (m: string) =>
    onChange({ ...p, cool_drop: m === 'drop' ? (p.entry_mode === 'platform' && p.cool_metric === 'local' ? 20 : 0.1) : null, cool_declines: m === 'declines' ? 2 : null });
  const liqOn = p.liq_hours != null;
  const tf = p.entry_mode === 'tradfi';                              // режим TradFi: свои инструменты, сигналы по стакану и выходы по сторонам (см. TradfiPanel)
  const tfInstrument = tradfi?.instruments.find((i) => i.symbol === p.symbol);
  const tpErr = tf ? tradfiProblem(p, tfInstrument) || null : validateTps(p.tps) ?? (p.top_enabled && p.entry_mode !== 'platform' ? validateTps(p.top_tps) : null) ?? (p.trend_enabled && p.trend_emas.length === 0 ? 'Выберите EMA' : null);
  const src = sources.find((s) => s.id === p.source);
  const liqSrc = p.liq_source ? sources.find((s) => s.id === p.liq_source) : p.entry_mode === 'platform' ? undefined : src;
  const asset = assets.find((a) => a.symbol === p.symbol);
  const coin = p.entry_mode === 'coin_index';                      // режим Coin Index: пороги Deep и сторона не используются
  const dual = p.entry_mode === 'dual_source';                     // режим «Два источника»: пороги Deep основного и второго источника одновременно
  const srcLabel = sources.find((x) => x.id === p.source)?.label ?? p.source;
  const src2Label = sources.find((x) => x.id === p.source2)?.label ?? null;
  const deepCoin = p.entry_mode === 'deep_coin';                   // режим «Deep + Coin Index»: обычные пороги Deep И условие по монете
  const downloading = (sym: string) => activeJobs.some((j) => j.symbol === sym);
  const pf = p.entry_mode === 'platform';                          // режим PLATFORM: вместо отчётов ботов — Deep Scalp и Delta Index из файла на сервере
  const sets = platform?.datasets ?? [];
  const pfExchanges = [...new Set(sets.map((d) => d.exchange))];
  const pfTfs = sets.filter((d) => d.exchange === p.platform_exchange).map((d) => d.tf);
  const pfSet = sets.find((d) => d.exchange === p.platform_exchange && d.tf === p.platform_tf);
  const pickExchange = (exchange: string) => {
    const tfs = sets.filter((d) => d.exchange === exchange).map((d) => d.tf);
    onChange({ ...p, platform_exchange: exchange, platform_tf: tfs.includes(p.platform_tf) || !tfs.length ? p.platform_tf : tfs[0] });
  };
  // между обычными режимами достаточно сменить entry_mode; в режим TradFi и из него переключает App, потому что вместе с режимом меняется и актив
  const changeMode = (m: EntryMode) => (m === 'tradfi' || p.entry_mode === 'tradfi' ? onMode?.(m) : m === 'platform' ? onChange(toPlatform(p, platform)) : set('entry_mode', m));
  const modeSelect = (
    <label className="field col">
      <Label text="Вход по" help="entry_mode" />
      <select className="wide" value={p.entry_mode ?? 'deep'} onChange={(e) => changeMode(e.target.value as EntryMode)} data-testid="entry-mode">
        <option value="deep">Deep (Local / Scalp / Global)</option>
        <option value="coin_index">Coin Index монеты (только лонг)</option>
        <option value="deep_coin">Deep + Coin Index монеты</option>
        <option value="dual_source">Два источника (Deep + Deep)</option>
        <option value="platform">PLATFORM (DS + Delta Index)</option>
        {tradfi && <option value="tradfi" disabled={!tradfi.available} title={tradfi.reason ?? undefined}>{tradfi.available ? 'TradFi (стакан: XYZ100, SP500, SILVER, CL, GOLD)' : 'TradFi — не подключена база (причина в журнале сервера)'}</option>}
      </select>
    </label>
  );
  const [adding, setAdding] = useState(false);
  const [newSymbol, setNewSymbol] = useState('');
  const [addError, setAddError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [cfgOpen, setCfgOpen] = useState(false);
  const [cfgText, setCfgText] = useState('');
  const [cfgError, setCfgError] = useState<string | null>(null);
  const [cfgMsg, setCfgMsg] = useState<string | null>(null);
  const download = () => {
    const url = URL.createObjectURL(new Blob([exportConfig(p, tfMode)], { type: 'application/json' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = configFileName(p);
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const downloadPreset = () => {
    const name = window.prompt('Имя набора (файл в формате tradfi_smart — его можно положить в presets/<инструмент>/)', `${p.symbol.slice(7)}-набор`);
    if (name === null) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(paramsToPreset(p, name), null, 2)], { type: 'application/json' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = presetFileName(p);
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(exportConfig(p, tfMode));
      setCfgMsg('Конфиг скопирован в буфер обмена');
    } catch {
      setCfgMsg('Не удалось скопировать — используйте «Скачать конфиг»');
    }
    setTimeout(() => setCfgMsg(null), 4000);
  };
  const toMonitor = async () => {
    if (coin || deepCoin || dual || tf || pf || (p.be_after_move_pct ?? 0) > 0) {
      setCfgMsg(pf ? 'Режим «PLATFORM» пока работает только в бэктесте: в мониторинг и автоторговлю его добавить нельзя.' : (p.be_after_move_pct ?? 0) > 0 && !tf && !coin && !deepCoin && !dual ? '«В безубыток после движения» пока работает только в бэктесте — в мониторинг такой конфиг добавить нельзя: на бирже бот стоп после такого движения не переносит. Очистите это поле (или используйте перенос после 1-го тейка).' : tf ? 'Режим «TradFi» работает только в бэктесте и в собственных сигналах панели TradFi: в мониторинг и общий список конфигов бота его добавить нельзя; сигналы в Telegram и автоторговля по нему включаются в разделе «Сигналы в Telegram».' : 'Режимы входа с Coin Index и «Два источника» пока работают только в бэктесте — в мониторинг их добавить нельзя (переключите «Вход по» на Deep).');
      setTimeout(() => setCfgMsg(null), 9000);
      return;
    }
    const n = window.prompt('Имя конфига в мониторинге. Бот начнёт считать по нему сигналы (текущие параметры, без периода дат); автомод у нового конфига выключен.', `${p.source}-${p.symbol.split('/')[0]}`);
    if (n === null) return;
    try {
      const r = await importBotConfigs(exportConfig({ ...p, date_from: null, date_to: null }, tfMode), { name: n });
      const a = r.added[0];
      setCfgMsg(`Добавлено в мониторинг: #${a.id} ${a.name}${a.ignored.length ? ` (пропущены поля: ${a.ignored.slice(0, 4).join(', ')})` : ''}. Откройте страницу «Мониторинг».`);
    } catch (e) {
      setCfgMsg(`Не добавлено: ${e instanceof Error ? e.message : String(e)}`);
    }
    setTimeout(() => setCfgMsg(null), 9000);
  };
  const applyCfg = () => {
    const err = onImportConfig(cfgText);
    setCfgError(err);
    if (!err) {
      setCfgOpen(false);
      setCfgText('');
    }
  };
  const loadFile = async (f: File | undefined) => {
    if (!f) return;
    setCfgText(await f.text());
    setCfgError(null);
  };
  const submitAsset = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setAddError(null);
    const err = await onAddAsset(newSymbol);
    setBusy(false);
    if (err) setAddError(err);
    else {
      setAdding(false);
      setNewSymbol('');
    }
  };

  return (
    <aside className="params">
      <div className="params-head">
        <h2>Параметры</h2>
        <button type="button" className="link" onClick={onReset}>
          сбросить к env
        </button>
      </div>

      <div className="cfg-bar">
        <button type="button" className="ghost" onClick={download}>⬇ Скачать конфиг</button>
        <button type="button" className="ghost" onClick={() => void copy()}>Копировать</button>
        <button type="button" className="ghost" onClick={() => setCfgOpen(!cfgOpen)}>⬆ Загрузить…</button>
        <button type="button" className="ghost" onClick={() => void toMonitor()} title="Добавить эти параметры как конфиг бота (мониторинг и автоторговля)" data-testid="cfg-to-monitor">➕ В мониторинг</button>
        {tf && <button type="button" className="ghost" onClick={downloadPreset} title="Сохранить настройки как набор tradfi_smart" data-testid="cfg-tradfi-preset">⬇ Набор tradfi_smart</button>}
        <Help text={tf ? HELP.tradfi_preset : HELP.config_io} />
      </div>
      {cfgMsg && <div className="src-info">{cfgMsg}</div>}
      {cfgOpen && (
        <div className="cfg-import">
          <textarea
            rows={6}
            placeholder="Вставьте сюда JSON конфига или выберите файл"
            value={cfgText}
            onChange={(e) => { setCfgText(e.target.value); setCfgError(null); }}
            aria-label="Конфиг для загрузки"
          />
          <div className="add-asset-row">
            <input type="file" accept=".json,application/json" onChange={(e) => void loadFile(e.target.files?.[0])} aria-label="Файл конфига" />
          </div>
          <div className="add-asset-row">
            <button type="button" className="ghost" disabled={!cfgText.trim()} onClick={applyCfg}>Применить и запустить</button>
            <button type="button" className="link" onClick={() => { setCfgOpen(false); setCfgError(null); }}>отмена</button>
          </div>
          {cfgError && <div className="src-info bad-text">{cfgError}</div>}
        </div>
      )}

      {tf ? (
        <TradfiPanel p={p} onChange={onChange} instruments={tradfi?.instruments ?? []} instrument={tfInstrument} onSwitch={(symbol) => onSwitch({ symbol })}
          result={result} status={tradfiStatus} modeSelect={modeSelect} setWeekend={setWeekend} onApplyPreset={onImportConfig} onWatchPreset={onWatchPreset} />
      ) : (
        <>
      <Section title="Данные">
        <label className="field col">
          <Label text="Актив (свечи)" help="symbol" />
          <select
            className="wide"
            value={p.symbol}
            onChange={(e) => (e.target.value === ADD_ASSET ? setAdding(true) : onSwitch({ symbol: e.target.value }))}
          >
            {assets.map((a) => (
              <option key={a.symbol} value={a.symbol} disabled={downloading(a.symbol) && a.symbol !== p.symbol}>
                {a.symbol}{downloading(a.symbol) ? ' — загружается…' : a.error ? ' — нет свечей' : ''}
              </option>
            ))}
            <option value={ADD_ASSET}>＋ Добавить актив…</option>
          </select>
        </label>
        {adding && (
          <form className="add-asset" onSubmit={submitAsset}>
            <div className="add-asset-row">
              <input
                autoFocus
                type="text"
                placeholder="ETH или ETH/USDT:USDT"
                value={newSymbol}
                onChange={(e) => setNewSymbol(e.target.value)}
                aria-label="Символ нового актива"
              />
              <Help text={HELP.add_asset} />
            </div>
            <div className="add-asset-row">
              <button type="submit" className="ghost" disabled={busy || !newSymbol.trim()}>{busy ? 'Проверяю…' : 'Добавить и скачать'}</button>
              <button type="button" className="link" onClick={() => { setAdding(false); setAddError(null); }}>отмена</button>
            </div>
            {addError && <div className="src-info bad-text">{addError}</div>}
            <div className="src-info">Свечи скачаются в фоне — когда загрузка закончится, придёт уведомление.</div>
          </form>
        )}
        {asset?.user && !downloading(asset.symbol) && (
          <button type="button" className="link remove-asset" onClick={() => onRemoveAsset(asset.symbol)}>убрать «{asset.symbol}» из списка</button>
        )}
        {downloading(p.symbol) && <div className="src-info">свечи этого актива загружаются…</div>}
        {asset?.error && !downloading(p.symbol) && <div className="src-info warn-text">свечей нет — нажмите «Скачать свечи» вверху</div>}
        {pf && sets.length > 0 && (
          <>
            <label className="field col">
              <Label text="Биржа индикаторов" help="platform_exchange" />
              <select className="wide" value={p.platform_exchange} onChange={(e) => pickExchange(e.target.value)} data-testid="platform-exchange">
                {!pfExchanges.includes(p.platform_exchange) && <option value={p.platform_exchange}>{p.platform_exchange} — нет данных</option>}
                {pfExchanges.map((x) => <option key={x} value={x}>{x}</option>)}
              </select>
            </label>
            <label className="field">
              <Label text="Таймфрейм индикаторов" help="platform_tf" />
              <select value={p.platform_tf} onChange={(e) => set('platform_tf', e.target.value)} data-testid="platform-tf">
                {!pfTfs.includes(p.platform_tf) && <option value={p.platform_tf}>{p.platform_tf} — нет данных</option>}
                {pfTfs.map((x) => <option key={x} value={x}>{x}</option>)}
              </select>
            </label>
            {pfSet && <div className="src-info" data-testid="platform-info">{pfSet.count.toLocaleString('ru-RU')} значений · {fmtDate(pfSet.first_ts)} … {fmtDate(pfSet.last_ts)}</div>}
          </>
        )}
        {pf && sets.length === 0 && (
          <div className="src-info" data-testid="platform-empty">
            Индикаторов ещё нет. Положите CSV на сервер: <code>{platform?.path ?? 'btc_indicators.csv в папке data'}</code> — он прочитается сам.{' '}
            <button type="button" className="link" onClick={onPlatformReload}>проверить снова</button>
          </div>
        )}
        {pf && platform?.error && <div className="src-info bad-text" data-testid="platform-error">Файл не прочитан — {platform.error}</div>}
        {pf && !!platform?.skipped && <div className="src-info warn-text">в файле пропущено строк: {platform.skipped.toLocaleString('ru-RU')} (подробности — в журнале сервера)</div>}
        {!pf && <label className="field col">
          <Label text="Источник метрик (сигналы)" help="source" />
          <select className="wide" value={p.source} onChange={(e) => onSwitch({ source: e.target.value })}>
            {sources.map((s) => (
              <option key={s.id} value={s.id} disabled={!s.exists}>
                {s.label}{s.exists ? '' : ' — нет файла'}
              </option>
            ))}
          </select>
        </label>}
        {!pf && src && src.count > 0 && (
          <div className="src-info">
            {src.count.toLocaleString('ru-RU')} отчётов · {fmtDate(src.first_ts!)} … {fmtDate(src.last_ts!)}
          </div>
        )}
        <label className="field col">
          <Label text="Ликвидации из" help="liq_source" />
          <select className="wide" value={p.liq_source ?? ''} onChange={(e) => set('liq_source', e.target.value || null)}>
            <option value="">{pf ? 'нет' : 'того же источника'}</option>
            {sources.filter((s) => pf || s.id !== p.source).map((s) => (
              <option key={s.id} value={s.id} disabled={!s.exists}>{s.label}</option>
            ))}
          </select>
        </label>
        {liqSrc && !liqSrc.has_liq && <div className="src-info warn-text">в «{liqSrc.label}» нет данных о ликвидациях</div>}
      </Section>

      <Section title="Режим">
        {modeSelect}
        {(coin || deepCoin) && <Num label="Coin Index ≥" help="coin_index_min" value={p.coin_index_min} step={0.5} placeholder="например 10" onChange={(v) => set('coin_index_min', v)} />}
        {coin && <div className="src-info" data-testid="coin-mode-note">Монета — выбранный актив ({p.symbol.split('/')[0]}): входим в лонг в отчётах, где она есть в блоке Top Coin с Coin Index не ниже порога. Пороги Deep не используются.</div>}
        {deepCoin && <div className="src-info" data-testid="coin-mode-note">Вход — когда выполнены пороги Deep (как обычно, обе стороны) И выбранный актив ({p.symbol.split('/')[0]}) есть в блоке Top Coin этого же отчёта с Coin Index не ниже порога.</div>}
        {dual && (
          <>
            <label className="field col">
              <Label text="Второй источник" help="source2" />
              <select className="wide" value={p.source2 ?? ''} onChange={(e) => set('source2', e.target.value || null)} data-testid="source2">
                <option value="">— выберите —</option>
                {sources.filter((x) => x.id !== p.source).map((x) => <option key={x.id} value={x.id} disabled={!x.exists}>{x.label}</option>)}
              </select>
            </label>
            <Num label="Окно пары, мин" help="src2_pair_min" value={p.src2_pair_min} step={1} onChange={(v) => set('src2_pair_min', Math.max(1, v ?? 15))} />
            <div className="src-info" data-testid="coin-mode-note">Метрики берутся из двух источников одновременно: пороги секций «Лонг» и «Шорт» — для основного ({srcLabel}), пороги второго{src2Label ? ` (${src2Label})` : ''} — в секции ниже. Сигнал — когда выполнены оба набора.</div>
          </>
        )}
        {!coin && (
          <label className="field">
            <Label text="Сторона" help="side" />
            <select value={p.side} onChange={(e) => set('side', e.target.value as Side)}>
              <option value="both">лонг + шорт</option>
              <option value="long">только лонг</option>
              <option value="short">только шорт</option>
            </select>
          </label>
        )}
        {!coin && (
          <label className={pf ? 'field col' : 'field'}>
            <Label text="Метрика" help="only" />
            <select className={pf ? 'wide' : undefined} value={p.only ?? ''} onChange={(e) => set('only', (e.target.value || null) as Only)}>
              <option value="">{pf ? 'Delta Index и Scalp' : 'Local и Scalp (+ Global, если задан)'}</option>
              <option value="local">{pf ? 'только Delta Index' : 'только Local'}</option>
              <option value="scalp">только Scalp</option>
              {!pf && <option value="global">только Global</option>}
            </select>
          </label>
        )}
        <label className="field check">
          <input type="checkbox" checked={p.weekend_no_entry} onChange={(e) => setWeekend({ weekend_no_entry: e.target.checked })} data-testid="weekend-no-entry" />
          <Label text="не открывать позиции по сигналам в выходные" help="weekend_no_entry" />
        </label>
        <label className="field check">
          <input type="checkbox" checked={p.weekend_close} onChange={(e) => setWeekend({ weekend_close: e.target.checked })} data-testid="weekend-close" />
          <Label text="закрывать позиции перед выходными" help="weekend_close" />
        </label>
        {(p.weekend_no_entry || p.weekend_close) && <Num label="Закрытие недели раньше на" help="friday_close_before_min" value={p.friday_close_before_min} step={5} suffix="мин" onChange={(v) => set('friday_close_before_min', Math.max(0, v ?? 0))} />}
        <Num label="Подтверждение, отчётов" help="confirm" value={p.confirm} step={1} onChange={(v) => set('confirm', Math.max(1, Math.round(v ?? 1)))} />
      </Section>

      <Section title={coin ? 'Лонг: выход по DS' : pf ? 'Лонг: ≥' : 'Лонг: Deep ≥'} help="groupLong">
        {pf && <Num label="Delta Index ≥" help="di_min" value={p.di_min} step={10} onChange={(v) => set('di_min', v)} />}
        {!coin && !pf && <Num label="Local ≥" help="local_min" value={p.local_min} onChange={num('local_min')} />}
        {!coin && <Num label="Scalp ≥" help="scalp_min" value={p.scalp_min} onChange={num('scalp_min')} />}
        {!coin && <Num label="Scalp ≤ (верхняя граница)" help="long_scalp_max" value={p.long_scalp_max} placeholder="без границы" onChange={(v) => set('long_scalp_max', v)} />}
        {!coin && !pf && <Num label="Global ≥" help="global_min" value={p.global_min} placeholder="выкл" onChange={num('global_min')} />}
        {!coin && <CrossPicker side="long" metrics={pf ? PLATFORM_CROSS_METRICS : CROSS_METRICS} mode={p.long_cross} metric={p.long_cross_metric} issue={crossIssue(p, 'long')} onChange={(m, k) => onChange({ ...p, long_cross: m, long_cross_metric: k })} />}
        <Num label="Закрыть лонг при Scalp ≤" help="exit_long_ds" value={p.exit_long_ds} placeholder="выкл" onChange={(v) => set('exit_long_ds', v)} />
        <Num label="Закрыть лонг при Scalp ≥" help="exit_long_ds_max" value={p.exit_long_ds_max} placeholder="выкл" onChange={(v) => set('exit_long_ds_max', v)} />
      </Section>

      {!coin && <Section title={pf ? 'Шорт: ≤' : 'Шорт: Deep ≤'} help="groupShort">
        {pf ? <Num label="Delta Index ≤" help="short_di_max" value={p.short_di_max} step={10} onChange={(v) => set('short_di_max', v)} />
          : <Num label="Local ≤" help="short_local_max" value={p.short_local_max} onChange={num('short_local_max')} />}
        <Num label="Scalp ≤" help="short_scalp_max" value={p.short_scalp_max} onChange={num('short_scalp_max')} />
        <Num label="Scalp ≥ (нижняя граница)" help="short_scalp_min" value={p.short_scalp_min} placeholder="без границы" onChange={(v) => set('short_scalp_min', v)} />
        {!pf && <Num label="Global ≤" help="short_global_max" value={p.short_global_max} placeholder="выкл" onChange={num('short_global_max')} />}
        <CrossPicker side="short" metrics={pf ? PLATFORM_CROSS_METRICS : CROSS_METRICS} mode={p.short_cross} metric={p.short_cross_metric} issue={crossIssue(p, 'short')} onChange={(m, k) => onChange({ ...p, short_cross: m, short_cross_metric: k })} />
        <Num label="Закрыть шорт при Scalp ≥" help="exit_short_ds" value={p.exit_short_ds} placeholder="выкл" onChange={(v) => set('exit_short_ds', v)} />
        <Num label="Закрыть шорт при Scalp ≤" help="exit_short_ds_min" value={p.exit_short_ds_min} placeholder="выкл" onChange={(v) => set('exit_short_ds_min', v)} />
      </Section>}

      {dual && <Section title={`Второй источник${src2Label ? `: ${src2Label}` : ''}`} help="groupSrc2">
        <Num label="Лонг: Local ≥" help="src2_local_min" value={p.src2_local_min} placeholder="выкл" onChange={(v) => set('src2_local_min', v)} />
        <Num label="Лонг: Scalp ≥" help="src2_scalp_min" value={p.src2_scalp_min} placeholder="выкл" onChange={(v) => set('src2_scalp_min', v)} />
        <Num label="Лонг: Global ≥" help="src2_global_min" value={p.src2_global_min} placeholder="выкл" onChange={(v) => set('src2_global_min', v)} />
        <Num label="Шорт: Local ≤" help="src2_short_local_max" value={p.src2_short_local_max} placeholder="выкл" onChange={(v) => set('src2_short_local_max', v)} />
        <Num label="Шорт: Scalp ≤" help="src2_short_scalp_max" value={p.src2_short_scalp_max} placeholder="выкл" onChange={(v) => set('src2_short_scalp_max', v)} />
        <Num label="Шорт: Global ≤" help="src2_short_global_max" value={p.src2_short_global_max} placeholder="выкл" onChange={(v) => set('src2_short_global_max', v)} />
      </Section>}

      <Section title="Выход и издержки" help="groupExit">
        <TpEditor tps={p.tps} be={p.be_after_tp1} onChange={(t, b) => onChange({ ...p, tps: t, be_after_tp1: b })} unit={p.tp_unit} onUnit={(u) => set('tp_unit', u)} />
        <Num label="В безубыток после движения" help="be_after_move_pct" value={p.be_after_move_pct} step={0.1} suffix="%" placeholder="выкл" onChange={(v) => set('be_after_move_pct', v == null || v <= 0 ? null : v)} />
        <div className="field">
          <Label text="Стоп-лосс в" help="sl_unit" />
          <UnitSwitch value={p.sl_unit} onChange={(u) => set('sl_unit', u)} testId="sl-unit" />
        </div>
        <Num label="Стоп-лосс" help="sl_pct" value={p.sl_pct} step={p.sl_unit === 'atr' ? 0.25 : 0.5} suffix={p.sl_unit === 'atr' ? 'ATR' : '%'} onChange={num('sl_pct')} />
        {(p.sl_unit === 'atr' || p.tp_unit === 'atr') && (
          <>
            <label className="field">
              <Label text="ATR: таймфрейм" help="atr_tf" />
              <select value={p.atr_tf} onChange={(e) => set('atr_tf', e.target.value)} data-testid="atr-tf">
                {ATR_TFS.map((t) => <option key={t} value={t}>{t}</option>)}
              </select>
            </label>
            <Num label="ATR: период" help="atr_period" value={p.atr_period} step={1} onChange={(v) => set('atr_period', Math.min(200, Math.max(1, Math.round(v ?? 14))))} />
          </>
        )}
        <Num label="Депозит" help="deposit" value={p.deposit} step={1000} suffix="$" onChange={num('deposit')} />
        <Num label="Доля депозита на сделку" help="trade_pct" value={p.trade_pct} step={1} suffix="%" onChange={num('trade_pct')} />
        <Num label="Плечо" help="leverage" value={p.leverage} step={1} suffix="×" onChange={num('leverage')} />
        <label className="field check">
          <input type="checkbox" checked={p.liquidation_sim} onChange={(e) => set('liquidation_sim', e.target.checked)} />
          <Label text="моделировать ликвидацию" help="liquidation_sim" />
        </label>
        {p.liquidation_sim && <Num label="Поддерживающая маржа" help="maint_margin_pct" value={p.maint_margin_pct} step={0.1} suffix="%" onChange={(v) => set('maint_margin_pct', Math.max(0, v ?? 0))} />}
        <label className="field check">
          <input type="checkbox" checked={p.compound} onChange={(e) => set('compound', e.target.checked)} />
          <Label text="сложный процент (от текущего баланса)" help="compound" />
        </label>
        <Num label="Комиссия за сторону" help="fee" value={+(p.fee * 100).toFixed(4)} step={0.005} suffix="%" onChange={(v) => set('fee', (v ?? 0) / 100)} />
        <Num label="Проскальзывание" help="slip" value={+(p.slip * 100).toFixed(4)} step={0.005} suffix="%" onChange={(v) => set('slip', (v ?? 0) / 100)} />
        <Num label="Вход лимиткой, % движения цены" help="entry_limit_pct" value={p.entry_limit_pct ?? 0} step={0.1} suffix="%" onChange={(v) => set('entry_limit_pct', Math.max(0, v ?? 0))} />
        {!!p.entry_limit_pct && (
          <>
            <label className="field">
              <Label text="Куда ставить" help="entry_limit_dir" />
              <select value={p.entry_limit_dir ?? 'pullback'} onChange={(e) => set('entry_limit_dir', e.target.value as Params['entry_limit_dir'])} data-testid="limit-dir">
                <option value="pullback">на откат (лонг ниже, шорт выше)</option><option value="breakout">по ходу (лонг выше, шорт ниже)</option>
              </select>
            </label>
            <Num label="Ордер живёт" help="entry_limit_ttl_h" value={p.entry_limit_ttl_h ?? 4} step={1} suffix="ч" onChange={(v) => set('entry_limit_ttl_h', Math.max(0.1, v ?? 4))} />
            <label className="field check">
              <input type="checkbox" checked={!!p.entry_limit_adds} onChange={(e) => set('entry_limit_adds', e.target.checked)} data-testid="limit-adds" />
              <Label text="доборы пирамидинга тоже лимиткой" help="entry_limit_adds" />
            </label>
          </>
        )}
        <Num label="Фандинг, % годовых" help="funding_apr" value={p.funding_apr ?? 0} step={1} suffix="%" onChange={(v) => set('funding_apr', v ?? 0)} />
        {!!p.funding_apr && (
          <>
            <label className="field">
              <Label text="Период списания" help="funding_period_h" />
              <select value={p.funding_period_h ?? 8} onChange={(e) => set('funding_period_h', Number(e.target.value) as Params['funding_period_h'])} data-testid="funding-period">
                {[1, 2, 4, 8, 12, 24].map((h) => <option key={h} value={h}>{h} ч</option>)}
              </select>
            </label>
            <label className="field">
              <Label text="Кто платит" help="funding_mode" />
              <select value={p.funding_mode ?? 'signed'} onChange={(e) => set('funding_mode', e.target.value as Params['funding_mode'])} data-testid="funding-mode">
                <option value="signed">по знаку ставки (лонг платит, шорт получает)</option><option value="cost">платят обе стороны</option>
              </select>
            </label>
          </>
        )}
        <Num label="Пауза после стопа" help="cooldown_h" value={p.cooldown_h} step={1} suffix="ч" onChange={(v) => set('cooldown_h', v ?? 0)} />
        <label className="field check">
          <input type="checkbox" checked={p.sl_hold_strong} onChange={(e) => set('sl_hold_strong', e.target.checked)} />
          <Label text="не ставить SL, пока метрики сильны" help="sl_hold_strong" />
        </label>
        {p.sl_hold_strong && !p.sl_market && <div className="src-info warn-text">пока метрики выше порогов входа, убыток по позиции не ограничен</div>}
        <label className="field check" data-testid="sl-market">
          <input type="checkbox" checked={p.sl_market} onChange={(e) => set('sl_market', e.target.checked)} />
          <Label text="стоп-лосс по маркету (решает отчёт)" help="sl_market" />
        </label>
        {p.sl_market && <div className="src-info warn-text">стоп-ордера нет: между отчётами убыток по позиции не ограничен{p.sl_hold_strong ? '; «не ставить SL, пока метрики сильны» не нужна — правило отчёта её включает' : ''}</div>}
      </Section>

      <Section title="Пирамидинг и паузы" help="groupPyramid" open={p.pyramid_enabled || p.signal_gap_h > 0}>
        <Num label="Пауза между сигналами" help="signal_gap_h" value={p.signal_gap_h} step={1} suffix="ч" onChange={(v) => set('signal_gap_h', Math.max(0, v ?? 0))} />
        <label className="field check">
          <input type="checkbox" checked={p.pyramid_enabled} onChange={(e) => set('pyramid_enabled', e.target.checked)} />
          <Label text="пирамидинг (доборы в позицию)" help="pyramid_on" />
        </label>
        {p.pyramid_enabled && (
          <>
            <Num label="Максимум доборов" help="pyramid_max" value={p.pyramid_max} step={1} onChange={(v) => set('pyramid_max', Math.max(1, Math.round(v ?? 1)))} />
            <Num label="Размер добора" help="pyramid_pct" value={p.pyramid_pct} step={1} suffix="% деп." onChange={num('pyramid_pct')} />
            <Num label="Плечо доборов" help="pyramid_leverage" value={p.pyramid_leverage} step={1} suffix="×" placeholder="как у входа" onChange={(v) => set('pyramid_leverage', v == null || v <= 0 ? null : v)} />
            <label className="field check">
              <input type="checkbox" checked={p.pyramid_avg} onChange={(e) => set('pyramid_avg', e.target.checked)} />
              <Label text="пирамидинг усредняет позу" help="pyramid_avg" />
            </label>
            <Num label="Пауза между доборами" help="pyramid_gap_h" value={p.pyramid_gap_h} step={1} suffix="ч" onChange={(v) => set('pyramid_gap_h', Math.max(0, v ?? 0))} />
            <Num label="Движение от последнего входа" help="pyramid_move_pct" value={p.pyramid_move_pct} step={0.5} suffix="%" onChange={(v) => set('pyramid_move_pct', Math.max(0, v ?? 0))} />
            {p.pyramid_move_pct > 0 && (
              <label className="field">
                <Label text="Куда должна уйти цена" help="pyramid_move_dir" />
                <select value={p.pyramid_move_dir} onChange={(e) => set('pyramid_move_dir', e.target.value as Params['pyramid_move_dir'])}>
                  <option value="any">в любую сторону</option>
                  <option value="favor">в сторону позиции</option>
                  <option value="against">против позиции</option>
                </select>
              </label>
            )}
          </>
        )}
      </Section>

      {!pf && <Section title="Топ-коины" help="groupTop" open={p.top_enabled}>
        <label className="field check">
          <input type="checkbox" checked={p.top_enabled} onChange={(e) => set('top_enabled', e.target.checked)} />
          <Label text="торговать топ-коином отчёта" help="top_enabled" />
        </label>
        {p.top_enabled && (
          <>
            <label className="field">
              <Label text="Сторона" help="top_side" />
              <select value={p.top_side} onChange={(e) => set('top_side', e.target.value as Side)}>
                <option value="long">только лонг</option>
                <option value="short">только шорт</option>
                <option value="both">лонг + шорт</option>
              </select>
            </label>
            <TpEditor tps={p.top_tps} be={p.top_be_after_tp1} onChange={(t, b) => onChange({ ...p, top_tps: t, top_be_after_tp1: b })} />
            <Num label="Стоп-лосс" help="top_sl_pct" value={p.top_sl_pct} step={0.5} suffix="%" onChange={num('top_sl_pct')} />
            <Num label="Размер" help="top_size" value={p.top_size} step={10} suffix="$" onChange={num('top_size')} />
            <Num label="Комиссия за сторону" help="top_fee" value={+(p.top_fee * 100).toFixed(4)} step={0.005} suffix="%" onChange={(v) => set('top_fee', (v ?? 0) / 100)} />
            <Num label="Проскальзывание" help="top_slip" value={+(p.top_slip * 100).toFixed(4)} step={0.005} suffix="%" onChange={(v) => set('top_slip', (v ?? 0) / 100)} />
            <Num label="Держать / качать" help="top_days" value={p.top_days} step={0.5} suffix="сут" onChange={(v) => set('top_days', v ?? 3)} />
            <Num label="Значение в отчёте ≥" help="top_min_value" value={p.top_min_value} step={0.5} onChange={(v) => set('top_min_value', v ?? 0)} />
          </>
        )}
      </Section>}

      <Section title="Фильтр: тренд (EMA)" help="groupTrend" open={p.trend_enabled}>
        <label className="field check">
          <input type="checkbox" checked={p.trend_enabled} onChange={(e) => set('trend_enabled', e.target.checked)} />
          <Label text="торговать только по тренду" help="trend_on" />
        </label>
        {p.trend_enabled && (
          <>
            <div className="field col">
              <Label text="EMA (все сразу)" help="trend_emas" />
              <div className="ema-row">
                {EMAS.map((n) => (
                  <label key={n} className="check">
                    <input
                      type="checkbox"
                      checked={p.trend_emas.includes(n)}
                      onChange={(e) => set('trend_emas', EMAS.filter((x) => (x === n ? e.target.checked : p.trend_emas.includes(x))))}
                    />{' '}
                    {n}
                  </label>
                ))}
              </div>
              {p.trend_emas.length === 0 && <div className="src-info bad-text">выберите хотя бы одну EMA</div>}
            </div>
            <label className="field">
              <Label text="Таймфрейм EMA" help="trend_tf" />
              <select value={p.trend_tf} onChange={(e) => set('trend_tf', e.target.value)}>
                {['5m', '15m', '30m', '1h', '4h', '1d'].map((t) => <option key={t} value={t}>{t}</option>)}
              </select>
            </label>
          </>
        )}
      </Section>

      <Section title="Фильтр: остывание метрик" help="groupCool" open={coolMode !== 'off'}>
        <label className="field">
          <Label text="Режим" help="cool_mode" />
          <select value={coolMode} onChange={(e) => setCoolMode(e.target.value)}>
            <option value="off">выключен</option>
            <option value="drop">на X от экстремума</option>
            <option value="declines">N отчётов подряд</option>
          </select>
        </label>
        {coolMode !== 'off' && (
          <>
            <label className="field">
              <Label text="Метрика" help="cool_metric" />
              <select value={p.cool_metric} onChange={(e) => set('cool_metric', e.target.value as Params['cool_metric'])}>
                <option value="scalp">Deep Scalp</option>
                <option value="local">{pf ? 'Delta Index' : 'Deep Local'}</option>
                {!pf && <option value="global">Deep Global</option>}
              </select>
            </label>
            {coolMode === 'drop' ? (
              <Num label="Откат на" help="cool_drop" value={p.cool_drop} step={pf && p.cool_metric === 'local' ? 5 : 0.05} onChange={(v) => set('cool_drop', v)} />
            ) : (
              <Num label="Отчётов подряд" help="cool_declines" value={p.cool_declines} step={1} onChange={(v) => set('cool_declines', v == null ? null : Math.max(1, Math.round(v)))} />
            )}
          </>
        )}
      </Section>

      <Section title="Фильтр: ликвидации закончились" help="groupLiq" open={liqOn}>
        <label className="field check">
          <input type="checkbox" checked={liqOn} onChange={(e) => set('liq_hours', e.target.checked ? 12 : null)} />
          <Label text="включить" help="liq_on" />
        </label>
        {liqOn && (
          <>
            <Num label="Окно" help="liq_hours" value={p.liq_hours} step={1} suffix="ч" onChange={(v) => set('liq_hours', v)} />
            <Num label="Спад до доли пика" help="liq_frac" value={p.liq_frac} step={0.05} onChange={(v) => set('liq_frac', v ?? 0.25)} />
            <Num label="Всплеск ≥ перцентиль" help="liq_pct" value={p.liq_pct} step={5} onChange={(v) => set('liq_pct', v ?? 0)} />
          </>
        )}
      </Section>

        </>
      )}

      <Section title="Период" help="groupPeriod" open={!!(p.date_from || p.date_to)}>
        <label className="field">
          <Label text="С" help="date_from" />
          <input type="date" value={p.date_from ?? ''} onChange={(e) => set('date_from', e.target.value || null)} />
        </label>
        <label className="field">
          <Label text="По" help="date_to" />
          <input type="date" value={p.date_to ?? ''} onChange={(e) => set('date_to', e.target.value || null)} />
        </label>
      </Section>

      <button type="button" className="run" disabled={loading || !!tpErr} onClick={onRun} title={tpErr ?? undefined}>
        {loading ? <><span className="spinner light" /> Считаю…{elapsed > 0 ? ` ${elapsed} с` : ''}</> : tpErr ? (tf ? 'Исправьте настройки' : 'Исправьте тейки') : 'Запустить'}
      </button>
    </aside>
  );
}
