"""«Сейчас» режима TradFi, как в шапке дашборда tradfi_smart: последний полученный минутный стакан и то, чем стала бы идущая получасовка, закончись она сейчас
(ожидаемое значение к следующему отчёту) вместе с тем, что при таких значениях дали бы правила сигналов."""
import time

from . import bookmath as B
from . import engine as E
from .schema import BOOK_KINDS
from .store import Snapshot, reliability
from .sync import book_rows, last_time
from .week import is_weekend

FRESH = 300          # сек: по более старому минутному стакану предварительные сигналы не показываются


def _view(row, depths):
    """Отношения по глубинам инструмента и можно ли им верить (то же правило, что у строк, которые читает расчёт)."""
    by = {float(d[0]): (d[1], d[2], d[3], d[4]) for d in row["depths"]}
    values = [by.get(float(d)) for d in depths]
    return [v[2] if v else None for v in values], reliability(values, row["complete"], row["crossed"])


def outcome(item, weekend_blocked):
    if item["trend"]:
        return "отсеет фильтр тренда"
    if item["entry"]:
        return "вход придётся на выходные, позиция не откроется" if weekend_blocked else "будет вход"
    if item["need"] is None:
        return "вход не определён: проверьте число отчётов подряд"
    return f"без входа: {item['length']}-й отчёт подряд, нужно {E.fmt(item['need'])}"


def now_values(store, name, source, depths, scanner=None, weekend_no_entry=False, now=None):
    """{latest, preview}. latest — последний минутный стакан источника (минутный или L4): время снимка, отношения по глубинам depths и надёжность каждого.
    preview — идущая получасовка (среднее минутных строк окна или последний снимок, как у строки соответствующего вида); None, если её строка уже есть,
    или минутный стакан старше FRESH секунд. pending — что дали бы правила scanner (после последнего отчёта) при таких значениях."""
    now = time.time() if now is None else now
    kind = "l4_1m" if source == "l4" else "1m"
    with store._con() as con:
        last = last_time(con, name, kind)
        if last is None:
            return {"latest": None, "preview": None}
        end = -(-int(last) // B.HALF) * B.HALF
        rows = book_rows(con, name, kind, after=end - B.HALF, until=end)
        book_last = last_time(con, name, BOOK_KINDS[source])
    if not rows:
        return {"latest": None, "preview": None}
    last_row = rows[-1]
    taken = last_row["snapshot_ts"]
    ratios, ok = _view(last_row, depths)
    latest = {"at": int(taken * 1000), "ratios": ratios, "ok": ok}
    if (book_last is not None and book_last >= end) or now - taken > FRESH:
        return {"latest": latest, "preview": None}
    window = list({r["ts"]: r for r in rows}.values())                  # из нескольких снимков одной минуты остаётся последний
    if source == "snapshot":
        value = {**last_row, "depths": [(d[0], d[1], d[2], d[3], None) for d in last_row["depths"]]}      # у снимков покрытия глубин нет
    else:
        value = B.average(end, window)
    p_ratios, p_ok = _view(value, depths)
    pending = []
    if scanner is not None:
        minutes = store.minutes(name)
        flags = store.trend_for(name, [minutes.end[-1]])[0][0] if len(minutes) else [0] * 25
        snapshot = Snapshot(end, p_ratios, p_ok)
        snapshot.trend = flags
        blocked = bool(weekend_no_entry and is_weekend(end))
        for item in scanner.peek(snapshot):
            pending.append({"color": item["color"], "side": E.COLOR_SIDE[item["color"]], "rules": [E.describe_rule(r) for r in item["rules"]],
                            "entry": bool(item["entry"]), "trend": bool(item["trend"]), "length": item["length"], "need": item["need"],
                            "text": outcome(item, blocked)})
    return {"latest": latest, "preview": {"time": end * 1000, "at": int(taken * 1000), "minutes": len(window), "ratios": p_ratios, "ok": p_ok, "pending": pending,
                                          "averaged": source != "snapshot"}}
