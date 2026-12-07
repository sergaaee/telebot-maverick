import { useCallback, useEffect, useRef, useState } from 'react';
import { addTradfiSignal, exampleTradfiSignal, getTradfiSignalConfig, getTradfiSignals, getTradfiTickers, pauseTradfiSignal, removeTradfiSignal, setTradfiAuto, testTradfiSignals } from '../api';
import { configText } from '../configIO';
import { fmtUsd } from '../format';
import { HELP } from '../helpTexts';
import type { Params, TradfiAutoEx, TradfiExchange, TradfiInstrument, TradfiSignals, TradfiSignalSub, TradfiTickers } from '../types';
import { visibleInterval } from '../visibleInterval';
import Help from './Help';
import { Label } from './fields';

const REFRESH_MS = 20000;
const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

/** Сигналы TradFi в Telegram: общее состояние на странице (список, действия, сообщения) — им пользуются и секция «Сигналы в Telegram», и кнопка в библиотеке наборов. */
export function useTradfiSignals() {
  const [data, setData] = useState<TradfiSignals | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [tickers, setTickers] = useState<TradfiTickers | null>(null);
  const alive = useRef(true);
  const load = useCallback(() => {
    getTradfiSignals().then((d) => alive.current && setData(d)).catch((e) => alive.current && setError(message(e)));
  }, []);
  useEffect(() => {
    alive.current = true;
    load();
    const stop = visibleInterval(load, REFRESH_MS);
    return () => {
      alive.current = false;
      stop();
    };
  }, [load]);
  /** Действие с одним сообщением об итоге: ошибка сервера показывается как есть (в ней причина). */
  const chain = useRef<Promise<unknown>>(Promise.resolve());
  const act = useCallback((key: string, run: () => Promise<TradfiSignals>, done: string | ((d: TradfiSignals) => string)): Promise<boolean> => {
    // действия идут строго по очереди: ответы быстрых подряд правок (доля, затем плечо) не должны обгонять друг друга и подменять свежие данные старыми
    const one = async (): Promise<boolean> => {
      setBusy(key);
      setError(null);
      setNotice(null);
      try {
        const d = await run();
        if (!alive.current) return true;
        setData(d);
        setNotice(typeof done === 'function' ? done(d) : done);
        return true;
      } catch (e) {
        if (alive.current) setError(message(e));
        load();
        return false;
      } finally {
        if (alive.current) setBusy(null);
      }
    };
    const result = chain.current.then(one);
    chain.current = result.catch(() => undefined);
    return result;
  }, [load]);
  return {
    data, error, notice, busy,
    watch: (name: string, params: Params) => act('watch', () => addTradfiSignal(name, params), `Сигналы по конфигу «${name}» включены — в Telegram пришло сообщение с настройками.`),
    pause: (s: TradfiSignalSub) => act(`pause${s.id}`, () => pauseTradfiSignal(s.id, !s.paused), s.paused ? `«${s.name}»: сигналы снова идут.` : `«${s.name}»: на паузе.`),
    remove: (s: TradfiSignalSub) => act(`remove${s.id}`, () => removeTradfiSignal(s.id, true), `«${s.name}»: сигналы выключены.`),
    setAuto: (s: TradfiSignalSub, exchange: string, patch: { open?: boolean; base?: 'config' | 'account'; trade_pct?: number | null; leverage?: number | null; stack?: number; foreign?: boolean }, done: string) =>
      act(`auto${s.id}${exchange}`, () => setTradfiAuto(s.id, { exchange, ...patch }), done),
    tickers,
    /** Таблица тикеров по биржам; check — ещё и спросить у подключённых счетов, есть ли такие контракты. */
    checkTickers: async (check: boolean) => {
      setBusy('tickers');
      setError(null);
      try {
        const t = await getTradfiTickers(check);
        if (alive.current) setTickers(t);
      } catch (e) {
        if (alive.current) setError(message(e));
      } finally {
        if (alive.current) setBusy(null);
      }
    },
    example: (s: TradfiSignalSub) => act(`example${s.id}`, () => exampleTradfiSignal(s.id), (d) => `«${s.name}»: пример отправлен в Telegram${(d as TradfiSignals & { sent?: number }).sent === 2 ? ' (вход и итог)' : ''}.`),
    test: () => act('test', testTradfiSignals, 'Проверочное сообщение отправлено в Telegram.'),
  };
}
export type SignalsApi = ReturnType<typeof useTradfiSignals>;

const money = (v: number) => `${v > 0 ? '+' : v < 0 ? '−' : ''}${fmtUsd(Math.abs(v), Math.abs(v) >= 1000 ? 0 : 2)}`;

const STATUS_TEXT: Record<string, string> = { pending: 'ждёт входа', opening: 'входит…', working: 'лимитный ордер ждёт исполнения', open: 'открыта', closing: 'закрывается', closed: 'закрыта', skipped: 'пропущена', failed: 'вход не удался', unknown: 'проверьте счёт' };
const num = (v: string): number | null => {
  const n = Number(v.replace(',', '.'));
  return v.trim() !== '' && Number.isFinite(n) && n > 0 ? n : null;
};

/** Одна биржа в автоторговле конфига: «открывать», тикер, база размера, своя доля и плечо. */
function AutoRow({ s, ex, api }: { s: TradfiSignalSub; ex: TradfiExchange; api: SignalsApi }) {
  const a: TradfiAutoEx = s.auto[ex.name] ?? { open: false, base: 'config', trade_pct: null, leverage: null, stack: 1, foreign: false };
  const ticker = s.tickers[ex.name];
  const [pct, setPct] = useState(a.trade_pct == null ? '' : String(a.trade_pct));
  const [lev, setLev] = useState(a.leverage == null ? '' : String(a.leverage));
  const [stack, setStack] = useState(String(a.stack ?? 1));
  useEffect(() => setStack(String(a.stack ?? 1)), [a.stack]);
  useEffect(() => setPct(a.trade_pct == null ? '' : String(a.trade_pct)), [a.trade_pct]);
  useEffect(() => setLev(a.leverage == null ? '' : String(a.leverage)), [a.leverage]);
  const live = s.trades.map((t) => t.ex[ex.name]).filter((x): x is string => !!x && !['closed', 'skipped', 'failed'].includes(x));
  const mode = ex.connected ? (ex.copy ? 'боевой счёт · Copy Trading (копируют подписчики)' : ex.testnet ? 'тестовая сеть' : 'боевой счёт') : `симуляция: счёт не подключён${ex.name === 'risex' ? ' (в боте: /risex)' : ex.name === 'blofin' ? ' (в боте: /blofin)' : ''}`;
  return (
    <div className="tf-auto-row" data-testid={`tf-auto-${s.id}-${ex.name}`}>
      <label className="check">
        <input type="checkbox" checked={a.open} disabled={!!api.busy || !ticker || !api.data?.auto_enabled} data-testid={`tf-auto-open-${s.id}-${ex.name}`}
          onChange={(e) => void api.setAuto(s, ex.name, { open: e.target.checked }, `«${s.name}»: на ${ex.label} ${e.target.checked ? 'позиции будут открываться по сигналам' : 'открытие по сигналам выключено'}.`)} />
        <b> {ex.label}</b> <span className="muted">· {ticker ?? 'тикера нет'} · {mode}</span>
      </label>
      {live.length > 0 && <div className="src-info">{live.map((x) => STATUS_TEXT[x] ?? x).join(', ')}</div>}
      {a.open && (
        <div className="tf-auto-size">
          <select value={a.base} onChange={(e) => void api.setAuto(s, ex.name, { base: e.target.value as 'config' | 'account' }, `«${s.name}»: база размера на ${ex.label} изменена.`)} aria-label={`${ex.label}: от чего считать размер`}>
            <option value="config">от депозита конфига</option>
            <option value="account">от капитала счёта</option>
          </select>
          <span className="input-wrap"><input type="text" inputMode="decimal" className="tf-in" placeholder="доля как в конфиге" value={pct} onChange={(e) => setPct(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && e.currentTarget.blur()} aria-label={`${ex.label}: доля на сделку`}
            onBlur={() => num(pct) !== a.trade_pct && void api.setAuto(s, ex.name, { trade_pct: num(pct) }, `«${s.name}»: доля на сделку для ${ex.label} сохранена.`)} /><em>%</em></span>
          <span className="input-wrap"><input type="text" inputMode="decimal" className="tf-in" placeholder="плечо как в конфиге" value={lev} onChange={(e) => setLev(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && e.currentTarget.blur()} aria-label={`${ex.label}: плечо`}
            onBlur={() => num(lev) !== a.leverage && void api.setAuto(s, ex.name, { leverage: num(lev) }, `«${s.name}»: плечо для ${ex.label} сохранено.`)} /><em>×</em></span>
          <span className="input-wrap" title="Сколько позиций этого конфига держать по одному тикеру на бирже: 1 — одна, больше — каждый новый сигнал открывает свою позицию со своим объёмом, стопом и тейками">
            <input type="text" inputMode="numeric" className="tf-in tf-in-n" value={stack} onChange={(e) => setStack(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && e.currentTarget.blur()} aria-label={`${ex.label}: позиций по тикеру`} data-testid={`tf-auto-stack-${s.id}-${ex.name}`}
              onBlur={() => {
                const n = Number(stack);
                if (!Number.isInteger(n) || n < 1) return setStack(String(a.stack ?? 1));
                if (n !== (a.stack ?? 1)) void api.setAuto(s, ex.name, { stack: n }, `«${s.name}»: позиций по тикеру на ${ex.label} — ${n}.`);
              }} /><em>поз. по тикеру</em><Help text={HELP.tradfi_autotrade_stack} /></span>
          <label className="check" title="Входить и рядом с позицией по тикеру, которую бот не вёл (ручная сделка, другой конфиг)">
            <input type="checkbox" checked={!!a.foreign} disabled={!!api.busy} data-testid={`tf-auto-foreign-${s.id}-${ex.name}`}
              onChange={(e) => void api.setAuto(s, ex.name, { foreign: e.target.checked }, `«${s.name}»: на ${ex.label} ${e.target.checked ? 'чужие позиции не мешают входу (бот ведёт только свои)' : 'при чужой позиции по тикеру вход пропускается'}.`)} />
            <em> игнор. чужих поз.</em><Help text={HELP.tradfi_autotrade_foreign} />
          </label>
        </div>
      )}
    </div>
  );
}

function Sub({ s, api, onApply }: { s: TradfiSignalSub; api: SignalsApi; onApply?: (text: string) => string | null }) {
  const [confirm, setConfirm] = useState(false);
  const [auto, setAuto] = useState(false);
  const [applyErr, setApplyErr] = useState<string | null>(null);
  /** Применяет настройки конфига на странице бэктеста (как загрузка набора): страница пересчитывается с ними; сам конфиг и его подписка не меняются. */
  const apply = async () => {
    setApplyErr(null);
    try {
      const c = await getTradfiSignalConfig(s.id);
      const err = onApply?.(configText(c.params));
      if (err) setApplyErr(err);
    } catch (e) {
      setApplyErr(message(e));
    }
  };
  const exchanges = api.data?.exchanges ?? [];
  const on = exchanges.filter((e) => s.auto[e.name]?.open);
  const openPositions = s.trades.filter((t) => Object.values(t.ex).some((x) => ['open', 'opening', 'closing'].includes(x))).length;
  return (
    <div className={`tf-sub${s.paused ? ' paused' : ''}`} data-testid={`tf-sub-${s.id}`}>
      <div className="tf-sub-head">
        <b>{s.name}</b> <span className="muted">· {s.coin}{s.paused ? ' · на паузе' : ''}</span>
      </div>
      <div className="src-info" data-testid={`tf-sub-stats-${s.id}`}>
        {s.closed ? <>закрыто {s.closed}, в плюс {s.wins}, итого <span className={s.pnl >= 0 ? 'pos' : 'neg'}>{money(s.pnl)}</span></> : 'сделок по сигналам ещё нет'}
        {s.open ? ` · открыто ${s.open}` : ''}{s.queued ? ` · ждёт отправки ${s.queued}` : ''}
      </div>
      {s.problem && <div className="src-info warn-text" data-testid={`tf-sub-problem-${s.id}`}>сигналов не будет: {s.problem}</div>}
      {s.error && <div className="src-info bad-text">{s.error}</div>}
      <div className="src-info" data-testid={`tf-sub-auto-summary-${s.id}`}>
        🤖 {on.length ? `торгует: ${on.map((e) => e.label).join(', ')}` : 'автоторговля выключена'}{openPositions ? ` · позиций на биржах: ${openPositions}` : ''}
      </div>
      <div className="add-asset-row tf-sub-actions">
        {onApply && <button type="button" className="ghost" onClick={() => void apply()} data-testid={`tf-sub-apply-${s.id}`} title={HELP.tradfi_signals_apply}>↩ В бэктест</button>}
        <button type="button" className="ghost" onClick={() => setAuto(!auto)} aria-expanded={auto} data-testid={`tf-sub-auto-toggle-${s.id}`}>{auto ? '▾' : '▸'} 🤖 Автоторговля</button>
        <button type="button" className="ghost" disabled={!!api.busy} onClick={() => void api.pause(s)} data-testid={`tf-sub-pause-${s.id}`}>{s.paused ? '▶ Снять с паузы' : '⏸ Пауза'}</button>
        <button type="button" className="ghost" disabled={!!api.busy} onClick={() => void api.example(s)} data-testid={`tf-sub-example-${s.id}`} title={HELP.tradfi_signals_example}>Пример</button>
        {confirm ? (
          <>
            <button type="button" className="ghost" disabled={!!api.busy} onClick={() => void api.remove(s)} data-testid={`tf-sub-remove-${s.id}`}>Удалить?</button>
            <button type="button" className="link" onClick={() => setConfirm(false)}>нет</button>
          </>
        ) : (
          <button type="button" className="ghost" disabled={!!api.busy} onClick={() => setConfirm(true)} data-testid={`tf-sub-delete-${s.id}`} aria-label={`Выключить сигналы «${s.name}»`}>✕</button>
        )}
      </div>
      {applyErr && <div className="src-info bad-text" data-testid={`tf-sub-apply-error-${s.id}`}>{applyErr}</div>}
      {confirm && openPositions > 0 && <div className="src-info warn-text">по конфигу открыты позиции на биржах: после удаления бот перестанет их вести (безубыток, закрытие по развороту и перед выходными). Стоп и тейки на бирже останутся.</div>}
      {auto && (
        <div className="tf-auto" data-testid={`tf-auto-block-${s.id}`}>
          <div className="src-info">Автоторговля <Help text={HELP.tradfi_autotrade} /> · тикеры бирж — кнопка «Проверить тикеры» выше · размер <Help text={HELP.tradfi_autotrade_size} /> · «открывать» <Help text={HELP.tradfi_autotrade_open} /></div>
          {!api.data?.auto_enabled && <div className="src-info warn-text">автоторговля TradFi выключена на сервере (TRADFI_AUTOTRADE=false)</div>}
          {exchanges.map((e) => <AutoRow key={e.name} s={s} ex={e} api={api} />)}
        </div>
      )}
    </div>
  );
}

/** Результат проверки тикеров (кнопка «Проверить тикеры» рядом с «Проверить связь»): как каждый инструмент называется на биржах и, если счёт подключён, есть ли такой контракт. */
function TickersResult({ api }: { api: SignalsApi }) {
  const t = api.tickers;
  if (!t) return null;
  return (
    <div className="tf-tickers" data-testid="tf-tickers">
      <div className="src-info"><b>Тикеры по биржам</b> (✓ — контракт есть на подключённом счёте, ✗ — нет, без отметки — счёт не подключён)</div>
      {t.rows.map((r) => (
        <div className="src-info" key={r.instrument} data-testid={`tf-tickers-${r.instrument}`}>
          <b>{r.instrument.toUpperCase()}</b>:{' '}
          {t.exchanges.map((e) => {
            const x = r.ex[e.name];
            if (!x || !x.ticker) return <span key={e.name} className="muted">{e.label}: нет · </span>;
            const c = x.check;
            const mark = c == null ? '' : c.ok === true ? ' ✓' : c.ok === false ? ' ✗' : ' ?';
            const extra = c && c.ok ? [c.price != null ? `цена ${c.price}` : '', c.max_leverage ? `до ${c.max_leverage}×` : ''].filter(Boolean).join(', ') : c?.note ?? '';
            return <span key={e.name} className={c?.ok === false ? 'bad-text' : ''}>{e.label}: {x.ticker}{mark}{extra ? ` (${extra})` : ''} · </span>;
          })}
        </div>
      ))}
    </div>
  );
}

/** Секция «Сигналы в Telegram»: включить сигналы по текущим настройкам, список отслеживаемых конфигов с итогами, пауза, пример, проверка связи. */
export default function TradfiSignalsSection({ p, instrument, api, onApply }: { p: Params; instrument: TradfiInstrument; api: SignalsApi; onApply?: (text: string) => string | null }) {
  const today = new Date().toISOString().slice(5, 10).split('-').reverse().join('.');
  const [name, setName] = useState('');
  const shown = name || `${instrument.label} ${today}`;
  useEffect(() => setName(''), [instrument.id]);
  const d = api.data;
  const off = d && !d.enabled;
  const unlinked = d && d.enabled && !d.telegram;
  const full = d ? d.subs.length >= d.max : false;
  const watch = async () => {
    if (await api.watch(shown.trim(), p)) setName('');
  };
  return (
    <div data-testid="tf-signals" className="tf-presets">
      {off && <div className="src-info warn-text" data-testid="tf-signals-off">Отправка сигналов не работает: {d.problem}</div>}
      {unlinked && <div className="src-info warn-text" data-testid="tf-signals-unlinked">Telegram не привязан: откройте меню профиля вверху (👤), нажмите «привязать Telegram» и отправьте боту{d.bot ? ` @${d.bot}` : ''} команду /link с кодом.</div>}
      {d && d.enabled && d.errors.map((e) => <div key={e} className="src-info bad-text">{e}</div>)}
      <label className="field col">
        <Label text="Имя в сообщениях" help="tradfi_signals_name" />
        <input type="text" className="wide" value={shown} maxLength={60} onChange={(e) => setName(e.target.value)} data-testid="tf-signals-name" />
      </label>
      <div className="add-asset-row">
        <button type="button" className="ghost" onClick={() => void watch()} disabled={!!api.busy || !shown.trim() || !!off || full} data-testid="tf-signals-watch">🔔 Следить за этими настройками</button>
        <Help text={HELP.tradfi_signals_watch} />
        <button type="button" className="ghost" onClick={() => void api.test()} disabled={!!api.busy || !!off || !d?.telegram} data-testid="tf-signals-test" title={HELP.tradfi_signals_test}>Проверить связь</button>
        <button type="button" className="ghost" disabled={!!api.busy} onClick={() => void api.checkTickers(true)} data-testid="tf-tickers-check" title={HELP.tradfi_autotrade_tickers}>Проверить тикеры</button>
      </div>
      <TickersResult api={api} />
      {full && <div className="src-info warn-text">отслеживается максимум {d?.max}: удалите ненужные</div>}
      {d && d.subs.length > 0 && <div className="tf-subs">{d.subs.map((s) => <Sub key={s.id} s={s} api={api} onApply={onApply} />)}</div>}
      {d && !d.subs.length && !off && <div className="src-info">пока ничего не отслеживается</div>}
      {api.notice && <div className="src-info pos" data-testid="tf-signals-notice">{api.notice}</div>}
      {api.error && <div className="src-info bad-text" data-testid="tf-signals-error">{api.error}</div>}
    </div>
  );
}
