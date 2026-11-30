"""Строки стакана для базы режима TradFi: порт расчётов tradfi_smart (common/book.py, download/minute_book.py, download/average_30m.py,
dashboard/live.py, download/l4_book.py), чтобы строки, дописанные сервером, были теми же, что строит tradfi_smart из CSV.

Строка — словарь {ts, snapshot_ts, gap_sec, mid, complete, crossed, orders, reach_bid_pct, reach_ask_pct, depths: [(глубина, bids, asks, ratio, covered)]}.
Числа округляются так же, как при записи в CSV (две цифры), потому что получасовые средние tradfi_smart считает уже по округлённым минутным значениям.
"""
import math
from datetime import datetime, timezone

HALF = 1800                      # сек: получасовое окно
MAX_GAP = 120                    # сек: снимок получасовой строки отстоит от её времени не дальше
L4_DEPTHS = [1.5, 3, 5, 8, 30, 60]


def moment(value):
    """Время снимка в секундах Unix: строка ISO или миллисекунды (как в ответах 0xArchive)."""
    if isinstance(value, (int, float)):
        return value / 1000
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


def two(value):
    """Число так, как оно попадает в CSV (f"{x:.2f}") и читается обратно."""
    return float(f"{value:.2f}")


# ---------- обычный стакан (история 0xArchive) ----------
def parse_book(data):
    """data из ответа /l2 или элемента истории -> (биды, аски, обрезан ли стакан)."""
    bids = [(float(x["px"]), float(x["sz"])) for x in data["bids"]]
    asks = [(float(x["px"]), float(x["sz"])) for x in data["asks"]]
    truncated = data["bid_levels"] > len(bids) or data["ask_levels"] > len(asks)
    return bids, asks, truncated


def depth_sums(bids, asks, percents, truncated=False):
    """(суммы бидов, суммы асков, покрыта ли граница) по percents: биды в [mid*(1-p), mid], аски в [mid, mid*(1+p)], сумма — цена * объём.
    Если стакан обрезан, граница покрыта, только когда самый дальний полученный уровень лежит за ней."""
    mid = (max(p for p, _ in bids) + min(p for p, _ in asks)) / 2
    bid_sums = [sum(p * s for p, s in bids if p >= mid * (1 - pc / 100)) for pc in percents]
    ask_sums = [sum(p * s for p, s in asks if p <= mid * (1 + pc / 100)) for pc in percents]
    lowest_bid = min(p for p, _ in bids)
    highest_ask = max(p for p, _ in asks)
    covered = [not truncated or (lowest_bid <= mid * (1 - pc / 100) and highest_ask >= mid * (1 + pc / 100)) for pc in percents]
    return bid_sums, ask_sums, covered


def _depth_rows(percents, bid_sums, ask_sums, covered):
    return [(float(p), two(b), two(a), two(b / a) if a else None, int(ok)) for p, b, a, ok in zip(percents, bid_sums, ask_sums, covered)]


def minute_row(item, taken, depths):
    """Минутная строка из снимка истории: item — элемент ответа, taken — время снимка (секунды Unix), depths — глубины инструмента, %.
    ts — граница минуты, к которой снимок уже известен. None, если у стакана нет одной из сторон."""
    bids, asks, truncated = parse_book(item)
    if not bids or not asks:
        return None
    bid_sums, ask_sums, covered = depth_sums(bids, asks, depths, truncated)
    best_bid, best_ask = max(p for p, _ in bids), min(p for p, _ in asks)
    known = math.ceil(taken / 60) * 60
    stamp = item.get("timestamp")                       # время снимка в CSV — то, что отдал сервис (с миллисекундами), а не вычисленное
    return {"ts": known, "snapshot_ts": moment(stamp) if isinstance(stamp, str) else round(taken, 3), "gap_sec": round(known - taken), "mid": two((best_bid + best_ask) / 2),
            "complete": int(all(covered)), "crossed": int(best_bid >= best_ask), "orders": None, "reach_bid_pct": None, "reach_ask_pct": None,
            "depths": _depth_rows(depths, bid_sums, ask_sums, covered)}


# ---------- L4 (все заявки) ----------
def l4_row(minute, data):
    """Строка из ответа /l4 на начало минуты (секунды UTC); None, если одной из сторон нет."""
    bids = [(float(o["price"]), float(o["size"])) for o in data.get("bids") or []]
    asks = [(float(o["price"]), float(o["size"])) for o in data.get("asks") or []]
    if not bids or not asks:
        return None
    counts = data.get("bid_count") or len(bids), data.get("ask_count") or len(asks)
    truncated = counts[0] > len(bids) or counts[1] > len(asks)
    bid_sums, ask_sums, covered = depth_sums(bids, asks, L4_DEPTHS, truncated)
    best_bid, best_ask = max(p for p, _ in bids), min(p for p, _ in asks)
    mid = (best_bid + best_ask) / 2
    return {"ts": minute, "snapshot_ts": float(minute), "gap_sec": 0, "mid": two(mid), "complete": int(all(covered)), "crossed": int(best_bid >= best_ask),
            "orders": sum(counts), "reach_bid_pct": two((1 - min(p for p, _ in bids) / mid) * 100), "reach_ask_pct": two((max(p for p, _ in asks) / mid - 1) * 100),
            "depths": _depth_rows(L4_DEPTHS, bid_sums, ask_sums, covered)}


# ---------- получасовые строки ----------
def windows(rows, window=HALF):
    """(конец окна, строки по одной на минуту) по возрастанию времени; rows — минутные строки по порядку. Из нескольких снимков одной минуты остаётся последний.
    Последнее окно берётся, только если дошло до своей границы."""
    end, known, minutes = None, None, {}
    for row in rows:
        known = row["ts"]
        bucket = -(-known // window) * window
        if end is not None and bucket < end:
            raise ValueError("минутные строки не отсортированы по времени")
        if bucket != end:
            if minutes:
                yield end, list(minutes.values())
            end, minutes = bucket, {}
        minutes[known] = row
    if minutes and known == end:
        yield end, list(minutes.values())


def _mean(values, digits=2):
    values = [v for v in values if v is not None]
    return float(f"{sum(values) / len(values):.{digits}f}") if values else None


def average(end, rows):
    """Среднее за получасовое окно по минутным строкам: все числа усредняются как есть (в том числе отношения), у covered, complete и crossed
    получается доля минут. snapshot_ts — время последнего вошедшего снимка. Минутные строки уже округлены, как в CSV."""
    first = rows[0]["depths"]
    depths = []
    for i, d in enumerate(first):
        column = [r["depths"][i] for r in rows if len(r["depths"]) > i]
        depths.append((d[0], _mean([c[1] for c in column]), _mean([c[2] for c in column]), _mean([c[3] for c in column]), _mean([c[4] for c in column])))
    return {"ts": end, "snapshot_ts": rows[-1]["snapshot_ts"], "gap_sec": _mean([r["gap_sec"] for r in rows], 0), "mid": _mean([r["mid"] for r in rows]),
            "complete": _mean([r["complete"] for r in rows]), "crossed": _mean([r["crossed"] for r in rows]),
            "orders": _mean([r["orders"] for r in rows]), "reach_bid_pct": _mean([r["reach_bid_pct"] for r in rows]),
            "reach_ask_pct": _mean([r["reach_ask_pct"] for r in rows]), "depths": depths}


def snapshot_rows(minutes, since=0):
    """Строки получасовых снимков из минутных строк по порядку: для каждой границы получаса позже since — последний снимок не позже неё, если он не дальше MAX_GAP.
    Граница берётся, только когда есть снимок позже неё. Покрытие глубин (covered) в этих строках не хранится (как в файле снимков tradfi_smart)."""
    previous = None
    for row in minutes:
        at = row["snapshot_ts"]
        if previous:
            end = max(-int(-previous[0] // HALF) * HALF, (int(since) // HALF + 1) * HALF)
            while end < at:
                if end - previous[0] <= MAX_GAP:
                    old = previous[1]
                    yield {**old, "ts": end, "gap_sec": round(end - previous[0]), "depths": [(d[0], d[1], d[2], d[3], None) for d in old["depths"]]}
                end += HALF
        previous = (at, row)
