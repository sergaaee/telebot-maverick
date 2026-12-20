import { ATR_MAX_PERIOD, ATR_TFS } from './tps';
import type { Params, TradfiBookSource, TradfiCondition, TradfiExit, TradfiInstrument, TradfiParams, TradfiSignal, TradfiTrendSide } from './types';

/** Режим «TradFi»: умолчания, разбор наборов tradfi_smart (presets/*.json) и обратно. Ключи настроек те же, что в наборах, чтобы они загружались 1:1. */
export const TRADFI_PREFIX = 'tradfi:';
export const isTradfiSymbol = (s: string | undefined | null): boolean => !!s && s.startsWith(TRADFI_PREFIX);
export const TRADFI_PERIODS = [10, 20, 50, 100, 200];
export const TRADFI_FRAMES = ['1h', '4h', '1d', '1w', '1M'];
export const FRAME_NAMES: Record<string, string> = { '1h': '1h', '4h': '4h', '1d': '1d', '1w': '1w', '1M': '1 мес' };
export const BOOK_SOURCE_NAMES: Record<TradfiBookSource, string> = {
  snapshot: 'снимок раз в 30 минут',
  average: 'среднее за 30 минут',
  l4: 'L4, среднее за 30 минут',
};
export const OPS: { value: '>' | '>=' | '<' | '<='; text: string }[] = [
  { value: '>', text: '>' },
  { value: '>=', text: '≥' },
  { value: '<', text: '<' },
  { value: '<=', text: '≤' },
];

export const defaultExit = (): TradfiExit => ({
  takeCount: '1', take: '1', take2: '2', take3: '3', stop: '1', breakeven: false, breakevenMove: '',
  stopUnit: 'pct', takeUnit: 'pct', atrTf: '15m', atrPeriod: '14',
  shares: { 1: ['100'], 2: ['50', '50'], 3: ['40', '30', '30'] },
});

export const defaultSignals = (): TradfiSignal[] => [
  { color: 'up', on: true, conditions: [{ depth: '3', op: '>', value: '2' }, { depth: '5', op: '>', value: '1.8' }] },
  { color: 'down', on: true, conditions: [{ depth: '5', op: '<=', value: '0.9' }] },
];

export const defaultTrend = (): TradfiParams['trend'] => ({
  long: { direction: 'above', periods: [], frames: [] },
  short: { direction: 'below', periods: [], frames: [] },
});

export const defaultTradfi = (): TradfiParams => ({
  source: null, incomplete: false, signals: defaultSignals(), streakUp: '1', streakDown: '1', streakMode: 'each', maxLong: '1', maxShort: '1', reverse: false,
  limitPct: '0', limitDir: 'pullback', limitTtl: '4',
  exits: { long: defaultExit(), short: defaultExit() }, trend: defaultTrend(),
});

// ---------- разбор непроверенных данных (профиль с сервера, импортированный файл) ----------
type Obj = Record<string, unknown>;
const isObj = (v: unknown): v is Obj => !!v && typeof v === 'object' && !Array.isArray(v);
const str = (v: unknown, fallback: string): string => (typeof v === 'string' ? v : typeof v === 'number' && Number.isFinite(v) ? String(v) : fallback);
const bool = (v: unknown, fallback: boolean): boolean => (typeof v === 'boolean' ? v : fallback);

function normExit(raw: unknown, shared: Obj | null): TradfiExit {
  const d = defaultExit();
  const o: Obj = isObj(raw) ? raw : shared ?? {};      // наборы старого вида хранили один общий выход, он достаётся обеим сторонам
  const shares = isObj(o.shares) ? o.shares : {};
  const take = (k: '1' | '2' | '3', n: number): string[] => {
    const a = shares[k];
    return Array.isArray(a) && a.length === n ? a.map((x, i) => str(x, d.shares[k][i])) : d.shares[k];
  };
  return {
    takeCount: ['1', '2', '3'].includes(str(o.takeCount, '1')) ? str(o.takeCount, '1') : '1',
    take: str(o.take, d.take), take2: str(o.take2, d.take2), take3: str(o.take3, d.take3), stop: str(o.stop, d.stop), breakeven: bool(o.breakeven, false), breakevenMove: str(o.breakevenMove, ''),
    stopUnit: o.stopUnit === 'atr' ? 'atr' : 'pct', takeUnit: o.takeUnit === 'atr' ? 'atr' : 'pct',      // старые наборы без этих полей — в %
    atrTf: ATR_TFS.includes(str(o.atrTf, '')) ? str(o.atrTf, d.atrTf) : d.atrTf, atrPeriod: str(o.atrPeriod, d.atrPeriod),
    shares: { 1: take('1', 1), 2: take('2', 2), 3: take('3', 3) },
  };
}

function normTrend(raw: unknown, side: 'long' | 'short'): TradfiTrendSide {
  const d = defaultTrend()[side];
  const o = isObj(raw) ? raw : {};
  return {
    direction: o.direction === 'above' || o.direction === 'below' ? o.direction : d.direction,
    periods: Array.isArray(o.periods) ? o.periods.filter((x): x is number => TRADFI_PERIODS.includes(x as number)) : [],
    frames: Array.isArray(o.frames) ? o.frames.filter((x): x is string => TRADFI_FRAMES.includes(x as string)) : [],
  };
}

function normSignals(raw: unknown): TradfiSignal[] {
  if (!Array.isArray(raw)) return defaultSignals();
  return raw.filter(isObj).slice(0, 20).map((s) => ({
    color: s.color === 'down' ? 'down' : 'up',
    on: bool(s.on, true),
    conditions: (Array.isArray(s.conditions) ? s.conditions : []).filter(isObj).slice(0, 12).map((c) => ({
      depth: str(c.depth, '3'),
      op: (['>', '>=', '<', '<='] as const).find((x) => x === c.op) ?? '>',
      value: str(c.value, ''),
      ...(c.cross === 'up' || c.cross === 'down' ? { cross: c.cross } : {}),
    })),
  }));
}

/** Условие с пересечением «входит в зону порога» (значение стало «>» порога — вверх, «<» порога — вниз) или «выходит из неё»; null — условие по уровню. */
const crossKind = (c: TradfiCondition): 'enter' | 'leave' | null => (c.cross ? ((c.cross === 'up') === (c.op === '>' || c.op === '>=') ? 'enter' : 'leave') : null);

/** В одном правиле условия с пересечением должны быть одного вида (все входят в зону порога или все выходят из неё), иначе правило не работает. */
export function ruleCrossProblem(s: TradfiSignal): string | null {
  const kinds = new Set(s.conditions.map(crossKind).filter(Boolean));
  return kinds.size > 1 ? 'условия с пересечением в одном правиле должны быть одного вида: либо все входят в зону порога, либо все выходят из неё' : null;
}

/** Приводит настройки TradFi из любого источника к полному виду: недостающее — умолчания, лишнее отбрасывается. */
export function normalizeTradfi(raw: unknown): TradfiParams {
  const o = isObj(raw) ? raw : {};
  const d = defaultTradfi();
  const exits = isObj(o.exits) ? o.exits : {};
  return {
    source: o.source === 'snapshot' || o.source === 'average' || o.source === 'l4' ? o.source : null,
    incomplete: bool(o.incomplete, false),
    signals: normSignals(o.signals),
    streakUp: str(o.streakUp, d.streakUp), streakDown: str(o.streakDown, d.streakDown),
    streakMode: o.streakMode === 'once' ? 'once' : 'each',
    maxLong: str(o.maxLong, d.maxLong), maxShort: str(o.maxShort, d.maxShort),
    reverse: bool(o.reverse, false),
    limitPct: str(o.limitPct, d.limitPct), limitDir: o.limitDir === 'breakout' ? 'breakout' : 'pullback', limitTtl: str(o.limitTtl, d.limitTtl),
    exits: { long: normExit(exits.long, null), short: normExit(exits.short, null) },
    trend: { long: normTrend(isObj(o.trend) ? o.trend.long : null, 'long'), short: normTrend(isObj(o.trend) ? o.trend.short : null, 'short') },
  };
}

// ---------- наборы tradfi_smart ----------
/** Файл набора tradfi_smart: {name, settings: {signals, trade, trend, incomplete, source}, ...}. */
export function isTradfiPreset(obj: unknown): obj is Obj & { settings: Obj } {
  return isObj(obj) && isObj(obj.settings) && (isObj(obj.settings.trade) || Array.isArray(obj.settings.signals)) && obj.format === undefined && obj.params === undefined;
}

const num = (v: unknown): number | null => {
  const n = typeof v === 'number' ? v : typeof v === 'string' && v.trim() !== '' ? Number(v.replace(',', '.')) : NaN;
  return Number.isFinite(n) ? n : null;
};

/**
 * Набор tradfi_smart -> параметры Maverick. Общие для всех режимов поля (депозит, доля, плечо, сложный процент, выходные, комиссия за сторону) идут в обычные
 * параметры, остальное — в params.tradfi. Комиссия в наборе — % от объёма за вход и выход вместе, в Maverick — доля за сторону: fee = % / 200.
 * Возвращает параметры без symbol (инструмент в файле набора не указан — его выбирает страница), имя набора и замечания.
 */
export function presetToParams(preset: Obj & { settings: Obj }, base: Params): { params: Params; name: string | null; notes: string[] } {
  const notes: string[] = [];
  const s = preset.settings;
  const trade = isObj(s.trade) ? s.trade : {};
  if (!Array.isArray(s.signals)) notes.push('в наборе нет правил сигналов — использованы умолчания');
  const tradfi = normalizeTradfi({
    source: s.source, incomplete: s.incomplete, signals: s.signals, trend: s.trend,
    streakUp: trade.streakUp, streakDown: trade.streakDown, streakMode: trade.streakMode, maxLong: trade.maxLong, maxShort: trade.maxShort, reverse: trade.reverse,
    limitPct: trade.limitPct, limitDir: trade.limitDir, limitTtl: trade.limitTtl,
    exits: isObj(trade.exits) ? trade.exits : { long: trade, short: trade },
  });
  const params: Params = { ...base, entry_mode: 'tradfi', tradfi };
  const set = <K extends 'deposit' | 'trade_pct' | 'leverage'>(k: K, v: unknown) => {
    const n = num(v);
    if (n != null && n > 0) params[k] = n as Params[K];
    else if (v !== undefined && v !== '') notes.push(`поле «${k}» набора не разобрано — оставлено ${String(params[k])}`);
  };
  set('deposit', trade.deposit);
  set('trade_pct', trade.share);
  set('leverage', trade.leverage);
  if (typeof trade.compound === 'boolean') params.compound = trade.compound;
  const fee = num(trade.fee ?? 0);
  if (fee != null && fee >= 0) params.fee = fee / 200;
  const no = !!trade.weekendNoEntry;
  const close = !!trade.weekendClose;
  params.weekend_no_entry = no;
  params.weekend_close = close;
  params.weekdays_only = no && close;
  return { params, name: typeof preset.name === 'string' ? preset.name : null, notes };
}

/** Параметры текущего режима TradFi -> набор tradfi_smart (чтобы его можно было открыть в самом дашборде tradfi_smart). */
export function paramsToPreset(p: Params, name: string): Obj {
  const t = p.tradfi ?? defaultTradfi();
  const roundTrip = Number((p.fee * 200).toPrecision(10));        // % от объёма за вход и выход вместе
  return {
    name,
    savedAt: new Date().toISOString(),
    settings: {
      signals: t.signals,
      trade: {
        fee: String(roundTrip), maxLong: t.maxLong, maxShort: t.maxShort, reverse: t.reverse, limitPct: t.limitPct, limitDir: t.limitDir, limitTtl: t.limitTtl, weekendNoEntry: p.weekend_no_entry, weekendClose: p.weekend_close,
        deposit: String(p.deposit), share: String(p.trade_pct), leverage: String(p.leverage), compound: p.compound,
        streakUp: t.streakUp, streakDown: t.streakDown, streakMode: t.streakMode, exits: t.exits,
      },
      trend: t.trend,
      incomplete: t.incomplete,
      source: t.source ?? 'average',
    },
  };
}

export function presetFileName(p: Params): string {
  return `tradfi_${p.symbol.slice(TRADFI_PREFIX.length)}_${new Date().toISOString().slice(0, 10)}.json`;
}

// ---------- проверка полей на странице (окончательно проверяет бэкенд) ----------
const parse = (v: string): number | null => {
  const clean = v.replace(/\s/g, '').replace(',', '.');
  if (!clean) return null;
  const n = Number(clean);
  return Number.isFinite(n) && n >= 0 && !/_/.test(clean) ? n : NaN;
};
export const parseTf = parse;
export const LIMIT_MAX_PCT = 20;
export const LIMIT_MAX_TTL_H = 168;

/** Задан ли стоп или хотя бы тейки в ATR (тогда нужны таймфрейм и период ATR). */
export const usesAtr = (e: Pick<TradfiExit, 'stopUnit' | 'takeUnit'>): boolean => e.stopUnit === 'atr' || e.takeUnit === 'atr';

/** Что не так с выходом стороны (или пустая строка). Те же правила, что в tradfi_smart. */
export function exitProblem(e: TradfiExit): string {
  const n = Number(e.takeCount);
  const levels = [e.take, e.take2, e.take3].slice(0, n).map(parse);
  const shares = (e.shares[String(n) as '1' | '2' | '3'] ?? []).map(parse);
  if ([...levels, ...shares].some((v) => v == null || !(v > 0))) return 'Уровень и доля каждого тейка — числа больше нуля.';
  if (levels.some((l, i) => i > 0 && (l as number) <= (levels[i - 1] as number))) return 'Каждый следующий тейк должен быть дальше предыдущего.';
  const sum = (shares as number[]).reduce((a, b) => a + b, 0);
  if (Math.abs(sum - 100) > 0.01) return `Доли тейков в сумме ${sum.toLocaleString('ru-RU')} %, нужно 100 %.`;
  const stop = parse(e.stop);
  if (stop == null || !(stop > 0)) return 'Стоп-лосс должен быть больше нуля.';
  const move = parse(e.breakevenMove ?? '');
  if (move != null && Number.isNaN(move)) return '«В безубыток после движения» — число больше нуля или пусто.';
  if (usesAtr(e)) {
    if (!ATR_TFS.includes(e.atrTf)) return `ATR: таймфрейм — один из ${ATR_TFS.join(', ')}.`;
    const period = parse(e.atrPeriod ?? '');
    if (period == null || !Number.isInteger(period) || period < 1 || period > ATR_MAX_PERIOD) return `ATR: период — целое число от 1 до ${ATR_MAX_PERIOD}.`;
  }
  return '';
}

/** Что не так с входом лимиткой (или пустая строка). Те же границы, что у бэкенда. */
export function limitProblem(t: Pick<TradfiParams, 'limitPct' | 'limitTtl'>): string {
  const pct = parse(t.limitPct);
  if (pct == null || pct === 0) return '';                       // 0 или пусто — вход по рынку, остальные поля не важны
  if (Number.isNaN(pct) || !(pct > 0 && pct <= LIMIT_MAX_PCT)) return `Вход лимиткой: движение цены от 0 до ${LIMIT_MAX_PCT} %.`;
  const ttl = parse(t.limitTtl);
  if (ttl != null && (Number.isNaN(ttl) || !(ttl > 0 && ttl <= LIMIT_MAX_TTL_H))) return `Вход лимиткой: срок ордера — от 0 до ${LIMIT_MAX_TTL_H} часов.`;
  return '';
}

/** Что мешает запуску в режиме TradFi (пустая строка — можно считать). */
export function tradfiProblem(p: Params, instrument: TradfiInstrument | undefined): string {
  const t = p.tradfi;
  if (!t) return 'Нет настроек TradFi';
  if (!instrument) return 'Выберите инструмент';
  if (!t.signals.some((s) => s.on && s.conditions.some((c) => parse(c.value) != null))) return 'Включите хотя бы один сигнал и заполните его условия';
  const side = (name: string, e: TradfiExit) => {
    const m = exitProblem(e);
    return m ? `${name}: ${m}` : '';
  };
  const bad = side('Лонг', t.exits.long) || side('Шорт', t.exits.short);
  if (bad) return bad;
  const lim = limitProblem(t);
  if (lim) return lim;
  if (!(p.deposit > 0)) return 'Депозит должен быть больше нуля';
  if (!(p.trade_pct > 0 && p.trade_pct <= 100)) return 'Доля депозита на сделку — от 0 до 100 %';
  if (!(p.leverage >= 1)) return 'Плечо не меньше 1×';
  if (p.leverage > instrument.max_leverage) return `Плечо не больше ${instrument.max_leverage}× (максимум инструмента)`;
  return '';
}

/** Ликвидация изолированной маржи (Hyperliquid): на сколько % цена должна пойти против позиции. */
export function liquidationMove(side: 1 | -1, leverage: number, maxLeverage: number): number {
  const m = 1 / (2 * maxLeverage);
  return (100 * (1 / leverage - m)) / (1 - side * m);
}
