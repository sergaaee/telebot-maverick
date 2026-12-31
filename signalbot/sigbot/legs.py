"""Ноги пирамидинга на бирже. Позиция по тикеру там одна, а у каждого входа (первый и доборы) свои стоп и тейки на свой объём: стоп одного не должен закрывать остальные.

Бот запоминает ордера каждой ноги (meta, ключ legs:<конфиг>:<биржа>:<монета>) и раз в цикл сверяет их с биржей (sync): исполнился тейк — стоп ноги уменьшается до остатка;
сработал стоп — снимаются тейки этой ноги (иначе они сработали бы за счёт остальных). Ордер пропал, а позиция не уменьшилась — это не исполнение (сняли вручную или биржа
ещё не обновила ответ): ждём GRACE и только потом перестаём его вести."""
import json

PREFIX = "legs:"
GRACE = 180.0               # сек: столько ждём, пока биржа согласованно покажет и ордера, и позицию


def key(config_id, exchange, symbol):
    return f"{PREFIX}{config_id}:{exchange}:{symbol.split('/')[0]}"


def enabled(p, ad):
    """Бывает ли учёт по ногам: пирамидинг с отдельными ногами (при усреднении позиция и стоп одни) на настоящей бирже."""
    return bool(p.get("pyramid_enabled") and not p.get("pyramid_avg") and ad.real and getattr(ad, "stackable", False))


def load(db, config_id, exchange, symbol):
    try:
        return json.loads(db.get_meta(key(config_id, exchange, symbol), "") or "null")
    except ValueError:
        return None


def save(db, config_id, exchange, symbol, book):
    db.set_meta(key(config_id, exchange, symbol), json.dumps(book) if book and book["legs"] else "")


def find(book, side, n):
    """Запись ноги номер n (последняя, если номер повторялся) или None — нога не ведётся (открыта не ботом или до появления учёта)."""
    return next((leg for leg in reversed(book["legs"] if book else []) if leg["side"] == side and leg["leg"] == n), None)


def title(n):
    """«основного входа» / «добора 1» — в родительном падеже: «стоп …», «объём …»."""
    return "основного входа" if n <= 1 else f"добора {n - 1}"


def name(n):
    """То же в именительном."""
    return "основной вход" if n <= 1 else f"добор {n - 1}"


def new_leg(n, side, now, amount, orders, entry_order=None):
    stop = next((o for o in orders if o.get("kind") == "stop"), None)
    return {"leg": n, "side": side, "ts": now, "amount": amount, "left": amount, "order": entry_order, "done": False,
            "stop": {"id": stop.get("id"), "price": stop.get("price"), "amount": float(stop.get("amount") or amount)} if stop else None,
            "takes": [{"id": o.get("id"), "price": o.get("price"), "amount": float(o.get("amount") or 0)} for o in orders if o.get("kind") == "take"]}


def live_ids(ad, symbol):
    return {str(i) for i in ad.live_order_ids(symbol)}


def alive(ad, order_id, live):
    check = getattr(ad, "alive", None)          # BloFin copy trading: составные id (стоп входа из нескольких ног)
    return bool(check(order_id, live)) if callable(check) else str(order_id) in live


def mark_seen(ad, leg, live):
    for o in [leg["stop"], *leg["takes"]]:
        if o and o["id"] is not None and alive(ad, o["id"], live):
            o["seen"] = True
            o.pop("miss", None)


def order_ids(leg):
    return [o["id"] for o in [leg["stop"], *leg["takes"]] if o and o["id"] is not None]


def _entry_kw(ad, leg):
    """BloFin copy trading: позиция — это ордер входа, стоп и закрытие адресуются по его id."""
    return {"entry": leg["order"]} if getattr(ad, "by_order", False) and leg.get("order") is not None else {}


def move_stop(ad, symbol, leg, price):
    """Стоп ЭТОЙ ноги на price и на её остаток: новый ставится первым, старый снимается после — ни на миг без стопа."""
    old = leg["stop"]
    res = ad.own_stop(symbol, leg["side"], leg["left"], price, **_entry_kw(ad, leg))
    leg["stop"] = {"id": res.get("id"), "price": price, "amount": float(res.get("amount") or leg["left"])}
    if old and old.get("id") is not None and old["id"] != res.get("id"):
        try:
            ad.cancel_ids(symbol, [old["id"]])
        except Exception:                        # noqa: BLE001 — снимем при следующей сверке
            leg["stale"] = [*leg.get("stale", []), old["id"]]
    try:
        mark_seen(ad, leg, live_ids(ad, symbol))
    except Exception:                            # noqa: BLE001 — увидим при следующей сверке
        pass
    return res


def remove_stop(ad, symbol, leg):
    if leg["stop"] and leg["stop"]["id"] is not None:
        ad.cancel_ids(symbol, [leg["stop"]["id"]])
    leg["stop"] = None


def close(ad, symbol, leg):
    """Закрывает по рынку только остаток этой ноги и снимает её ордера (не снялись — снимет сверка)."""
    res = ad.close_amount(symbol, leg["side"], leg["left"], **_entry_kw(ad, leg))
    leg["done"], leg["left"] = True, 0.0
    try:
        _clean(ad, symbol, leg)
    except Exception:                            # noqa: BLE001
        pass
    return res


def _clean(ad, symbol, leg):
    ids = (order_ids(leg) if leg["done"] else []) + leg.get("stale", [])
    if ids:
        ad.cancel_ids(symbol, ids)
    if leg["done"]:
        leg["stop"], leg["takes"] = None, []
    leg["stale"] = []


def forget(ad, book, side):
    """Позиция стороны закрыта или открывается заново: ордера прежних ног снимаются, записи удаляются (не снялись — остаются закрытыми, снимет сверка)."""
    for leg in [x for x in book["legs"] if x["side"] == side]:
        leg["done"], leg["left"] = True, 0.0
        leg.pop("close", None)
        try:
            _clean(ad, book["symbol"], leg)
        except Exception:                        # noqa: BLE001
            continue
        book["legs"].remove(leg)
    book.get("size", {}).pop(side, None)
    book.get("since", {}).pop(side, None)


def sync(ad, book, now):
    """Сверяет ордера ног с биржей, меняет book. -> [(событие, нога, подробность)]: stopped — сработал стоп ноги (подробность — его цена); stop_lost — стоп пропал, а позиция
    не уменьшилась (цена); restop_failed / cancel_failed — не удалось уменьшить стоп / снять ордера закрытой ноги (ошибка; повторится).
    Не прочитались ордера или позиции — исключение, book не меняется."""
    symbol = book["symbol"]
    live = live_ids(ad, symbol)
    base = symbol.split("/")[0]
    held = [p for p in ad.positions() if (p.get("symbol") or "").split("/")[0] == base]
    events, sizes = [], {}
    for side in sorted({leg["side"] for leg in book["legs"]}):
        group = [leg for leg in book["legs"] if leg["side"] == side]
        size = sizes[side] = sum(float(p.get("size") or 0) for p in held if p.get("side") == side)
        if size <= 0:                            # позиции стороны нет вовсе: снимаем всё (свежий вход биржа может ещё не показывать — ждём)
            if all(now - leg["ts"] > GRACE for leg in group):
                for leg in group:
                    leg["done"], leg["left"] = True, 0.0
            continue
        opened = [leg for leg in group if not leg["done"]]
        gone_by_count = sum(leg["left"] for leg in opened) - size                       # насколько позиция меньше суммы ног
        last = (book.get("size") or {}).get(side)
        gone_by_size = None if last is None else last - size                            # насколько уменьшилась с прошлой сверки (работает и при чужом объёме рядом)

        def confirmed(part):
            return gone_by_count >= part * 0.5 or (gone_by_size is not None and gone_by_size >= part * 0.5)

        def used(part):
            nonlocal gone_by_count, gone_by_size
            gone_by_count -= part
            gone_by_size = None if gone_by_size is None else gone_by_size - part

        def missing(order, leg):
            return order["id"] is not None and not alive(ad, order["id"], live) and (order.get("seen") or now - leg["ts"] > GRACE)

        def waited(order):
            return bool(order.get("seen")) and now - order.setdefault("miss", now) > GRACE

        for leg in opened:
            mark_seen(ad, leg, live)
            stop = leg["stop"]
            if stop and missing(stop, leg):
                if confirmed(leg["left"]):
                    used(leg["left"])
                    leg["done"], leg["left"] = True, 0.0
                    events.append(("stopped", leg, stop["price"]))
                    continue
                if waited(stop):
                    leg["stop"] = None
                    events.append(("stop_lost", leg, stop["price"]))
            for take in list(leg["takes"]):
                if not missing(take, leg):
                    continue
                if confirmed(take["amount"]):
                    used(take["amount"])
                    leg["left"] = max(0.0, leg["left"] - take["amount"])
                    leg["takes"].remove(take)
                elif waited(take):
                    leg["takes"].remove(take)
            if leg["left"] <= leg["amount"] * 1e-6:
                leg["done"], leg["left"] = True, 0.0
            elif leg["stop"] and leg["stop"]["amount"] > leg["left"] * (1 + 1e-6) and not getattr(ad, "by_order", False):
                try:
                    move_stop(ad, symbol, leg, leg["stop"]["price"])
                    leg.pop("warned", None)
                except Exception as e:           # noqa: BLE001
                    events.append(("restop_failed", leg, e))
    book["size"] = sizes
    for leg in book["legs"]:
        try:
            _clean(ad, symbol, leg)
        except Exception as e:                   # noqa: BLE001
            events.append(("cancel_failed", leg, e))
    # позиции стороны нет и ордеров не осталось — забываем эти ноги (пока позиция есть, закрытые помним: по ним видно, что нога уже вышла)
    book["legs"] = [leg for leg in book["legs"] if not (leg["done"] and not leg["takes"] and not leg["stop"] and sizes.get(leg["side"], 0) <= 0)]
    return events
