import { useCallback, useEffect, useRef, useState } from 'react';
import { addTradfiSignal, exampleTradfiSignal, getTradfiSignals, pauseTradfiSignal, removeTradfiSignal, testTradfiSignals } from '../api';
import { fmtUsd } from '../format';
import { HELP } from '../helpTexts';
import type { Params, TradfiInstrument, TradfiSignals, TradfiSignalSub } from '../types';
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
  const alive = useRef(true);
  const load = useCallback(() => {
    getTradfiSignals().then((d) => alive.current && setData(d)).catch((e) => alive.current && setError(message(e)));
  }, []);
  useEffect(() => {
    alive.current = true;
    load();
    const t = window.setInterval(load, REFRESH_MS);
    return () => {
      alive.current = false;
      window.clearInterval(t);
    };
  }, [load]);
  /** Действие с одним сообщением об итоге: ошибка сервера показывается как есть (в ней причина). */
  const act = useCallback(async (key: string, run: () => Promise<TradfiSignals>, done: string | ((d: TradfiSignals) => string)): Promise<boolean> => {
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
  }, [load]);
  return {
    data, error, notice, busy,
    watch: (name: string, params: Params) => act('watch', () => addTradfiSignal(name, params), `Сигналы по конфигу «${name}» включены — в Telegram пришло сообщение с настройками.`),
    pause: (s: TradfiSignalSub) => act(`pause${s.id}`, () => pauseTradfiSignal(s.id, !s.paused), s.paused ? `«${s.name}»: сигналы снова идут.` : `«${s.name}»: на паузе.`),
    remove: (s: TradfiSignalSub) => act(`remove${s.id}`, () => removeTradfiSignal(s.id), `«${s.name}»: сигналы выключены.`),
    example: (s: TradfiSignalSub) => act(`example${s.id}`, () => exampleTradfiSignal(s.id), (d) => `«${s.name}»: пример отправлен в Telegram${(d as TradfiSignals & { sent?: number }).sent === 2 ? ' (вход и итог)' : ''}.`),
    test: () => act('test', testTradfiSignals, 'Проверочное сообщение отправлено в Telegram.'),
  };
}
export type SignalsApi = ReturnType<typeof useTradfiSignals>;

const money = (v: number) => `${v > 0 ? '+' : v < 0 ? '−' : ''}${fmtUsd(Math.abs(v), Math.abs(v) >= 1000 ? 0 : 2)}`;

function Sub({ s, api }: { s: TradfiSignalSub; api: SignalsApi }) {
  const [confirm, setConfirm] = useState(false);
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
      <div className="add-asset-row tf-sub-actions">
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
    </div>
  );
}

/** Секция «Сигналы в Telegram»: включить сигналы по текущим настройкам, список отслеживаемых конфигов с итогами, пауза, пример, проверка связи. */
export default function TradfiSignalsSection({ p, instrument, api }: { p: Params; instrument: TradfiInstrument; api: SignalsApi }) {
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
      </div>
      {full && <div className="src-info warn-text">отслеживается максимум {d?.max}: удалите ненужные</div>}
      {d && d.subs.length > 0 && <div className="tf-subs">{d.subs.map((s) => <Sub key={s.id} s={s} api={api} />)}</div>}
      {d && !d.subs.length && !off && <div className="src-info">пока ничего не отслеживается</div>}
      {api.notice && <div className="src-info pos" data-testid="tf-signals-notice">{api.notice}</div>}
      {api.error && <div className="src-info bad-text" data-testid="tf-signals-error">{api.error}</div>}
    </div>
  );
}
