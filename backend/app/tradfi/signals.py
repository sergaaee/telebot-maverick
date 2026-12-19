"""Сигналы режима TradFi: какие входы берёт бэктест и чем кончаются позиции по ним — порт dashboard/evaluate.mjs из tradfi_smart на движок Maverick (engine.py).

evaluate — полный расчёт конфига по всей истории (новые входы, описание сделок для сообщений, сводка для приветствия); follow — досчёт одной позиции по минутным
свечам с уровнями, названными в сигнале (набор потом можно изменить — итоги придут по прежним уровням)."""
import uuid
from bisect import bisect_left
from types import SimpleNamespace

from . import engine as E
from . import shared
from .bookmath import HALF
from .store import Minutes
from .week import next_weekend_start

BARS = 90               # получасовых свечей на картинке сигнала
LATE_BOOK = 900         # сек: столько ждать очередной снимок стакана, прежде чем досчитывать позиции с разворотом без него
INF = float("inf")


def whole(value):
    """2.0 -> 2: число из настроек разбирается как дробное, а в сообщении «2-я стрелка», а не «2.0-я»."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def half_hour_bars(m, until, count=BARS):
    """Получасовые свечи [время открытия, o, h, l, c] из минутных, закрывшихся не позже until."""
    found = []
    i = bisect_left(m.end, until + 1) - 1
    while i >= 0:
        end = m.end[i]
        t = (end - 1) // HALF * HALF
        if found and found[-1][0] == t:
            bar = found[-1]
            bar[1], bar[2], bar[3] = m.o[i], max(bar[2], m.h[i]), min(bar[3], m.l[i])
        elif len(found) == count:
            break
        else:
            found.append([t, m.o[i], m.h[i], m.l[i], m.c[i]])
        i -= 1
    return found[::-1]


def trend_text(trend, side):
    own = trend[side]
    if not own["periods"] or not own["frames"]:
        return None
    frames = ", ".join(E.FRAME_NAMES[f] for f in own["frames"])
    return f"цена {'выше' if own['direction'] == 'above' else 'ниже'} EMA {', '.join(str(p) for p in own['periods'])} на {frames}"


def position_of(signal, instrument, sub_name, source):
    """То, что названо в сигнале: по этим уровням присылаются итоги, даже если конфиг потом изменят."""
    return {
        "id": uuid.uuid4().hex[:12], "instrument": instrument, "preset": sub_name, "source": source,
        "side": 1 if signal["side"] == "long" else -1, "time": signal["time"], "entry_end": signal["entry_end"],
        "entry": signal["entry"], "takes": [{"pct": t["pct"], "share": t["share"]} for t in signal["takes"]],
        "stop_pct": signal["stop"]["set"], "liquidation_pct": signal["liquidation_pct"], "breakeven": signal["breakeven"],
        "reverse": signal["reverse"], "weekend_close": signal["weekend_close"], "fee": signal["fee"],
        "margin": signal["margin"], "size": signal["size"], "sent": 0, "checked": 0,
        **({"limit": dict(signal["limit"]), "order": "pending"} if signal.get("limit") else {}),      # вход лимиткой: ордер ждёт исполнения, entry — уровень ордера, пока он не исполнен
    }


def fills_out(fills, m):
    return [{"reason": f.reason, "take": f.take, "share": f.share, "price": f.price, "pnl": f.pnl, "time": m.end[f.index]} for f in fills]


def atr_note(trade, exit_):
    """Для сигнала, у которого стоп или тейки заданы в ATR: ATR на вход (в цене), таймфрейм, период и расстояния в ATR (стоп — None, если он в %; тейки — [] если в %). Иначе None."""
    atr = exit_.get("atr")
    if not atr or trade.atr is None:
        return None
    return {"value": trade.atr, "tf": atr["tf"], "period": atr["period"], "stop": exit_["stop"] if atr["stop"] else None,
            "takes": [t["pct"] for t in exit_["takes"]] if atr["take"] else []}


def evaluate(store, instrument, saved, source, fee, since=None, example=False):
    """Полный расчёт конфига по базе. saved — настройки в виде набора tradfi_smart (service.saved_settings), fee — комиссия, % за вход и выход вместе.

    Возвращает {problem, signals, summary, now, price, latest, turns}: signals — входы после since (или последний вход, если example), у каждого всё для сообщения
    и картинки; turns — минуты разворотных сигналов по сторонам позиции (нужны, чтобы досчитывать позиции с закрытием по развороту)."""
    info = store.info(instrument)
    snaps, meta = store.book(instrument, source)
    m = store.minutes(instrument)
    out = {"problem": None, "signals": [], "summary": None, "now": m.end[-1] if len(m) else None, "price": m.c[-1] if len(m) else None,
           "latest": snaps[-1].time if snaps else None, "turns": {}}
    if not len(m) or not snaps:
        out["problem"] = "в базе нет свечей или стакана этого источника"
        return out
    comp = shared.compute(store, instrument, saved, snaps, info["depths"], meta, m, info["max_leverage"], source, fee=fee, rows=("total",))
    if comp.params is None or not comp.scanner.active:
        out["problem"] = " ".join(comp.problems) or "настройки заполнены неверно"
        return out
    if comp.first_time is None:
        out["problem"] = "ни у одного снимка стакана нет минутной свечи: свечи не докачаны"
        return out
    params, scanner = comp.params, comp.scanner
    trades, skipped = comp.rows["total"]
    by_time = {s.time: (s, res) for s, res in comp.found}
    limit = params.get("limit")
    orders = skipped.orders if limit else {}                # ордера на вход лимиткой, которые не исполнились или ещё ждут: сигнал по ним был, позиции пока нет
    reasons = {(index, side): reason for side, index, reason in skipped if reason in E.LIMIT_REASONS}

    def open_at(index):
        return {name: sum(1 for t in trades if t.side == sign and t.open_index <= index and t.exit_index > index) for name, sign in (("long", 1), ("short", -1))}

    def describe(trade):
        d = trade.side
        color = "up" if d == 1 else "down"
        time = comp.time_of[(trade.entry_index, d)]
        snapshot, res = by_time[time]
        own = [r for r in res["hits"] if r.color == color]
        arrow = res["arrows"][color]
        exit_ = params["exits"][d]
        liq_pct = E.liquidation_move(d, params["leverage"], params["maintenance"])
        liquidated = trade.stop_pct >= liq_pct
        stop_price = trade.liquidation if liquidated else trade.stop

        def pnl(price, share, reason):
            return E.fill_pnl(trade, SimpleNamespace(price=price, share=share, reason=reason), params["fee"])

        entry_end = m.end[trade.entry_index]
        order = None
        if limit:
            state = "filled" if trade.fill_index is not None else {"limit": "expired", "cancel": "cancelled", "pending": "pending"}[reasons[(trade.entry_index, d)]]
            order = {"pct": limit["pct"], "dir": limit["dir"], "ttl": limit["ttl"], "level": trade.limit_level, "ref": trade.ref, "state": state,
                     "until": E.limit_deadline(entry_end, limit, params["weekend"]), "weekend": bool(params["weekend"]["noEntry"] or params["weekend"]["close"]),
                     "filled_at": m.start[trade.fill_index] if trade.fill_index is not None else None}
        return {
            **({"limit": order} if order else {}),
            "side": "long" if d == 1 else "short", "time": time, "entry_end": entry_end, "entry": trade.entry, "margin": trade.margin, "size": trade.size,
            "takes": [{"pct": trade.takes_pct[i], "share": t["share"], "price": trade.takes[i], "pnl": pnl(trade.takes[i], t["share"], "take")} for i, t in enumerate(exit_["takes"])],
            "atr": atr_note(trade, exit_),
            "stop": {"pct": liq_pct if liquidated else trade.stop_pct, "price": stop_price, "set": trade.stop_pct, "liquidation": liquidated,
                     "pnl": pnl(stop_price, 1, "liquidation" if liquidated else "stop")},
            "liquidation": {"pct": liq_pct, "price": trade.liquidation}, "liquidation_pct": liq_pct, "breakeven": exit_["breakeven"], "reverse": params["reverse"],
            "fee": params["fee"], "weekend_close": params["weekend"]["close"], "closes_at": next_weekend_start(entry_end) if params["weekend"]["close"] else None,
            "leverage": params["leverage"], "share": params["share"], "deposit": params["deposit"], "compound": params["compound"],
            "rules": [E.describe_rule(r) for r in own],
            "values": [{"depth": info["depths"][i], "value": snapshot.ratios[i]} for i in sorted({c[0] for r in own for c in r.conditions})],
            "streak": {"length": arrow["length"], "need": whole(arrow["need"]), "once": scanner.once}, "open": open_at(trade.entry_index),
            "limits": {"long": whole(params["limits"][1]), "short": whole(params["limits"][-1])}, "fills": fills_out(trade.fills, m), "closed": trade.exit_index != INF,
        }

    pool = sorted([*trades, *orders.values()], key=lambda t: (t.entry_index, t.side)) if limit else trades
    wanted = pool[-1:] if example else [t for t in pool if comp.time_of[(t.entry_index, t.side)] > (since or 0)]
    out["signals"] = [describe(t) for t in wanted]
    for signal in out["signals"]:
        signal["candles"] = half_hour_bars(m, out["now"] if not example else signal["entry_end"])
    colors = {r.color for r in scanner.active}
    settings = comp.settings
    out["summary"] = {
        "sides": [{"side": side, "rules": [E.describe_rule(r) for r in scanner.active if r.color == color], "need": whole(scanner.required[color]),
                   "exit": params["exits"][sign], "trend": trend_text(settings["trend"], side), "limit": None if params["limits"][sign] == INF else whole(params["limits"][sign])}
                  for side, sign, color in (("long", 1, "up"), ("short", -1, "down")) if color in colors],
        "once": scanner.once, "reverse": params["reverse"], "weekend": params["weekend"], "share": params["share"], "deposit": params["deposit"],
        "leverage": params["leverage"], "compound": params["compound"], "fee": params["fee"], "open": open_at(len(m) - 1), "limit": limit}
    if comp.reversals:
        # минуты разворотных сигналов по стороне закрываемой позиции: хвост хватает — позиции живут не дольше недель
        out["turns"] = {str(sign): [m.end[i] for i in found][-300:] for sign, found in comp.reversals.items()}
    return out


def follow(m, position, turns, now, known_book=0):
    """Досчитывает позицию по минутным свечам m (store.minutes): {id, fills, closed, ambiguous} или {id, missing: True}, если свечи входа в базе нет.

    turns — минуты разворотных сигналов {сторона позиции: [конец минуты]} последнего полного расчёта конфига; known_book — время последнего учтённого
    снимка стакана: разворот приходит со снимком, пока следующий не получен, дальше его минуты считать рано (но не дольше LATE_BOOK)."""
    start = bisect_left(m.end, position["entry_end"])
    if start >= len(m) or m.end[start] != position["entry_end"]:
        return {"id": position["id"], "missing": True}
    stop = len(m)
    if position["reverse"] and known_book and now < known_book + HALF + LATE_BOOK:
        stop = bisect_left(m.end, known_book + HALF + 1)
    c = Minutes(m.start[start:stop], m.end[start:stop], m.o[start:stop], m.h[start:stop], m.l[start:stop], m.c[start:stop], parent=m.parent or m)
    close_at = INF
    if position["reverse"]:
        turn = next((t for t in (turns or {}).get(str(position["side"]), []) if t > position["entry_end"]), None)
        if turn is not None:
            i = bisect_left(c.end, turn)
            if i < len(c) and c.end[i] == turn:
                close_at = i
    limit, fill_at = position.get("limit"), None
    if limit:       # вход лимиткой: сначала узнаём, исполнился ли ордер (свечи после сигнала), и только потом ведём позицию от свечи исполнения
        found, why, _ = E.limit_order(c, 0, position["side"], limit, close_at, {"close": limit.get("weekend")})
        if found is None:
            state = {"limit": "expired", "cancel": "cancelled", "pending": "pending"}[why]
            return {"id": position["id"], "fills": [], "closed": state != "pending", "ambiguous": False, "order": {"state": state}}
        fill_at = found
    weekend_at = E.weekend_close_index(c.end, 0 if fill_at is None else fill_at[0]) if position.get("weekend_close") else INF
    trade = E.run_trade(c, 0, position["side"], position["takes"], position["stop_pct"], position["liquidation_pct"], position["breakeven"], close_at, weekend_at, fill_at)
    money = SimpleNamespace(side=position["side"], entry=trade.entry, margin=position["margin"], size=position["size"])
    for fill in trade.fills:
        fill.pnl = E.fill_pnl(money, fill, position["fee"])
    out = {"id": position["id"], "fills": fills_out(trade.fills, c), "closed": trade.exit_index != INF, "ambiguous": trade.ambiguous}
    if fill_at is not None:
        out["order"] = {"state": "filled", "price": trade.entry, "time": c.start[fill_at[0]]}
    return out

