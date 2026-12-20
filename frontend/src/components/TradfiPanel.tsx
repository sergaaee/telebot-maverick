import type { ReactNode } from 'react';
import { fmtTs } from '../format';
import { HELP } from '../helpTexts';
import { BOOK_SOURCE_NAMES, FRAME_NAMES, LIMIT_MAX_PCT, LIMIT_MAX_TTL_H, OPS, TRADFI_FRAMES, TRADFI_PERIODS, defaultTradfi, exitProblem, limitProblem, liquidationMove, parseTf, ruleCrossProblem, usesAtr } from '../tradfi';
import { ATR_TFS } from '../tps';
import type { BacktestResult, Params, TradfiBookSource, TradfiCondition, TradfiCross, TradfiExit, TradfiInstrument, TradfiParams, TradfiSignal, TradfiStatus, TradfiTrendSide } from '../types';
import Help from './Help';
import { Label, Num, Section, Txt, UnitSwitch } from './fields';
import TradfiPresets from './TradfiPresets';
import TradfiSignalsSection, { useTradfiSignals } from './TradfiSignals';

interface Props {
  p: Params;
  onChange: (p: Params) => void;
  instruments: TradfiInstrument[];
  instrument: TradfiInstrument | undefined;
  /** смена инструмента: App сохраняет текущие настройки и подхватывает сохранённые для нового */
  onSwitch: (symbol: string) => void;
  /** результат последнего расчёта (сколько раз сработало каждое правило) */
  result: BacktestResult | null;
  status: TradfiStatus | null;
  /** выбор режима входа («Вход по»): общий для всех режимов, рисуется в ParamsPanel */
  modeSelect: ReactNode;
  setWeekend: (patch: Partial<Pick<Params, 'weekend_no_entry' | 'weekend_close'>>) => void;
  /** применить набор tradfi_smart (JSON-текст): возвращает текст ошибки или null */
  onApplyPreset: (text: string) => string | null;
  /** набор tradfi_smart (JSON-текст) -> параметры бэктеста без применения к странице; при ошибке бросает исключение с понятным текстом */
  onWatchPreset: (text: string, symbol: string) => { params: Params; name: string | null };
}

const TAKE_FIELDS = ['take', 'take2', 'take3'] as const;
const dt = (sec: number | null | undefined) => (sec ? fmtTs(sec * 1000) : '—');

/** Правила сигналов: условия на глубины стакана, «и» внутри правила, «или» между правилами. */
function SignalsEditor({ t, setT, depths, result }: { t: TradfiParams; setT: (patch: Partial<TradfiParams>) => void; depths: string[]; result: BacktestResult | null }) {
  const upd = (i: number, patch: Partial<TradfiSignal>) => setT({ signals: t.signals.map((s, k) => (k === i ? { ...s, ...patch } : s)) });
  const updCond = (i: number, j: number, patch: Partial<TradfiCondition>) => upd(i, { conditions: t.signals[i].conditions.map((c, k) => (k === j ? { ...c, ...patch } : c)) });
  const addCond = (i: number) => upd(i, { conditions: [...t.signals[i].conditions, { depth: depths[Math.min(1, depths.length - 1)] ?? '3', op: t.signals[i].color === 'up' ? '>' : '<=', value: '' }] });
  const add = (color: 'up' | 'down') =>
    setT({ signals: [...t.signals, { color, on: true, conditions: [{ depth: depths[Math.min(1, depths.length - 1)] ?? '3', op: color === 'up' ? '>' : '<=', value: '' }] }] });
  const rules = result?.tradfi?.rules ?? [];
  return (
    <>
      {t.signals.map((s, i) => {
        const rule = rules.find((r) => r.number === i + 1);
        return (
          <div className={`tf-rule ${s.color}${s.on ? '' : ' off'}`} key={i} data-testid={`tf-rule-${i}`}>
            <div className="tf-rule-head">
              <label className="check" title="Правило включено"><input type="checkbox" checked={s.on} onChange={(e) => upd(i, { on: e.target.checked })} aria-label={`Правило ${i + 1} включено`} /></label>
              <b>№{i + 1}</b>
              <select value={s.color} onChange={(e) => upd(i, { color: e.target.value as 'up' | 'down' })} aria-label={`Правило ${i + 1}: сторона`}>
                <option value="up">▲ лонг</option>
                <option value="down">▼ шорт</option>
              </select>
              <Help text={HELP.tradfi_rule_color} />
              <button type="button" className="link tf-del" onClick={() => setT({ signals: t.signals.filter((_, k) => k !== i) })} title="Удалить правило">✕</button>
            </div>
            {s.conditions.map((c, j) => (
              <div className="tf-cond" key={j}>
                <select value={c.depth} onChange={(e) => updCond(i, j, { depth: e.target.value })} aria-label={`Правило ${i + 1}, условие ${j + 1}: глубина`}>
                  {!depths.includes(c.depth) && <option value={c.depth}>{c.depth} % (нет)</option>}
                  {depths.map((d) => <option key={d} value={d}>{d} %</option>)}
                </select>
                <select value={c.op} onChange={(e) => updCond(i, j, { op: e.target.value as TradfiCondition['op'] })} aria-label={`Правило ${i + 1}, условие ${j + 1}: сравнение`}>
                  {OPS.map((o) => <option key={o.value} value={o.value}>{o.text}</option>)}
                </select>
                <input type="text" inputMode="decimal" className={`tf-in${c.value.trim() !== '' && Number.isNaN(parseTf(c.value)) ? ' bad' : ''}`} value={c.value} placeholder="порог"
                  onChange={(e) => updCond(i, j, { value: e.target.value })} aria-label={`Правило ${i + 1}, условие ${j + 1}: порог`} />
                <button type="button" className="link tf-del" onClick={() => upd(i, { conditions: s.conditions.filter((_, k) => k !== j) })} title="Убрать условие">✕</button>
                <select className="tf-cross" value={c.cross ?? 'level'} onChange={(e) => updCond(i, j, { cross: e.target.value === 'level' ? undefined : (e.target.value as TradfiCross) })}
                  aria-label={`Правило ${i + 1}, условие ${j + 1}: когда срабатывает`} data-testid={`tf-cross-${i}-${j}`}>
                  <option value="level">по уровню</option>
                  <option value="up">при пересечении вверх</option>
                  <option value="down">при пересечении вниз</option>
                </select>
                <Help text={HELP.tradfi_cond_cross} />
              </div>
            ))}
            {ruleCrossProblem(s) && <div className="src-info warn-text" data-testid={`tf-cross-issue-${i}`}>{ruleCrossProblem(s)}</div>}
            <div className="tf-rule-foot">
              <button type="button" className="link" onClick={() => addCond(i)}>＋ условие</button>
              {rule && <span className={rule.state ? 'warn-text' : 'muted'}>{rule.state ? `не работает: ${rule.state}` : `сработало ${rule.matches}`}</span>}
            </div>
          </div>
        );
      })}
      <div className="add-asset-row">
        <button type="button" className="ghost" onClick={() => add('up')} data-testid="tf-add-up">＋ ▲ правило лонга</button>
        <button type="button" className="ghost" onClick={() => add('down')} data-testid="tf-add-down">＋ ▼ правило шорта</button>
      </div>
      {!t.signals.some((s) => s.on) && <div className="src-info bad-text">нет ни одного включённого правила — сделок не будет</div>}
    </>
  );
}

/** Выход одной стороны: число тейков (1–3), уровень и доля каждого, стоп, безубыток. Доли хранятся отдельно для каждого числа тейков. */
function ExitEditor({ e, onChange, side, liq }: { e: TradfiExit; onChange: (e: TradfiExit) => void; side: 'long' | 'short'; liq: number | null }) {
  const n = Number(e.takeCount) || 1;
  const key = String(n) as '1' | '2' | '3';
  const shares = e.shares[key];
  const problem = exitProblem(e);
  const sum = shares.reduce((a, v) => a + (parseTf(v) || 0), 0);
  const stop = parseTf(e.stop);
  const moveBad = Number.isNaN(parseTf(e.breakevenMove ?? ''));
  const takeAtr = e.takeUnit === 'atr', stopAtr = e.stopUnit === 'atr';
  const periodNum = parseTf(e.atrPeriod ?? '');
  const periodBad = periodNum == null || !Number.isInteger(periodNum) || periodNum < 1 || periodNum > 200;
  const setShare = (i: number, v: string) => onChange({ ...e, shares: { ...e.shares, [key]: shares.map((x, k) => (k === i ? v : x)) } });
  return (
    <div className="tp-editor" data-testid={`tf-exit-${side}`}>
      <div className="field">
        <Label text="Тейков" help="tradfi_take_count" />
        <div className="seg seg-sm">
          {[1, 2, 3].map((k) => (
            <button type="button" key={k} className={n === k ? 'on' : ''} onClick={() => onChange({ ...e, takeCount: String(k), breakeven: k > 1 && e.breakeven })}>{k}</button>
          ))}
        </div>
      </div>
      <div className="field">
        <Label text="Тейки в" help="tradfi_unit_take" />
        <UnitSwitch value={e.takeUnit ?? 'pct'} onChange={(u) => onChange({ ...e, takeUnit: u })} testId={`tf-take-unit-${side}`} />
      </div>
      <div className="tp-head">
        <span />
        <span>расстояние <Help text={HELP.tradfi_take_level} /></span>
        <span>закрыть <Help text={HELP.tradfi_take_share} /></span>
      </div>
      {TAKE_FIELDS.slice(0, n).map((f, i) => (
        <div className="tp-row" key={f}>
          <b>TP{i + 1}</b>
          <span className="input-wrap">
            <input type="text" inputMode="decimal" className="tf-in" value={e[f]} onChange={(ev) => onChange({ ...e, [f]: ev.target.value })} aria-label={`${side === 'long' ? 'Лонг' : 'Шорт'}: тейк ${i + 1}`} data-testid={`tf-take-${side}-${i + 1}`} />
            <em>{takeAtr ? 'ATR' : '%'}</em>
          </span>
          <span className="input-wrap">
            <input type="text" inputMode="decimal" className="tf-in" value={shares[i]} onChange={(ev) => setShare(i, ev.target.value)} aria-label={`${side === 'long' ? 'Лонг' : 'Шорт'}: доля тейка ${i + 1}`} />
            <em>%</em>
          </span>
        </div>
      ))}
      <div className={`tp-sum ${problem ? 'bad' : 'ok'}`}>Σ долей: {Number(sum.toFixed(4))}%{problem ? ` — ${problem}` : ''}</div>
      <div className="field">
        <Label text="Стоп-лосс в" help="tradfi_unit_stop" />
        <UnitSwitch value={e.stopUnit ?? 'pct'} onChange={(u) => onChange({ ...e, stopUnit: u })} testId={`tf-stop-unit-${side}`} />
      </div>
      <Txt label="Стоп-лосс" help="tradfi_stop" value={e.stop} onChange={(v) => onChange({ ...e, stop: v })} suffix={stopAtr ? 'ATR' : '%'} invalid={!(stop != null && stop > 0)} testId={`tf-stop-${side}`} />
      {usesAtr(e) && (
        <>
          <label className="field">
            <Label text="ATR: таймфрейм" help="tradfi_atr_tf" />
            <select value={e.atrTf ?? '15m'} onChange={(ev) => onChange({ ...e, atrTf: ev.target.value })} data-testid={`tf-atr-tf-${side}`}>
              {ATR_TFS.map((t) => <option key={t} value={t}>{t}</option>)}
            </select>
          </label>
          <Txt label="ATR: период" help="tradfi_atr_period" value={e.atrPeriod ?? '14'} onChange={(v) => onChange({ ...e, atrPeriod: v })} invalid={periodBad} testId={`tf-atr-period-${side}`} />
        </>
      )}
      <label className="field check">
        <input type="checkbox" checked={e.breakeven && n > 1} disabled={n < 2} onChange={(ev) => onChange({ ...e, breakeven: ev.target.checked })} />
        <Label text="В безубыток после 1-го тейка" help="tradfi_breakeven" />
      </label>
      <Txt label="В безубыток после движения" help="tradfi_breakeven_move" value={e.breakevenMove} onChange={(v) => onChange({ ...e, breakevenMove: v })} suffix="%" placeholder="выкл" testId={`tf-be-move-${side}`}
           invalid={moveBad} />
      {liq != null && stop != null && stop >= liq && !stopAtr && <div className="src-info warn-text">стоп не ближе ликвидации ({liq.toFixed(2)} %): сработает ликвидация</div>}
    </div>
  );
}

/** Фильтр тренда стороны: цена выше (ниже) всех выбранных EMA на всех выбранных таймфреймах. */
function TrendEditor({ side, tr, onChange }: { side: 'long' | 'short'; tr: TradfiTrendSide; onChange: (t: TradfiTrendSide) => void }) {
  const toggle = <T extends number | string>(list: T[], v: T, all: T[]) => all.filter((x) => (x === v ? !list.includes(v) : list.includes(x)));
  const active = tr.periods.length > 0 && tr.frames.length > 0;
  return (
    <div data-testid={`tf-trend-${side}`} className="tf-trend">
      <label className="field">
        <Label text="Цена" help="tradfi_trend_dir" />
        <select value={tr.direction} onChange={(e) => onChange({ ...tr, direction: e.target.value as 'above' | 'below' })}>
          <option value="above">выше EMA</option>
          <option value="below">ниже EMA</option>
        </select>
      </label>
      <div className="field col">
        <Label text="Периоды EMA" help="tradfi_trend_periods" />
        <div className="ema-row">
          {TRADFI_PERIODS.map((n) => (
            <label key={n} className="check"><input type="checkbox" checked={tr.periods.includes(n)} onChange={() => onChange({ ...tr, periods: toggle(tr.periods, n, TRADFI_PERIODS) })} /> {n}</label>
          ))}
        </div>
      </div>
      <div className="field col">
        <Label text="Таймфреймы" help="tradfi_trend_frames" />
        <div className="ema-row">
          {TRADFI_FRAMES.map((f) => (
            <label key={f} className="check"><input type="checkbox" checked={tr.frames.includes(f)} onChange={() => onChange({ ...tr, frames: toggle(tr.frames, f, TRADFI_FRAMES) })} /> {FRAME_NAMES[f]}</label>
          ))}
        </div>
      </div>
      <div className="src-info">{active ? `фильтр действует: ${tr.periods.length * tr.frames.length} сочетаний` : 'фильтр выключен (нужны и период, и таймфрейм)'}</div>
    </div>
  );
}

export default function TradfiPanel({ p, onChange, instruments, instrument, onSwitch, result, status, modeSelect, setWeekend, onApplyPreset, onWatchPreset }: Props) {
  const signals = useTradfiSignals();
  const t = p.tradfi ?? defaultTradfi();
  const setT = (patch: Partial<TradfiParams>) => onChange({ ...p, tradfi: { ...t, ...patch } });
  const setExit = (side: 'long' | 'short', e: TradfiExit) => setT({ exits: { ...t.exits, [side]: e } });
  const setTrend = (side: 'long' | 'short', tr: TradfiTrendSide) => setT({ trend: { ...t.trend, [side]: tr } });
  const source: TradfiBookSource | null = t.source ?? instrument?.default_source ?? null;
  const depths = instrument?.depths ?? ['1.5', '3', '5', '8'];
  const maxLev = instrument?.max_leverage ?? 25;
  const liqL = liquidationMove(1, Math.max(p.leverage, 1), maxLev);
  const liqS = liquidationMove(-1, Math.max(p.leverage, 1), maxLev);
  const res = result?.tradfi && result.symbol === p.symbol ? result.tradfi : null;
  const limitOn = (parseTf(t.limitPct) ?? 0) > 0;
  const bookUntil = source && status?.book_until ? status.book_until[source] : null;
  return (
    <>
      <Section title="Данные TradFi" help="tradfi_data">
        <label className="field col">
          <Label text="Инструмент" help="tradfi_instrument" />
          <select className="wide" value={p.symbol} onChange={(e) => onSwitch(e.target.value)} data-testid="tf-instrument">
            {instruments.map((i) => <option key={i.id} value={i.symbol}>{i.label} · {i.coin}</option>)}
          </select>
        </label>
        <label className="field col">
          <Label text="Стакан для сигналов" help="tradfi_source" />
          <select className="wide" value={source ?? ''} onChange={(e) => setT({ source: e.target.value as TradfiBookSource })} data-testid="tf-source">
            {(instrument?.sources ?? []).map((s) => <option key={s} value={s}>{BOOK_SOURCE_NAMES[s]}</option>)}
          </select>
        </label>
        <label className="field check">
          <input type="checkbox" checked={t.incomplete} onChange={(e) => setT({ incomplete: e.target.checked })} data-testid="tf-incomplete" />
          <Label text="учитывать неполные данные стакана" help="tradfi_incomplete" />
        </label>
        {instrument && (
          <div className="src-info" data-testid="tf-data-info">
            свечи {dt(status?.candles_until ?? instrument.last_ts)}{bookUntil ? ` · стакан до ${dt(bookUntil)}` : ''}
            {res ? ` · снимков стакана в периоде ${res.book.in_range.toLocaleString('ru-RU')}` : ''}
          </div>
        )}
      </Section>

      {instrument && (
        <Section title="Наборы tradfi_smart" help="tradfi_library">
          <TradfiPresets instrument={instrument} p={p} onApply={onApplyPreset} onWatch={(text) => onWatchPreset(text, instrument.symbol)} signals={signals} />
        </Section>
      )}

      <Section title="Режим" help="tradfi_mode">
        {modeSelect}
        <label className="field check">
          <input type="checkbox" checked={p.weekend_no_entry} onChange={(e) => setWeekend({ weekend_no_entry: e.target.checked })} data-testid="weekend-no-entry" />
          <Label text="не открывать позиции в выходные" help="tradfi_weekend_no_entry" />
        </label>
        <label className="field check">
          <input type="checkbox" checked={p.weekend_close} onChange={(e) => setWeekend({ weekend_close: e.target.checked })} data-testid="weekend-close" />
          <Label text="закрывать позиции перед выходными" help="tradfi_weekend_close" />
        </label>
      </Section>

      <Section title="Сигналы (стрелки)" help="tradfi_signals">
        <SignalsEditor t={t} setT={setT} depths={depths} result={result} />
        {res && (
          <div className="src-info" data-testid="tf-arrows">
            стрелок ▲ {res.arrows.up} (входов {res.arrows.entries.up}, отсечено трендом {res.arrows.blocked.up}) · ▼ {res.arrows.down} (входов {res.arrows.entries.down}, отсечено {res.arrows.blocked.down})
            {res.arrows.unknown ? ` · без решения из-за неполных данных: ${res.arrows.unknown}` : ''}
          </div>
        )}
      </Section>

      <Section title="Вход: отчёты подряд и лимиты" help="tradfi_streak_up">
        <Txt label="Отчётов подряд: лонг" help="tradfi_streak_up" value={t.streakUp} onChange={(v) => setT({ streakUp: v })} placeholder="1" testId="tf-streak-up" invalid={!(Number.isInteger(parseTf(t.streakUp)) && (parseTf(t.streakUp) as number) >= 1)} />
        <Txt label="Отчётов подряд: шорт" help="tradfi_streak_down" value={t.streakDown} onChange={(v) => setT({ streakDown: v })} placeholder="1" testId="tf-streak-down" invalid={!(Number.isInteger(parseTf(t.streakDown)) && (parseTf(t.streakDown) as number) >= 1)} />
        <label className="field">
          <Label text="Вход" help="tradfi_streak_mode" />
          <select value={t.streakMode} onChange={(e) => setT({ streakMode: e.target.value as 'each' | 'once' })} data-testid="tf-streak-mode">
            <option value="each">на каждом</option>
            <option value="once">один раз</option>
          </select>
        </label>
        <Txt label="Лимит позиций: лонг" help="tradfi_max_long" value={t.maxLong} onChange={(v) => setT({ maxLong: v })} placeholder="без лимита" testId="tf-max-long" />
        <Txt label="Лимит позиций: шорт" help="tradfi_max_short" value={t.maxShort} onChange={(v) => setT({ maxShort: v })} placeholder="без лимита" testId="tf-max-short" />
        <label className="field check">
          <input type="checkbox" checked={t.reverse} onChange={(e) => setT({ reverse: e.target.checked })} data-testid="tf-reverse" />
          <Label text="закрывать по обратному сигналу" help="tradfi_reverse" />
        </label>
        {res && <div className="src-info">нужно подряд: ▲ {res.required.up ?? '—'}, ▼ {res.required.down ?? '—'}{res.once ? ' (один раз на серию)' : ''}</div>}
      </Section>

      <Section title="Вход: рынок или лимитка" help="tradfi_limit">
        <Txt label="Лимитка: на сколько % от цены сигнала" help="tradfi_limit_pct" value={t.limitPct} onChange={(v) => setT({ limitPct: v })} suffix="%" placeholder="0 — по рынку" testId="tf-limit-pct"
          invalid={!!limitProblem(t) && limitProblem(t).includes('движение')} />
        <label className="field">
          <Label text="Куда ставить" help="tradfi_limit_dir" />
          <select value={t.limitDir} onChange={(e) => setT({ limitDir: e.target.value as 'pullback' | 'breakout' })} disabled={!limitOn} data-testid="tf-limit-dir">
            <option value="pullback">на откат (лонг ниже, шорт выше)</option>
            <option value="breakout">по ходу цены (лонг выше, шорт ниже)</option>
          </select>
        </label>
        <Txt label="Срок ордера" help="tradfi_limit_ttl" value={t.limitTtl} onChange={(v) => setT({ limitTtl: v })} suffix="ч" placeholder="4" testId="tf-limit-ttl" invalid={!!limitProblem(t) && limitProblem(t).includes('срок')} />
        {limitProblem(t) && <div className="src-info bad" data-testid="tf-limit-problem">{limitProblem(t)}</div>}
        {!limitOn && <div className="src-info">Вход по рынку: на закрытии минуты сигнала (как в tradfi_smart). Допустимо до {LIMIT_MAX_PCT} % и до {LIMIT_MAX_TTL_H} ч.</div>}
        {res?.limit && (
          <div className="src-info" data-testid="tf-limit-info">
            лимиткой открыто {res.limit.filled}, не исполнено за срок {res.limit.unfilled}, снято обратным сигналом {res.limit.cancelled}{res.limit.pending ? `, ещё ждут ${res.limit.pending}` : ''}
          </div>
        )}
      </Section>

      <Section title="Лонг: выход" help="tradfi_exit_long">
        <ExitEditor e={t.exits.long} onChange={(e) => setExit('long', e)} side="long" liq={liqL} />
      </Section>
      <Section title="Шорт: выход" help="tradfi_exit_short">
        <ExitEditor e={t.exits.short} onChange={(e) => setExit('short', e)} side="short" liq={liqS} />
      </Section>

      <Section title="Фильтр тренда: лонг" help="tradfi_trend" open={t.trend.long.periods.length > 0 && t.trend.long.frames.length > 0}>
        <TrendEditor side="long" tr={t.trend.long} onChange={(tr) => setTrend('long', tr)} />
      </Section>
      <Section title="Фильтр тренда: шорт" help="tradfi_trend" open={t.trend.short.periods.length > 0 && t.trend.short.frames.length > 0}>
        <TrendEditor side="short" tr={t.trend.short} onChange={(tr) => setTrend('short', tr)} />
      </Section>

      <Section title="Размер и издержки" help="tradfi_sizing">
        <Num label="Депозит" help="deposit" value={p.deposit} step={1000} suffix="$" onChange={(v) => onChange({ ...p, deposit: v as number })} />
        <Num label="Доля депозита на сделку" help="trade_pct" value={p.trade_pct} step={1} suffix="%" onChange={(v) => onChange({ ...p, trade_pct: v as number })} />
        <Num label={`Плечо (до ${maxLev}×)`} help="tradfi_leverage" value={p.leverage} step={1} suffix="×" onChange={(v) => onChange({ ...p, leverage: v as number })} />
        <label className="field check">
          <input type="checkbox" checked={p.compound} onChange={(e) => onChange({ ...p, compound: e.target.checked })} />
          <Label text="сложный процент (от текущего баланса)" help="compound" />
        </label>
        <Num label="Комиссия за сторону" help="tradfi_fee" value={+(p.fee * 100).toFixed(4)} step={0.005} suffix="%" onChange={(v) => onChange({ ...p, fee: (v ?? 0) / 100 })} />
        <div className="src-info" data-testid="tf-liq">ликвидация при ходе против позиции: лонг {liqL.toFixed(2)} %, шорт {liqS.toFixed(2)} %</div>
      </Section>

      {instrument && (
        <Section title="Сигналы в Telegram" help="tradfi_signals_tg" open={false}>
          <TradfiSignalsSection p={p} instrument={instrument} api={signals} onApply={onApplyPreset} />
        </Section>
      )}
    </>
  );
}
