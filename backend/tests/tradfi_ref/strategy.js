// Правила стратегии, общие для страницы и сигналов в Telegram (dashboard/evaluate.mjs): настройки, стрелки,
// фильтр тренда, серии, входы и параметры сделки. Обращений к странице здесь нет.

export const BOOK_STEP = 1800; // сек между соседними снимками стакана
export const MAX_ENTRY_LAG = 300; // сек: на столько минутная свеча входа может отстоять от момента сигнала
export const SIDE_SIGN = { long: 1, short: -1 };
export const COLOR_SIDE = { up: "long", down: "short" };
export const DEFAULT_EXIT = {
  takeCount: "1", take: "1", take2: "2", take3: "3", stop: "1", breakeven: false,
  shares: { 1: ["100"], 2: ["50", "50"], 3: ["40", "30", "30"] }, // доли позиции для каждого числа тейков
};
export const DEFAULT_TRADE = {
  fee: "0", maxLong: "1", maxShort: "1", reverse: false, weekendNoEntry: false, weekendClose: false,
  deposit: "10000", share: "10", leverage: "1", compound: false,
  streakUp: "1", streakDown: "1", streakMode: "each",
};
export const TAKE_FIELDS = ["take", "take2", "take3"];
// фильтр тренда: пока не отмечены и период, и таймфрейм, он не действует
export const DEFAULT_TREND = {
  long: { direction: "above", periods: [], frames: [] },
  short: { direction: "below", periods: [], frames: [] },
};
export const FRAME_NAMES = { "1h": "1h", "4h": "4h", "1d": "1d", "1w": "1w", "1M": "1 мес" };
export const DEFAULT_SIGNALS = [
  { color: "up", on: true, conditions: [{ depth: "3", op: ">", value: "2" }, { depth: "5", op: ">", value: "1.8" }] },
  { color: "down", on: true, conditions: [{ depth: "5", op: "<=", value: "0.9" }] },
];
export const OPERATORS = {
  ">": { text: ">", test: (v, t) => v > t },
  ">=": { text: "≥", test: (v, t) => v >= t },
  "<": { text: "<", test: (v, t) => v < t },
  "<=": { text: "≤", test: (v, t) => v <= t },
};
const EMPTY_TRADE = { fee: 0, maxLong: Infinity, maxShort: Infinity }; // что значит пустое поле

/** Допустимые значения полей сделки; пустая комиссия означает 0. */
export const tradeRules = (maxLeverage) => ({
  fee: (v) => v >= 0,
  deposit: (v) => v > 0,
  share: (v) => v > 0 && v <= 100,
  leverage: (v) => v >= 1 && v <= maxLeverage,
  streakUp: (v) => Number.isInteger(v) && v >= 1,
  streakDown: (v) => Number.isInteger(v) && v >= 1,
  maxLong: (v) => v === Infinity || (Number.isInteger(v) && v >= 1),
  maxShort: (v) => v === Infinity || (Number.isInteger(v) && v >= 1),
});
/** Поддерживающая маржа: половина начальной при максимальном плече инструмента. */
export const maintenanceFor = (maxLeverage) => 1 / (2 * maxLeverage);

// ---------- настройки ----------
/** Пороги прежней версии панели (по два поля на глубину) превращаются в сигналы. */
function fromThresholds({ thresholds, mode }) {
  const signals = [];
  for (const [color, key, op] of [["up", "hi", ">="], ["down", "lo", "<="]]) {
    const conditions = Object.entries(thresholds)
      .filter(([, t]) => t?.[key]?.trim())
      .sort(([a], [b]) => a - b)
      .map(([depth, t]) => ({ depth, op, value: t[key] }));
    const groups = mode === "all" ? [conditions] : conditions.map((condition) => [condition]);
    signals.push(...groups.filter((group) => group.length).map((group) => ({ color, on: true, conditions: group })));
  }
  return signals;
}

/**
 * Настройки расчёта (из браузера или из сохранённого набора, в том числе старого вида) в нынешнем виде.
 * defaultSource — стакан для настроек, сохранённых до появления выбора.
 */
export function normalizeStrategy(saved, defaultSource) {
  const signals = Array.isArray(saved.signals) ? saved.signals
    : saved.thresholds ? fromThresholds(saved)
    : structuredClone(DEFAULT_SIGNALS);
  const trade = { ...DEFAULT_TRADE, ...saved.trade };
  // прежняя галочка «одна позиция в сторону» стала лимитом: стояла — 1, снята — без ограничения
  if (saved.trade && "single" in saved.trade && !("maxLong" in saved.trade)) {
    trade.maxLong = trade.maxShort = saved.trade.single ? "1" : "";
  }
  delete trade.single;
  // у каждой стороны свой выход; общие настройки прежней версии достаются обеим
  trade.exits = Object.fromEntries(Object.keys(SIDE_SIGN).map((side) => {
    const stored = saved.trade?.exits?.[side] ?? saved.trade ?? {};
    const own = Object.keys(DEFAULT_EXIT).filter((key) => key in stored).map((key) => [key, stored[key]]);
    return [side, structuredClone({ ...DEFAULT_EXIT, ...Object.fromEntries(own) })];
  }));
  const trend = Object.fromEntries(Object.entries(DEFAULT_TREND).map(([side, value]) =>
    [side, structuredClone({ ...value, ...saved.trend?.[side] })]));
  return {
    signals,
    trade,
    trend,
    incomplete: Boolean(saved.incomplete),
    source: ["snapshot", "average", "l4"].includes(saved.source) ? saved.source : defaultSource,
  };
}

// ---------- стрелки ----------
/** null — поле пустое, NaN — в нём не число. */
export const parseValue = (text) => {
  const clean = (text ?? "").replace(/\s/g, "").replace(",", ".");
  if (!clean) return null;
  const value = Number(clean);
  return Number.isFinite(value) && value >= 0 ? value : NaN;
};

function compile(signal, number, depths) {
  const conditions = signal.conditions
    .map((c) => ({ ...c, index: depths.indexOf(c.depth), target: parseValue(c.value) }))
    .filter((c) => c.target !== null && c.index >= 0 && OPERATORS[c.op]);
  // с ошибкой в одном из условий сигнал не работает: без этого условия он стал бы шире задуманного
  const state = !signal.on ? "выключен"
    : conditions.some((c) => Number.isNaN(c.target)) ? "ошибка в значении"
    : !conditions.length ? "нет значений"
    : null;
  return { number, color: signal.color, conditions, state, matches: 0 };
}

/** true / false; null — решить нельзя, нужные данные стакана неполные. */
function check(rule, snapshot, incomplete) {
  let unknown = false;
  for (const { index, op, target } of rule.conditions) {
    const value = snapshot.ratios[index];
    if (value === null || (!snapshot.ok[index] && !incomplete)) unknown = true;
    else if (!OPERATORS[op].test(value, target)) return false;
  }
  return unknown ? null : true;
}

export const describeRule = (rule) => rule.conditions
  .map((c) => `${c.depth} % ${OPERATORS[c.op].text} ${c.target}`).join(" и ");

/** Отмеченные сочетания «таймфрейм × период» стороны: номер отметки в снимке и название. */
function trendCombos(own, { frames, periods }) {
  return frames.flatMap((frame, f) => periods.map((period, p) => ({ frame, period, index: f * periods.length + p })))
    .filter((c) => own.frames.includes(c.frame) && own.periods.includes(c.period));
}

/** null — снимок прошёл фильтр; иначе сочетания, где цена по другую сторону EMA или EMA ещё нет. */
function trendBlock(snapshot, direction, combos) {
  const wanted = direction === "above" ? 1 : -1;
  const failed = combos.filter((c) => snapshot.trend[c.index] !== wanted);
  if (!failed.length) return null;
  const name = (c) => `EMA ${c.period} (${FRAME_NAMES[c.frame]})`;
  return {
    against: failed.filter((c) => snapshot.trend[c.index] !== 0).map(name),
    unknown: failed.filter((c) => snapshot.trend[c.index] === 0).map(name),
  };
}

/**
 * Идёт по снимкам стакана по порядку и решает, какие на них стрелки и дают ли они вход.
 * settings — после normalizeStrategy, depths и trend — из данных сервера, rules — tradeRules.
 */
export function createScanner(settings, depths, trend, rules) {
  const signals = settings.signals.map((signal, i) => compile(signal, i + 1, depths));
  const active = signals.filter((rule) => !rule.state);
  const once = settings.trade.streakMode === "once";
  const required = {}; // сколько стрелок подряд нужно для входа; null — поле заполнено неверно
  for (const [color, name] of [["up", "streakUp"], ["down", "streakDown"]]) {
    const value = parseValue(settings.trade[name]);
    required[color] = rules[name](value) ? value : null;
  }
  const combos = { up: trendCombos(settings.trend.long, trend), down: trendCombos(settings.trend.short, trend) };
  const run = { up: 0, down: 0 }; // стрелок подряд к текущему снимку
  let previousTime = null;
  /** Стрелка цвета color на снимке, до которого подряд было before таких же. */
  const arrow = (snapshot, color, before) => {
    const blocked = combos[color].length
      ? trendBlock(snapshot, settings.trend[COLOR_SIDE[color]].direction, combos[color]) : null;
    const length = blocked ? 0 : before + 1; // отфильтрованная стрелка не сигнал: серию она прерывает
    const need = required[color];
    const entry = !blocked && need !== null && (once ? length === need : length >= need);
    return { trend: blocked, length, need, entry };
  };
  return {
    signals, active, required, combos,
    /** Следующий снимок: { hits, unknown, arrows: { up?, down?: { trend, length, need, entry } } }. */
    next(snapshot) {
      const hits = [];
      let unknown = false;
      for (const rule of active) {
        const result = check(rule, snapshot, settings.incomplete);
        if (result) {
          hits.push(rule);
          rule.matches++;
        } else if (result === null) unknown = true;
      }
      // пропущенный снимок прерывает серию так же, как снимок без стрелки
      if (snapshot.time - previousTime > BOOK_STEP) run.up = run.down = 0;
      previousTime = snapshot.time;
      const arrows = {};
      for (const color of ["up", "down"]) {
        if (!hits.some((rule) => rule.color === color)) {
          run[color] = 0;
          continue;
        }
        arrows[color] = arrow(snapshot, color, run[color]);
        run[color] = arrows[color].length;
      }
      return { hits, unknown, arrows };
    },
    /** Чем стали бы стрелки незаконченной получасовки: [{ color, rules, trend, length, need, entry }]; серию не двигает. */
    peek(snapshot) {
      return ["up", "down"].flatMap((color) => {
        const hits = active.filter((rule) => rule.color === color && check(rule, snapshot, settings.incomplete));
        if (!hits.length) return [];
        const before = snapshot.time - previousTime <= BOOK_STEP ? run[color] : 0;
        return [{ color, rules: hits, ...arrow(snapshot, color, before) }];
      });
    },
  };
}

// ---------- входы ----------
/** Номер первой свечи, закрывшейся не раньше time. */
export function firstEndingAt(candles, time) {
  let low = 0;
  let high = candles.length;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (candles[middle].end < time) low = middle + 1;
    else high = middle;
  }
  return low;
}

/** Номер минутной свечи входа: закрывшейся в момент time или чуть раньше; -1, если такой нет. */
export function entryMinute(minutes, time) {
  let i = firstEndingAt(minutes, time);
  if (minutes[i]?.end !== time) i--;
  return i >= 0 && time - minutes[i].end <= MAX_ENTRY_LAG ? i : -1;
}

/**
 * Входы по минутным свечам из стрелок, дающих вход. arrowsAt(снимок) — arrows этого снимка.
 * entries [{ index, side }] по возрастанию, timeOf: "номер свечи:сторона" -> время снимка,
 * missing — сколько входов осталось без минутной свечи.
 */
export function minuteEntries(book, arrowsAt, minutes) {
  const entries = [];
  const timeOf = new Map();
  let missing = 0;
  for (const snapshot of book) {
    for (const color of ["up", "down"]) {
      if (!arrowsAt(snapshot)[color]?.entry) continue;
      const side = SIDE_SIGN[COLOR_SIDE[color]];
      const index = entryMinute(minutes, snapshot.time);
      if (index < 0) missing++;
      else {
        entries.push({ index, side });
        timeOf.set(`${index}:${side}`, snapshot.time);
      }
    }
  }
  return { entries, timeOf, missing };
}

// ---------- параметры сделки ----------
/** Выход одной стороны из полей: разобранные числа, что в них не так и value { takes, stop, breakeven } или null. */
export function parseExit(exit) {
  const n = Number(exit.takeCount);
  const levels = TAKE_FIELDS.slice(0, n).map((name) => parseValue(exit[name]));
  const shares = exit.shares[n].map(parseValue);
  const stop = parseValue(exit.stop);
  const sum = shares.reduce((total, share) => total + share, 0);
  const problem = [...levels, ...shares].some((value) => !(value > 0)) ? "Уровень и доля каждого тейка должны быть числами больше нуля."
    : levels.some((level, i) => i > 0 && level <= levels[i - 1]) ? "Каждый следующий тейк должен быть дальше предыдущего."
    : Math.abs(sum - 100) > 0.01 ? `Доли тейков в сумме ${sum.toLocaleString("ru-RU")} %, нужно 100 %.`
    : !(stop > 0) ? "Стоп-лосс должен быть больше нуля."
    : "";
  const value = problem ? null
    : { takes: levels.map((pct, i) => ({ pct, share: shares[i] / 100 })), stop, breakeven: exit.breakeven && n > 1 };
  return { levels, shares, stop, problem, value };
}

/** Числовые поля сделки; null там, где поле не заполнено или заполнено неверно. */
export function parseTrade(trade, rules) {
  return Object.fromEntries(Object.entries(rules).map(([name, valid]) => {
    const value = parseValue(trade[name]) ?? EMPTY_TRADE[name] ?? null;
    return [name, value !== null && valid(value) ? value : null];
  }));
}

/**
 * Параметры для simulate из полей сделки: values — parseTrade, exits { long, short } — value из parseExit.
 * null, если что-то заполнено неверно.
 */
export function simulationParams(trade, values, exits, maxLeverage) {
  if (Object.values(exits).includes(null) || Object.values(values).includes(null)) return null;
  return {
    ...values,
    exits: Object.fromEntries(Object.entries(exits).map(([side, exit]) => [SIDE_SIGN[side], exit])),
    limits: { 1: values.maxLong, [-1]: values.maxShort },
    reverse: trade.reverse, compound: trade.compound, maintenance: maintenanceFor(maxLeverage),
    weekend: { noEntry: Boolean(trade.weekendNoEntry), close: Boolean(trade.weekendClose) },
  };
}
