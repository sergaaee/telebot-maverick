// Выходные традиционных рынков: с пятницы 20:00 по Нью-Йорку (конец after-hours) до понедельника 00:00 там же.
// Переход США на летнее и зимнее время учитывается, праздники — нет. Всё время здесь в секундах UTC.
const DAY = 86400;
const CLOSE_HOUR = 20; // час по Нью-Йорку, когда в пятницу кончается after-hours

const newYork = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", hourCycle: "h23",
  year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric",
});

/** На сколько секунд часы Нью-Йорка отличаются от UTC в момент time (отрицательное число). */
function offset(time) {
  const p = Object.fromEntries(newYork.formatToParts(time * 1000).map(({ type, value }) => [type, Number(value)]));
  return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) / 1000 - time;
}

/** Момент, когда часы Нью-Йорка показывают wall (те же дата и время, записанные как UTC). */
const fromNewYork = (wall) => wall - offset(wall - offset(wall));

const found = new Map(); // номер недели -> { from, to }

/** Выходные номер week: пятница — день 7 * week + 1 от 01.01.1970 (тот был четвергом). */
function weekend(week) {
  let own = found.get(week);
  if (!own) {
    const friday = (7 * week + 1) * DAY;
    own = { from: fromNewYork(friday + CLOSE_HOUR * 3600), to: fromNewYork(friday + 3 * DAY) };
    found.set(week, own);
  }
  return own;
}

/** Идущие в момент time или ближайшие после него выходные { from, to }: to уже не выходной. */
export function weekendAfter(time) {
  let week = Math.floor((time / DAY - 1) / 7) - 1;
  while (weekend(week).to <= time) week++;
  return weekend(week);
}

/** Приходится ли момент time на выходные. */
export const isWeekend = (time) => weekendAfter(time).from <= time;

/** Начало первых выходных, наступающих позже time. */
export function nextWeekendStart(time) {
  const own = weekendAfter(time);
  return own.from > time ? own.from : weekendAfter(own.to).from;
}
