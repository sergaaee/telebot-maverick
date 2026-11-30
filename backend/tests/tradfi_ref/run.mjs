// Раннер сверки: те же шаги, что в dashboard/static/app.js (redraw → recount). Вход — JSON в stdin, выход — JSON в stdout.
// Вход: { saved, source, maxLeverage, depths, trend: {frames, periods}, book: [{time, ratios, ok, trend}],
//         minutes: {end, open, high, low, close}, fee }
import { text } from "node:stream/consumers";
import { balanceCurve, equityCurve, reversalMinutes, simulate, summarize } from "./backtest.js";
import {
  createScanner, entryMinute, minuteEntries, normalizeStrategy, parseExit, parseTrade, simulationParams, tradeRules,
} from "./strategy.js";
import { isWeekend, nextWeekendStart } from "./weekend.js";

const SIDES = ["long", "short"];

function run(task) {
  const { end, open, high, low, close } = task.minutes;
  const minutes = end.map((time, i) => ({ end: time, open: open[i], high: high[i], low: low[i], close: close[i] }));
  const settings = normalizeStrategy(task.saved, task.source);
  const rules = tradeRules(task.maxLeverage);
  const exits = Object.fromEntries(SIDES.map((side) => [side, parseExit(settings.trade.exits[side])]));
  const values = parseTrade(settings.trade, rules);
  if (task.fee !== null && task.fee !== undefined) values.fee = rules.fee(task.fee) ? task.fee : null;
  const params = simulationParams(settings.trade, values, Object.fromEntries(SIDES.map((s) => [s, exits[s].value])), task.maxLeverage);
  const scanner = createScanner(settings, task.depths, task.trend, rules);
  const found = new Map();
  const arrowsOut = [];
  for (const snapshot of task.book) {
    const result = scanner.next(snapshot);
    found.set(snapshot.time, result);
    arrowsOut.push({
      time: snapshot.time, hits: result.hits.map((r) => r.number), unknown: result.unknown,
      arrows: Object.fromEntries(Object.entries(result.arrows).map(([color, a]) => [color, { ...a, trend: a.trend }])),
    });
  }
  const { entries, timeOf, missing } = minuteEntries(task.book, ({ time }) => found.get(time).arrows, minutes);
  const from = task.book.find((s) => entryMinute(minutes, s.time) >= 0)?.time ?? null;
  const out = {
    params: params !== null, active: scanner.active.map((r) => r.number), required: scanner.required,
    arrows: arrowsOut, entries: entries.map((e) => [e.index, e.side]),
    timeOf: [...timeOf].map(([key, time]) => [...key.split(":").map(Number), time]), missing, from, rows: null, reversals: null,
    weekend: task.probes.map((t) => [t, isWeekend(t), nextWeekendStart(t)]),
  };
  if (params && from !== null) {
    const reversals = params.reverse ? reversalMinutes(entries) : null;
    out.reversals = reversals;
    const start = entryMinute(minutes, from);
    out.start = start;
    out.rows = {};
    for (const [name, sides] of [["long", [1]], ["short", [-1]], ["total", [1, -1]]]) {
      const result = simulate(minutes, entries.filter((e) => sides.includes(e.side)), { ...params, reversals });
      const equity = equityCurve(minutes, result.trades, start, params.deposit);
      const balance = balanceCurve(minutes, result.trades, start, params.deposit);
      out.rows[name] = {
        trades: result.trades.map((t) => ({
          side: t.side, entryIndex: t.entryIndex, entry: t.entry, takes: t.takes, stop: t.stop, liquidation: t.liquidation,
          exitIndex: t.exitIndex, ambiguous: t.ambiguous, margin: t.margin, size: t.size, pnl: t.pnl, fills: t.fills,
        })),
        skipped: result.skipped, summary: summarize(minutes, result, start, params, equity),
        equityTail: Array.from(equity.slice(-5)), balanceTail: Array.from(balance.slice(-5)),
      };
    }
  }
  return out;
}

const replacer = (key, value) => (value === Infinity ? "Infinity" : value === -Infinity ? "-Infinity" : Number.isNaN(value) ? "NaN" : value);
process.stdout.write(JSON.stringify(run(JSON.parse(await text(process.stdin))), replacer));
