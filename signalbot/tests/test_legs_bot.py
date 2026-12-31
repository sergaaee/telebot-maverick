"""Пирамидинг на бирже: у каждого входа («ноги») свои стоп и тейки на свой объём — стоп одного не закрывает остальные (позиция по тикеру на бирже одна)."""
import pytest

from conftest import *  # noqa: F401,F403
from test_monitor_ui import _fresh_monitor_cache, _real_account, _signal_cycle, add_cfg, cb, fake_verify  # noqa: F401
from test_sl_hold import START, _report
from test_signalbot import CHAT, H, env  # noqa: F401

SYM = "BTC/USDT:USDT"
M = 60_000


class Exchange:
    """Имитация биржи: одна позиция на сторону, стопы (на объём; None — «на всю позицию») и тейки отдельными ордерами."""
    def __init__(self, monkeypatch, cls):
        self.orders, self.size, self.n = {}, {"long": 0.0, "short": 0.0}, 0
        self.opened, self.closed, self.closed_whole = [], [], []
        for name in ("positions", "open_market", "protect", "own_stop", "cancel_ids", "live_order_ids", "close_amount", "close_market", "set_stop", "clear_stops", "stop_prices"):
            monkeypatch.setattr(cls, name, (lambda fn: lambda adapter, *a, **k: fn(*a, **k))(getattr(self, name)))

    # -- ордера --
    def _order(self, kind, side, price, amount):
        self.n += 1
        oid = f"o{self.n}"
        self.orders[oid] = {"kind": kind, "side": side, "price": price, "amount": amount}
        return oid

    def stops(self, side="long"):
        return sorted((o["price"], o["amount"]) for o in self.orders.values() if o["kind"] == "stop" and o["side"] == side)

    def of(self, kind, side="long"):
        return [i for i, o in self.orders.items() if o["kind"] == kind and o["side"] == side]

    def _reduce(self, side, amount):
        self.size[side] = max(0.0, self.size[side] - amount)
        if self.size[side] <= 1e-9:
            self.size[side] = 0.0
            self.orders = {i: o for i, o in self.orders.items() if o["side"] != side}

    def fill(self, oid):
        """Ордер сработал на бирже."""
        o = self.orders.pop(oid)
        self._reduce(o["side"], self.size[o["side"]] if o["amount"] is None else o["amount"])

    # -- адаптер --
    def positions(self):
        return [{"symbol": SYM, "side": s, "size": v, "entry": 100.0} for s, v in self.size.items() if v > 0]

    def _protect(self, side, amount, stop, takes, own):
        placed = []
        if stop:
            placed.append({"kind": "stop", "id": self._order("stop", side, stop, amount if own else None), "price": stop, "amount": amount})
        for price, share in takes or []:
            part = amount * share / 100
            placed.append({"kind": "take", "id": self._order("take", side, price, part), "price": price, "share": share, "amount": part})
        return placed

    def open_market(self, sym, side, notional, lev=1.0, stop=None, takes=None, own=False):
        amount = notional / 1000
        self.opened.append({"side": side, "amount": amount, "own": own, "stop": stop})
        self.size[side] += amount
        return {"status": "sent", "amount": amount, "entry_order": f"e{len(self.opened)}", "orders": self._protect(side, amount, stop, takes, own)}

    def protect(self, sym, side, amount, stop=None, takes=None, own=False):
        return {"status": "sent", "orders": self._protect(side, amount, stop, takes, own)}

    def own_stop(self, sym, side, amount, price):
        return {"status": "sent", "id": self._order("stop", side, price, amount), "amount": amount, "price": price}

    def set_stop(self, sym, side, price):
        self.clear_stops(sym, side)
        self._order("stop", side, price, None)
        return {"status": "sent"}

    def clear_stops(self, sym, side):
        ids = self.of("stop", side)
        for i in ids:
            del self.orders[i]
        return len(ids)

    def stop_prices(self, sym, side):
        return [p for p, _ in self.stops(side)]

    def live_order_ids(self, sym):
        return set(self.orders)

    def cancel_ids(self, sym, ids):
        return sum(self.orders.pop(i, None) is not None for i in ids)

    def close_amount(self, sym, side, amount):
        take = min(amount, self.size[side])
        if take <= 0:
            return {"status": "skipped"}
        self.closed.append(take)
        self._reduce(side, take)
        return {"status": "sent", "closed": take}

    def close_market(self, sym, side, share=1.0):
        take = self.size[side] * share
        self.closed_whole.append(share)
        self._reduce(side, take)
        return {"status": "sent"}


def pyramid(env, fake_verify, monkeypatch, name="Пирамида", **extra):
    """Конфиг с доборами, автомод открывать + управлять; три входа: основной (2 BTC·, 20%) и два добора по 5% — как в расчёте."""
    from app import trading
    _real_account(env, fake_verify, monkeypatch, equity=1000.0, free=900.0)
    book = Exchange(monkeypatch, trading.HyperliquidAdapter)
    cid = add_cfg(env, name, **{"pyramid_enabled": True, "pyramid_max": 2, "pyramid_pct": 5, "pyramid_gap_h": 0, "be_after_tp1": False, **extra})
    for a in (f"ay:{cid}:o", f"ay:{cid}:m", f"ab:{cid}"):
        env.handle_update(cb(a))
    env.engine.price_fn = lambda sym: 1000.0
    _signal_cycle(env)
    _report(env, [(START + 3 * H // 2, 1.2, 2.0, 2.5)], 20)
    env.now["t"] = (START + 2 * H) / 1000
    env.cycle()
    assert len(book.opened) == 3 and all(o["own"] for o in book.opened)                                     # каждый вход — со своими ордерами на свой объём
    res = env.engine.evaluate(env.db.get_config(cid)["params"])
    return book, cid, res, [o["amount"] for o in book.opened]


def legs_of(res):
    return sorted((t for t in res["trades"] if t["reason"] == "OPEN"), key=lambda t: t["leg"])


def event(res, n, label="SL", **kw):
    t = legs_of(res)[n - 1]
    return {"ts": t["entry_ts"] + H, "label": label, "price": t["sl"], "share": 1.0, "side": "long", "leg": n, "entry": t["entry"], "entry_ts": t["entry_ts"], "closed": True, **kw}


def weak(env, minute, rid, price):
    env.engine.price_fn = lambda sym: price
    _report(env, [(START + minute * M, 1.0, 1.3, 1.0)], rid)
    env.now["t"] = (START + (minute + 5) * M) / 1000
    env.cycle()


def texts(env):
    return " ".join(env.tg.texts(CHAT))


# ---------- «стоп-лосс решает отчёт» (по маркету) ----------
def test_stop_decided_by_report_closes_only_the_leg_whose_stop_the_price_crossed(env, fake_verify, monkeypatch):
    book, cid, res, amounts = pyramid(env, fake_verify, monkeypatch, sl_market=True)
    one, two, three = legs_of(res)
    assert book.stops() == [] and len(book.of("take")) == 6 and one["sl"] < two["sl"] < three["sl"]
    weak(env, 130, 50, (two["sl"] + three["sl"]) / 2)                                                     # цена за стопом только последнего добора
    assert book.closed_whole == [] and book.closed == pytest.approx([amounts[2]])
    assert book.size["long"] == pytest.approx(amounts[0] + amounts[1]) and len(book.of("take")) == 4        # остальные входы и их тейки на месте
    assert "закрыл по рынку только объём добора 2" in texts(env)
    weak(env, 140, 51, (one["sl"] + two["sl"]) / 2)                                                        # следующий отчёт: цена ушла и за стоп первого добора
    assert book.closed == pytest.approx([amounts[2], amounts[1]]) and book.size["long"] == pytest.approx(amounts[0]) and len(book.of("take")) == 2
    env.cycle()
    assert len(book.closed) == 2 and book.closed_whole == []


def test_position_opened_before_the_update_is_split_by_the_journal(env, fake_verify, monkeypatch):
    book, cid, res, amounts = pyramid(env, fake_verify, monkeypatch, sl_market=True)
    env.db.set_meta(f"legs:{cid}:hyperliquid:BTC", "")                                                         # как после обновления: учёта по ногам нет
    one, two, three = legs_of(res)
    weak(env, 130, 50, (two["sl"] + three["sl"]) / 2)
    assert book.closed_whole == [] and book.closed == pytest.approx([amounts[2]]) and len(book.of("take")) == 4
    assert "восстановил по журналу входы открытой позиции" in texts(env)


# ---------- стопы на бирже ----------
def test_a_stop_triggered_on_the_exchange_closes_one_leg_and_removes_only_its_takes(env, fake_verify, monkeypatch):
    book, cid, res, amounts = pyramid(env, fake_verify, monkeypatch)
    assert [book.orders[i]["amount"] for i in book.of("stop")] == pytest.approx(amounts)                   # стопы — на объём входа, а не на всю позицию
    takes = book.of("take")
    first_stop = next(i for i, o in book.orders.items() if o["kind"] == "stop" and o["amount"] == amounts[0])
    book.fill(first_stop)
    env.cycle()
    assert book.size["long"] == pytest.approx(amounts[1] + amounts[2])
    assert book.of("take") == takes[2:] and [book.orders[i]["amount"] for i in book.of("stop")] == pytest.approx(amounts[1:])
    assert "сработал стоп основного входа" in texts(env) and book.closed == [] and book.closed_whole == []


def test_a_filled_take_shrinks_the_stop_of_its_leg_and_breakeven_moves_only_that_stop(env, fake_verify, monkeypatch):
    book, cid, res, amounts = pyramid(env, fake_verify, monkeypatch)
    one = legs_of(res)[0]
    level = book.orders[book.of("stop")[0]]["price"]
    stops = lambda: [(book.orders[i]["price"], book.orders[i]["amount"]) for i in book.of("stop")]         # noqa: E731 — в порядке постановки
    book.fill(book.of("take")[0])                                                                          # тейк 1 основного входа
    env.cycle()
    assert sorted(a for _, a in stops()) == pytest.approx(sorted([amounts[0] / 2, amounts[1], amounts[2]]))
    env._auto_fill(env.db.get_config(cid), res, event(res, 1, "TP1", share=0.5, closed=False, tp1_be=True))
    assert [p for p, _ in stops()] == pytest.approx([level, level, one["entry"]])                          # в безубыток переехал только стоп основного входа
    assert [a for _, a in stops()] == pytest.approx([amounts[1], amounts[2], amounts[0] / 2])


def test_a_stop_that_disappeared_without_reducing_the_position_is_not_a_fill(env, fake_verify, monkeypatch):
    book, cid, res, amounts = pyramid(env, fake_verify, monkeypatch)
    takes = book.of("take")
    del book.orders[next(i for i, o in book.orders.items() if o["kind"] == "stop")]                        # сняли руками
    env.cycle()
    assert book.of("take") == takes and "сработал стоп" not in texts(env)
    env.now["t"] += 600
    env.cycle()
    assert book.of("take") == takes and "пропал с биржи, а позиция не уменьшилась" in texts(env)
    assert book.size["long"] == pytest.approx(sum(amounts))


# ---------- закрытия по расчёту ----------
def test_calculated_stop_and_weekend_close_touch_only_their_leg(env, fake_verify, monkeypatch):
    book, cid, res, amounts = pyramid(env, fake_verify, monkeypatch, sl_hold_strong=True)
    res = {**res, "params": {**res["params"], "sl_hold_strong": True}}
    env._auto_fill(env.db.get_config(cid), res, event(res, 1))
    assert book.closed == pytest.approx([amounts[0]]) and book.closed_whole == []
    env._auto_fill(env.db.get_config(cid), res, event(res, 2, "WKND"))
    assert book.closed == pytest.approx(amounts[:2]) and book.size["long"] == pytest.approx(amounts[2]) and len(book.of("take")) == 2


def test_a_close_waits_while_the_leg_stop_is_gone_but_the_position_is_not_yet_reduced(env, fake_verify, monkeypatch):
    """Стоп ноги только что сработал, а биржа ещё показывает прежний объём: закрывать «остаток» нельзя — он уже закрыт стопом, и бот закрыл бы чужую часть."""
    book, cid, res, amounts = pyramid(env, fake_verify, monkeypatch)
    res = {**res, "params": {**res["params"], "sl_hold_strong": True}}
    first_stop = next(i for i, o in book.orders.items() if o["kind"] == "stop" and o["amount"] == amounts[0])
    del book.orders[first_stop]                                                                            # ордера уже нет, объём прежний
    env._auto_fill(env.db.get_config(cid), res, event(res, 1))
    assert book.closed == [] and book.closed_whole == []
    book.size["long"] -= amounts[0]                                                                        # биржа показала новый объём
    env.cycle()
    assert book.closed == [] and book.size["long"] == pytest.approx(amounts[1] + amounts[2]) and len(book.of("take")) == 4


def test_reverse_closes_the_position_and_forgets_its_legs(env, fake_verify, monkeypatch):
    book, cid, res, amounts = pyramid(env, fake_verify, monkeypatch)
    for n in (1, 2, 3):
        env._auto_fill(env.db.get_config(cid), res, event(res, n, "REV"))
    assert book.closed == pytest.approx(amounts) and book.size["long"] == 0 and book.orders == {}
    env.now["t"] += 600
    env.cycle()
    assert env.db.get_meta(f"legs:{cid}:hyperliquid:BTC", "") == ""


def test_a_fill_of_the_previous_position_does_not_touch_the_new_legs(env, fake_verify, monkeypatch):
    book, cid, res, amounts = pyramid(env, fake_verify, monkeypatch, sl_hold_strong=True)
    res = {**res, "params": {**res["params"], "sl_hold_strong": True}}
    env._auto_fill(env.db.get_config(cid), res, event(res, 1, ts=legs_of(res)[0]["signal_ts"] - H))        # стоп «первой ноги» прошлой позиции
    assert book.closed == [] and book.closed_whole == []
