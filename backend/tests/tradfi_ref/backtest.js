// Сделки по сигналам на депозите (изолированная маржа) и их статистика.
import { firstEndingAt } from "./strategy.js";
import { isWeekend, nextWeekendStart } from "./weekend.js";

const DAY = 86400;
const YEAR_DAYS = 365; // контракт торгуется без выходных

/** price уже на уровне или за ним в сторону direction (+1 вверх, -1 вниз). */
const reached = (price, level, direction) => direction * (price - level) >= 0;

/**
 * На сколько процентов цена должна пойти против позиции side до ликвидации.
 * Формула Hyperliquid для изолированной маржи; maintenance — доля поддерживающей маржи.
 */
export function liquidationMove(side, leverage, maintenance) {
  return (100 * (1 / leverage - maintenance)) / (1 - side * maintenance);
}

/**
 * Разворотные сигналы из входов [{ index, side }]: для каждой стороны позиции минуты (по возрастанию),
 * на закрытии которых пришёл вход в обратную сторону. Минута, где входы есть сразу в обе стороны,
 * направления не задаёт и ничего не закрывает.
 */
export function reversalMinutes(entries) {
  const found = new Map(); // минута -> стороны входов в неё
  for (const { index, side } of entries) found.set(index, (found.get(index) ?? new Set()).add(side));
  const closes = { 1: [], [-1]: [] }; // сторона закрываемой позиции -> минуты
  for (const [index, sides] of [...found].sort(([a], [b]) => a - b)) {
    if (sides.size === 1) closes[sides.has(1) ? -1 : 1].push(index);
  }
  return closes;
}

/** Первое число отсортированного списка, большее value; Infinity, если такого нет. */
function firstAfter(sorted, value) {
  let low = 0;
  let high = sorted.length;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (sorted[middle] <= value) low = middle + 1;
    else high = middle;
  }
  return sorted[low] ?? Infinity;
}

/**
 * Результат исполнения fill сделки { side, entry, margin, size }, $: комиссия fee % берётся с объёма,
 * а потерять больше изолированной маржи нельзя — при ликвидации теряется вся.
 */
export function fillPnl({ side, entry, margin, size }, fill, fee) {
  const move = ((side * (fill.price - entry)) / entry) * 100 - fee; // % за вычетом комиссии
  const stake = margin * fill.share;
  return fill.reason === "liquidation" ? -stake : Math.max((size * fill.share * move) / 100, -stake);
}

/**
 * Свеча, на закрытии которой позиция, открытая на свече index, закрывается перед выходными: первая,
 * закрывшаяся не раньше их начала; candles.length, если данные до него ещё не дошли.
 */
export const weekendCloseIndex = (candles, index) => firstEndingAt(candles, nextWeekendStart(candles[index].end));

/**
 * Сделка side (+1 лонг, -1 шорт), открытая по закрытию свечи entryIndex.
 * targets — тейки по возрастанию [{ pct, share }]: на каком движении и какую часть позиции закрыть
 * (сумма share равна 1). breakeven: после первого тейка стоп переносится на цену входа.
 * closeAt: свеча разворотного сигнала — что не закрылось раньше и на ней, закрывается по её закрытию.
 * weekendAt: то же для закрытия перед выходными (из weekendCloseIndex).
 * fills — исполнения [{ index, price, share, reason: take|stop|breakeven|liquidation|reverse|weekend, take }].
 * Если порядок цен внутри свечи неизвестен, засчитывается неблагоприятный исход (ambiguous).
 */
export function runTrade(candles, entryIndex, side, targets, stopPct,
  { liquidationPct = Infinity, breakeven = false, closeAt = Infinity, weekendAt = Infinity } = {}) {
  const entry = candles[entryIndex].close;
  const level = (pct) => entry * (1 - (side * pct) / 100); // уровень на pct % против позиции
  const takes = targets.map(({ pct }) => level(-pct));
  const liquidation = Number.isFinite(liquidationPct) ? level(liquidationPct) : null;
  let protection = level(Math.min(stopPct, liquidationPct)); // действующий стоп (или ликвидация, если она ближе)
  let atBreakeven = false;
  let ambiguous = false;
  let remaining = 1;
  let next = 0; // номер следующего тейка
  const fills = [];
  const lastAt = Math.min(closeAt, weekendAt); // дольше этой свечи позиция не держится
  const takeProfit = (index, price) => {
    const share = next === targets.length - 1 ? remaining : targets[next].share;
    fills.push({ index, price, share, reason: "take", take: next + 1 });
    remaining -= share;
    next++;
    if (breakeven && next === 1) {
      protection = entry;
      atBreakeven = true;
    }
  };
  const closeRest = (index, price) => {
    const liquidated = liquidation !== null && reached(price, liquidation, -side);
    const reason = liquidated ? "liquidation" : atBreakeven ? "breakeven" : "stop";
    fills.push({ index, price, share: remaining, reason });
    remaining = 0;
  };
  for (let i = entryIndex + 1; i < candles.length && remaining > 0; i++) {
    const { open, high, low, close } = candles[i];
    const worst = side > 0 ? low : high;
    const best = side > 0 ? high : low;
    // разрыв: свеча открылась уже за уровнем, исполнение по цене открытия
    if (reached(open, protection, -side)) {
      closeRest(i, open);
      break;
    }
    while (next < targets.length && reached(open, takes[next], side)) takeProfit(i, open);
    if (remaining <= 0) break;
    if (reached(worst, protection, -side)) {
      if (reached(best, takes[next], side)) ambiguous = true;
      closeRest(i, protection);
      break;
    }
    const wasAtBreakeven = atBreakeven;
    while (next < targets.length && reached(best, takes[next], side)) takeProfit(i, takes[next]);
    // безубыток включился внутри этой свечи: не вернулась ли цена ко входу уже после тейка
    if (!wasAtBreakeven && atBreakeven && remaining > 0) {
      const closedBack = reached(close, entry, -side);
      // экстремум против позиции в самом открытии был раньше тейка
      if (closedBack || (worst !== open && reached(worst, entry, -side))) {
        if (!closedBack) ambiguous = true;
        closeRest(i, entry);
      }
    }
    // сигнал приходит на закрытии свечи: тейки и стоп внутри неё успевают сработать раньше
    if (i === lastAt && remaining > 0) {
      fills.push({ index: i, price: close, share: remaining, reason: i === weekendAt ? "weekend" : "reverse" });
      remaining = 0;
    }
  }
  const exitIndex = remaining > 0 ? Infinity : fills[fills.length - 1].index;
  return { side, entryIndex, entry, takes, stop: level(stopPct), liquidation, fills, exitIndex, ambiguous };
}

/**
 * entries — сигналы [{ index, side }] по возрастанию index: вход по закрытию свечи index.
 * Все сделки идут с одного депозита. Маржа сделки — share % от начального депозита
 * (compound: от текущего), объём — маржа * leverage. Комиссия fee % берётся с объёма.
 * Частичный выход освобождает такую же часть маржи и сразу добавляет свой результат к депозиту.
 * limits { 1: n, -1: n } — сколько позиций одной стороны может быть открыто сразу (Infinity — сколько
 * угодно): пока лимит занят, новые сигналы этой стороны пропускаются, частично закрытая позиция место
 * ещё занимает. single: true без limits — то же, что лимит 1 с обеих сторон.
 * Выход { takes, breakeven, stop } общий (прямо в params) или свой у каждой стороны: params.exits[side].
 * params.reversals (из reversalMinutes): позиция закрывается и на первом следующем обратном сигнале,
 * даже если сделка по нему в этом расчёте не открывается.
 * params.weekend { noEntry, close }: не открывать сделки по сигналам в выходные; закрывать позиции перед ними
 * (выходные — в weekend.js).
 */
export function simulate(candles, entries, params) {
  const { exits, fee, single, deposit, share, leverage, compound, maintenance } = params;
  const limits = params.limits ?? { 1: single ? 1 : Infinity, [-1]: single ? 1 : Infinity };
  const trades = [];
  const skipped = []; // { side, entryIndex, reason: "weekend" | "busy" (занят лимит позиций) | "funds" }
  let cash = deposit; // депозит с учётом закрытых сделок
  let open = [];
  for (const { index, side } of entries) {
    open = open.filter((trade) => {
      for (; trade.settled < trade.fills.length && trade.fills[trade.settled].index <= index; trade.settled++) {
        const fill = trade.fills[trade.settled];
        cash += fill.pnl;
        trade.locked -= trade.margin * fill.share;
      }
      return trade.exitIndex > index;
    });
    const locked = open.reduce((sum, trade) => sum + trade.locked, 0);
    // без сложного процента маржа от начального депозита, но не больше того, что на счёте осталось
    const margin = Math.min(((compound ? cash : deposit) * share) / 100, cash);
    const reason = params.weekend?.noEntry && isWeekend(candles[index].end) ? "weekend"
      : open.filter((trade) => trade.side === side).length >= limits[side] ? "busy"
      : !(margin >= 0.01) || margin > cash - locked + 1e-9 ? "funds"
      : null;
    if (reason) {
      skipped.push({ side, entryIndex: index, reason });
      continue;
    }
    const { takes, breakeven, stop } = exits ? exits[side] : params;
    const closeAt = params.reversals ? firstAfter(params.reversals[side], index) : Infinity;
    const weekendAt = params.weekend?.close ? weekendCloseIndex(candles, index) : Infinity;
    const trade = runTrade(candles, index, side, takes, stop,
      { liquidationPct: liquidationMove(side, leverage, maintenance), breakeven, closeAt, weekendAt });
    Object.assign(trade, { margin, size: margin * leverage, locked: margin, settled: 0 });
    for (const fill of trade.fills) fill.pnl = fillPnl(trade, fill, fee);
    // итог сделки известен, только когда позиция закрыта целиком
    trade.pnl = trade.exitIndex === Infinity ? null : trade.fills.reduce((sum, fill) => sum + fill.pnl, 0);
    trades.push(trade);
    open.push(trade);
  }
  return { trades, skipped };
}

/** Капитал на закрытие каждой свечи начиная с start: закрытые сделки плюс переоценка открытых. */
export function equityCurve(candles, trades, start, deposit) {
  const curve = new Float64Array(candles.length - start); // сначала изменения по свечам, потом сумма
  for (const trade of trades) {
    const last = trade.pnl !== null ? trade.exitIndex : candles.length - 1;
    let previous = 0;
    let realized = 0;
    let remaining = 1;
    let done = 0;
    for (let i = trade.entryIndex + 1; i <= last; i++) {
      for (; done < trade.fills.length && trade.fills[done].index === i; done++) {
        realized += trade.fills[done].pnl;
        remaining -= trade.fills[done].share;
      }
      const floating = remaining > 1e-9
        ? Math.max((trade.size * remaining * trade.side * (candles[i].close - trade.entry)) / trade.entry, -trade.margin * remaining)
        : 0;
      curve[Math.max(i - start, 0)] += realized + floating - previous;
      previous = realized + floating;
    }
  }
  return accumulate(curve, deposit);
}

/** Депозит на закрытие каждой свечи начиная с start только по закрытым частям сделок, без переоценки открытых. */
export function balanceCurve(candles, trades, start, deposit) {
  const curve = new Float64Array(candles.length - start);
  for (const { fills } of trades) {
    for (const fill of fills) curve[Math.max(fill.index - start, 0)] += fill.pnl;
  }
  return accumulate(curve, deposit);
}

/** Превращает изменения по свечам в значения, начиная с initial (на месте). */
function accumulate(curve, initial) {
  let total = initial;
  for (let i = 0; i < curve.length; i++) {
    total += curve[i];
    curve[i] = total;
  }
  return curve;
}

/** Наибольшее падение капитала от предыдущего максимума, % (отрицательное число или 0). */
export function maxDrawdown(equity, deposit) {
  let peak = deposit;
  let worst = 0;
  for (const value of equity) {
    peak = Math.max(peak, value);
    worst = Math.min(worst, value / peak - 1);
  }
  return worst * 100;
}

/** Доходность по дням UTC: от вчерашнего капитала (compound) или от начального депозита. */
export function dailyReturns(candles, equity, start, deposit, compound) {
  const dayOf = (i) => Math.floor((candles[start + i].end - 1) / DAY);
  const returns = [];
  let previous = deposit;
  for (let i = 0; i < equity.length; i++) {
    if (i < equity.length - 1 && dayOf(i + 1) === dayOf(i)) continue;
    if (compound) returns.push(previous > 0 ? equity[i] / previous - 1 : 0);
    else returns.push((equity[i] - previous) / deposit);
    previous = equity[i];
  }
  return returns;
}

/** Годовой коэффициент Шарпа по дневным доходностям, безрисковая ставка 0. */
export function sharpe(days) {
  const mean = days.reduce((sum, x) => sum + x, 0) / days.length;
  const deviation = Math.sqrt(days.reduce((sum, x) => sum + (x - mean) ** 2, 0) / days.length);
  return deviation > 1e-12 ? (mean / deviation) * Math.sqrt(YEAR_DAYS) : null;
}

export function summarize(candles, { trades, skipped }, start, { deposit, compound },
  equity = equityCurve(candles, trades, start, deposit)) {
  const closed = trades.filter((t) => t.pnl !== null);
  const sum = (list) => list.reduce((total, t) => total + t.pnl, 0);
  const wins = closed.filter((t) => t.pnl > 0);
  const gain = sum(wins);
  const loss = -sum(closed.filter((t) => t.pnl < 0));
  const returns = dailyReturns(candles, equity, start, deposit, compound);
  const finalEquity = equity.length ? equity[equity.length - 1] : deposit;
  return {
    sharpe: trades.length ? sharpe(returns) : null,
    profitFactor: loss > 0 ? gain / loss : gain > 0 ? Infinity : null,
    finalEquity,
    totalReturn: (finalEquity / deposit - 1) * 100,
    maxDrawdown: maxDrawdown(equity, deposit),
    trades: closed.length,
    winRate: closed.length ? (wins.length / closed.length) * 100 : null,
    open: trades.length - closed.length,
    skipped: skipped.length,
    noFunds: skipped.filter((s) => s.reason === "funds").length,
    weekendSkipped: skipped.filter((s) => s.reason === "weekend").length,
    liquidations: closed.filter((t) => t.fills.some((f) => f.reason === "liquidation")).length,
    takeHits: [1, 2, 3].map((n) => trades.filter((t) => t.fills.some((f) => f.take === n)).length),
    breakevenExits: closed.filter((t) => t.fills.some((f) => f.reason === "breakeven")).length,
    reversed: closed.filter((t) => t.fills.some((f) => f.reason === "reverse")).length,
    weekendClosed: closed.filter((t) => t.fills.some((f) => f.reason === "weekend")).length,
    ambiguous: closed.filter((t) => t.ambiguous).length,
    days: returns.length,
  };
}
