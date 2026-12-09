"""Автоторговля TradFi: несколько позиций по одному тикеру («Позиций по тикеру»). У каждой позиции свой объём, свои ордера стопа и тейков и свой остаток; бот не трогает ничего сверх этого —
чужие позиции и ордера по тикеру, ручные сделки. Биржа подменена фейком с нетто-позицией и отдельными ордерами, которые тест исполняет по одному."""
import pytest

from app.tradfi import autotrade
from app.trading import ExchangeError
from test_tradfi_autotrade import AutoWorld, FakeExchange
from test_tradfi_limit_live import LimitExchange

XAU = "XAU/USDT:USDT"
WHOLE_POSITION_CALLS = {"close", "stop", "clear"}                      # действия над всей позицией / всеми ордерами тикера: в этом режиме их быть не должно


class StackExchange(LimitExchange):
    """Нетто-позиция по тикеру и отдельные reduce-only ордера (стоп, тейки) у каждого входа; id ордеров — s1, s2…"""
    stackable = True

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.live, self.n, self.hide, self.cancel_ids_broken = {}, 0, False, False
        self.max_tp = None                                               # лимит TAKE_PROFIT-ордеров на рынок (None — биржа без лимита, как Bybit / HL)

    def _id(self):
        self.n += 1
        return f"s{self.n}"

    def pos(self, side="long"):
        return next((p for p in self.held if p["symbol"] == XAU and p["side"] == side), None)

    def _add(self, symbol, side, amount, notional, leverage):
        px = self.price + self.slip
        p = self.pos(side)
        if p:
            p["entry"] = (p["entry"] * p["size"] + px * amount) / (p["size"] + amount)
            p["size"] += amount
        else:
            self.held.append({"symbol": symbol, "side": side, "size": amount, "entry": px, "notional": notional, "margin": notional / leverage, "leverage": leverage})

    def open_own(self, symbol, side, notional, leverage=1.0, stop=None, takes=None):
        self._maybe_fail("open")
        amount = notional / self.price
        self.calls.append(("open_own", symbol, side, notional, leverage, stop, takes))
        self._add(symbol, side, amount, notional, leverage)
        orders = []
        if stop:
            oid = self._id()
            self.live[oid] = {"kind": "stop", "amount": amount, "price": stop, "side": side}
            orders.append({"kind": "stop", "id": oid, "price": stop, "amount": amount})
        for price, share in takes or []:
            oid = self._id()
            self.live[oid] = {"kind": "take", "amount": amount * share / 100, "price": price, "side": side}
            orders.append({"kind": "take", "id": oid, "price": price, "share": share, "amount": amount * share / 100})
        return {"status": "sent", "price": self.price, "amount": amount, "notional": notional, "leverage": leverage, "margin": notional / leverage, "orders": orders}

    def takes_cap(self, symbol, takes_count):
        self._maybe_fail("takes_cap")
        now = sum(1 for o in self.live.values() if o["kind"] == "take")
        if self.max_tp is not None and now + takes_count > self.max_tp:
            return f"на бирже по XAU уже стоит {now} TAKE_PROFIT-ордеров, а этот вход добавит ещё {takes_count}: биржа разрешает не больше {self.max_tp} на рынок — позиция не открыта"
        return None

    def live_order_ids(self, symbol):
        self._maybe_fail("live")
        return set() if self.hide else set(self.live)

    def own_stop(self, symbol, side, amount, price):
        self._maybe_fail("own_stop")
        self.calls.append(("own_stop", symbol, side, amount, price))
        oid = self._id()
        self.live[oid] = {"kind": "stop", "amount": amount, "price": price, "side": side}
        return {"status": "sent", "id": oid, "amount": amount, "price": price}

    def cancel_ids(self, symbol, ids):
        if self.cancel_ids_broken:
            raise ExchangeError("биржа недоступна")
        self._maybe_fail("cancel_ids")
        self.calls.append(("cancel_ids", tuple(ids)))
        n = 0
        for i in ids:
            if self.live.pop(str(i), None) is not None:
                n += 1
        return n

    def close_amount(self, symbol, side, amount):
        self._maybe_fail("close_amount")
        self.calls.append(("close_amount", symbol, side, amount))
        p = self.pos(side)
        if p is None:
            return {"status": "skipped", "note": "позиции нет"}
        done = min(amount, p["size"])
        p["size"] -= done
        if p["size"] <= 1e-12:
            self.held.remove(p)
        return {"status": "sent", "closed": done}

    # --- действия «самой биржи»: исполнился тейк / сработал стоп ---
    def execute(self, oid):
        o = self.live.pop(oid)
        p = self.pos(o["side"])
        p["size"] = max(0.0, p["size"] - o["amount"])
        if p["size"] <= 1e-12:
            self.held.remove(p)

    def amounts(self):
        return sorted(round(o["amount"], 6) for o in self.live.values() if o["kind"] == "stop")


def sig(i, lw, **kw):
    """Сделка автоторговли с входом по рынку, как её создаёт расчёт: два тейка по 50 %, безубыток."""
    t = {"id": f"x{i}", "instrument": "gold", "name": "золото", "side": "long", "time": lw.clock_value, "entry": 100.0, "stop_pct": 1.0, "liq_pct": 9.0,
         "takes": [{"pct": 1.0, "share": 0.5}, {"pct": 2.0, "share": 0.5}], "breakeven": True, "margin": 100.0, "size": 1000.0, "share": 10, "leverage": 10, "max_leverage": 25,
         "calc_price": 100.0, "closed_at": None, "limit": None, "ex": {"bybit": {"status": "pending", "tries": 0, "cfg": {"base": "config", "trade_pct": None, "leverage": None}}}}
    t.update(kw)
    return t


class Run:
    """Проходы автоторговли по одной подписке; состояние (сделки) живёт между проходами, как в уведомителе."""

    def __init__(self, lw, stack=3, **auto):
        self.lw = lw
        lw.db.set_tradfi_auto(lw.user["id"], 1, "bybit", open=True, stack=stack, **auto)
        self.trader = autotrade.AutoTrader(lw.db, lambda uid, ex: lw.fakes[ex], clock=lambda: lw.clock_value)
        self.st, self.said, self.all = {"trades": []}, [], []

    def add(self, *ts):
        self.all.extend(ts)
        self.st["trades"].extend(ts)

    def step(self, news=(), price=100.0):
        sub = self.lw.db.tradfi_subs(self.lw.user["id"])[0]
        self.trader.step(sub, self.st, list(news), price, "xyz:GOLD", self.said.append)

    def rec(self, i):
        return self.all[i]["ex"]["bybit"]

    def texts(self, needle):
        return [t for t in self.said if needle in t]


def fills(t, *items, closed=False):
    return {"position": {"id": t["id"]}, "fills": list(items), "closed": closed}


TAKE1 = {"reason": "take", "take": 1, "share": 0.5, "price": 101.0}


@pytest.fixture()
def sw(tmp_path, monkeypatch):
    return AutoWorld(tmp_path, monkeypatch, exchanges={"bybit": StackExchange("bybit")})


def start(sw):
    sw.subscribe()
    sw.notifier.run_once()
    sw.api.sent.clear()


# ---------- вход: каждая позиция со своим объёмом и своими ордерами ----------
def test_each_signal_opens_its_own_position_with_its_own_orders(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    first, second = sig(1, sw), sig(2, sw)
    run.add(first)
    run.step()
    run.add(second)
    run.step()
    assert ex.kinds().count("open_own") == 2 and "open" not in ex.kinds()
    a, b = run.rec(0), run.rec(1)
    assert a["status"] == b["status"] == "open" and a["own"]["amount"] == pytest.approx(1000 / 100.2) == b["own"]["amount"]
    assert ex.pos()["size"] == pytest.approx(a["own"]["amount"] + b["own"]["amount"])                    # на бирже одна нетто-позиция, а в учёте бота — две свои
    ids = [o["id"] for r in (a, b) for o in [r["own"]["stop"], *r["own"]["takes"]]]
    assert len(ids) == len(set(ids)) == 6 and set(ids) == set(ex.live)                                  # у каждой свой стоп и свои два тейка
    assert [tk["amount"] for tk in a["own"]["takes"]] == [pytest.approx(a["own"]["amount"] / 2)] * 2
    assert a["own"]["stop"]["amount"] == pytest.approx(a["own"]["amount"])
    assert any("Позиция 1 из 3" in t for t in run.said) and any("Позиция 2 из 3" in t for t in run.said)
    assert not WHOLE_POSITION_CALLS & set(ex.kinds())


def test_the_entry_price_of_a_position_is_its_own_not_the_average_of_the_ticker(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    run.add(sig(1, sw))
    run.step()
    ex.price, ex.slip = 102.0, 0.0                                                                      # цена ушла: второй вход дороже, средняя по тикеру — между ними
    run.add(sig(2, sw))
    run.step()
    assert ex.pos()["entry"] == pytest.approx((100.2 * run.rec(0)["own"]["amount"] + 102.0 * run.rec(1)["own"]["amount"]) / (run.rec(0)["own"]["amount"] + run.rec(1)["own"]["amount"]))
    assert run.rec(0)["entry"] == pytest.approx(100.2) and run.rec(1)["entry"] == pytest.approx(102.0)  # безубыток каждой — от её цены, а не от средней


def test_the_limit_of_positions_per_ticker_is_enforced(sw):
    start(sw)
    run = Run(sw, stack=2)
    first, second, third = sig(1, sw), sig(2, sw), sig(3, sw)
    run.add(first, second)
    run.step()
    run.add(third)
    run.step()
    assert [run.all[i]["ex"]["bybit"]["status"] for i in range(3)] == ["open", "open", "skipped"]
    assert any("уже открыто 2 из 2 позиций" in t for t in run.said) and sw.fakes["bybit"].kinds().count("open_own") == 2


def test_by_default_one_position_as_before(sw):
    start(sw)
    run = Run(sw, stack=1)
    run.add(sig(1, sw), sig(2, sw))
    run.step()
    assert [run.rec(0)["status"], run.rec(1)["status"]] == ["open", "skipped"]
    ex = sw.fakes["bybit"]
    assert ex.kinds() == ["open"] and any("повторный вход пропущен" in t for t in run.said)           # обычный вход, без режима нескольких позиций


def test_an_exchange_that_cannot_keep_per_position_orders_stays_with_one_position(tmp_path, monkeypatch):
    w = AutoWorld(tmp_path, monkeypatch, exchanges={"bybit": FakeExchange("bybit")})                       # обычный фейк: stackable = False
    start(w)
    run = Run(w, stack=5)
    run.add(sig(1, w), sig(2, w))
    run.step()
    assert [run.rec(0)["status"], run.rec(1)["status"]] == ["open", "skipped"] and "own" not in run.rec(0)


def test_a_foreign_position_on_the_ticker_blocks_adding_but_the_opposite_one_is_never_touched(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.held.append({"symbol": XAU, "side": "long", "size": 5.0, "entry": 99.0, "notional": 495.0, "margin": 50.0, "leverage": 10})            # ручная позиция
    run = Run(sw)
    run.add(sig(1, sw))
    run.step()
    assert run.rec(0)["status"] == "skipped" and any("К чужой позиции не добавляю" in t for t in run.said) and ex.calls == []
    ex.held[:] = [{"symbol": XAU, "side": "short", "size": 2.0, "entry": 101.0, "notional": 202.0, "margin": 20.0, "leverage": 10}]
    run.add(sig(2, sw))
    run.step()
    assert run.rec(1)["status"] == "skipped" and any("встречная позиция" in t for t in run.said) and ex.calls == []


def test_a_manual_addition_to_our_position_is_not_adopted_as_ours(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    run.add(sig(1, sw))
    run.step()
    ex.pos()["size"] += 3.0                                                                              # владелец докупил руками
    run.add(sig(2, sw))
    run.step()
    assert run.rec(1)["status"] == "skipped" and any("К чужой позиции не добавляю" in t for t in run.said)


def test_the_exchange_not_returning_an_entry_amount_is_not_adopted(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    original = ex.open_own
    ex.open_own = lambda *a, **kw: {**original(*a, **kw), "amount": None}
    run.add(sig(1, sw))
    run.step()
    assert run.rec(0)["status"] == "unknown" and any("не сообщила его объём" in t for t in run.said)


def test_orders_that_are_not_visible_in_the_exchange_list_put_the_position_on_calc_tracking(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.hide = True                                                                                       # биржа не показывает ордера: сверять исполнение нечем
    run = Run(sw)
    t = sig(1, sw)
    run.add(t)
    run.step()
    assert run.rec(0)["own"]["blind"] and any("не видны в списке ордеров" in x for x in run.said)
    ex.live.clear()                                                                                      # пустой список не принимается за «стоп сработал»
    run.step()
    assert run.rec(0)["status"] == "open" and ex.kinds() == ["open_own"]
    run.step([fills(t, TAKE1)])                                                                          # остаток считается по тейкам расчёта
    assert run.rec(0)["own"]["remaining"] == pytest.approx(run.rec(0)["own"]["amount"] / 2)


# ---------- тейки, безубыток, закрытие: только своё ----------
def test_a_filled_take_shrinks_only_its_own_stop(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    run.add(sig(1, sw, breakeven=False), sig(2, sw, breakeven=False))              # без безубытка: стоп только садится на остаток, цена прежняя
    run.step()
    a, b = run.rec(0), run.rec(1)
    b_ids = {a["own"]["stop"]["id"] for _ in [0]} and {b["own"]["stop"]["id"], *[tk["id"] for tk in b["own"]["takes"]]}
    old_stop = a["own"]["stop"]["id"]
    ex.execute(a["own"]["takes"][0]["id"])                                                               # на бирже исполнился тейк 1 первой позиции
    run.step()
    half = a["own"]["amount"] / 2
    assert a["own"]["remaining"] == pytest.approx(half) and a["own"]["takes"][0]["done"] and not a["own"]["takes"][1]["done"]
    assert old_stop not in ex.live and a["own"]["stop"]["id"] in ex.live and a["own"]["stop"]["id"] != old_stop     # стоп пересажен: новый на остаток, старый снят
    assert ex.live[a["own"]["stop"]["id"]]["amount"] == pytest.approx(half) and ex.live[a["own"]["stop"]["id"]]["price"] == pytest.approx(100.2 * 0.99) and not a.get("be")
    assert b_ids <= set(ex.live) and b["own"]["remaining"] == pytest.approx(b["own"]["amount"])           # ордера второй позиции не тронуты
    assert ("cancel_ids", (old_stop,)) in ex.calls and not WHOLE_POSITION_CALLS & set(ex.kinds())
    n = len(ex.calls)
    run.step()
    assert len(ex.calls) == n                                                                            # без новых событий — никаких новых ордеров


def test_a_failed_stop_resize_is_retried_and_reported_once(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    run.add(sig(1, sw, breakeven=False))
    run.step()
    a = run.rec(0)
    ex.execute(a["own"]["takes"][0]["id"])
    ex.fail["own_stop"] = "биржа недоступна"
    run.step()
    assert a["own"]["stop"]["amount"] == pytest.approx(a["own"]["amount"]) and len(run.texts("не удалось поставить стоп на остаток")) == 1
    run.step()                                                                                           # следующий проход — получилось
    assert a["own"]["stop"]["amount"] == pytest.approx(a["own"]["amount"] / 2) and len(run.texts("не удалось поставить стоп на остаток")) == 1


def test_breakeven_moves_the_stop_of_that_position_to_its_own_entry_and_remaining(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    first, second = sig(1, sw), sig(2, sw)
    run.add(first)
    run.step()
    ex.price = 101.0
    run.add(second)
    run.step()
    a, b = run.rec(0), run.rec(1)
    b_stop = b["own"]["stop"]["id"]
    ex.execute(a["own"]["takes"][0]["id"])
    run.step([fills(first, TAKE1)])                                                                      # расчёт: тейк 1 исполнен -> безубыток
    assert a["be"] and a["own"]["stop"]["price"] == pytest.approx(100.2)                                  # на цену входа ЭТОЙ позиции, а не средней по тикеру
    assert ex.live[a["own"]["stop"]["id"]]["amount"] == pytest.approx(a["own"]["amount"] / 2)
    assert ex.live[b_stop]["price"] == pytest.approx(101.0 * 0.99) and not b.get("be")                    # стоп второй позиции остался на месте
    assert not WHOLE_POSITION_CALLS & set(ex.kinds()) and len(run.texts("Стоп перенесён в безубыток")) == 1


def test_breakeven_is_set_at_once_when_the_exchange_fills_take_one_without_waiting_for_the_candle(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    first = sig(1, sw)
    run.add(first)
    run.step()
    a = run.rec(0)
    ex.execute(a["own"]["takes"][0]["id"])                                                               # на бирже исполнился тейк 1; свечи расчёта с этим исполнением ещё нет
    n = len([c for c in ex.calls if c[0] == "own_stop"])
    run.step()
    stop = ex.live[a["own"]["stop"]["id"]]
    assert a["be"] and stop["price"] == pytest.approx(100.2) and stop["amount"] == pytest.approx(a["own"]["amount"] / 2)         # сразу на цену входа и на остаток
    assert len([c for c in ex.calls if c[0] == "own_stop"]) == n + 1 and len(run.texts("Стоп перенесён в безубыток")) == 1       # одним ордером, без промежуточной пересадки по старой цене
    m = len(ex.calls)
    run.step([fills(first, TAKE1)])                                                                      # потом приходит расчёт по свечам: ничего не повторяется
    run.step()
    assert len(ex.calls) == m and len(run.texts("Стоп перенесён в безубыток")) == 1


def test_without_breakeven_in_the_config_a_filled_take_only_shrinks_the_stop(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    run.add(sig(1, sw, breakeven=False))
    run.step()
    a = run.rec(0)
    ex.execute(a["own"]["takes"][0]["id"])
    run.step()
    stop = ex.live[a["own"]["stop"]["id"]]
    assert not a.get("be") and stop["price"] == pytest.approx(100.2 * 0.99) and stop["amount"] == pytest.approx(a["own"]["amount"] / 2) and not run.texts("безубыток")


def test_if_the_immediate_breakeven_fails_the_stop_still_follows_the_remainder_and_the_calculation_finishes_the_job(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    first = sig(1, sw)
    run.add(first)
    run.step()
    a = run.rec(0)
    ex.execute(a["own"]["takes"][0]["id"])
    ex.fail["own_stop"] = "биржа недоступна"                                                             # первая попытка (безубыток) не проходит
    run.step()
    stop = ex.live[a["own"]["stop"]["id"]]
    assert not a.get("be") and stop["price"] == pytest.approx(100.2 * 0.99) and stop["amount"] == pytest.approx(a["own"]["amount"] / 2)       # стоп хотя бы сел на остаток по старой цене
    run.step()
    assert not a.get("be")                                                                               # сверка с биржей безубыток не повторяет: он придёт по расчёту
    run.step([fills(first, TAKE1)])
    assert a["be"] and ex.live[a["own"]["stop"]["id"]]["price"] == pytest.approx(100.2) and len(run.texts("Стоп перенесён в безубыток")) == 1


def test_closing_by_reversal_closes_only_the_remainder_of_that_position(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    first, second = sig(1, sw), sig(2, sw)
    run.add(first, second)
    run.step()
    a, b = run.rec(0), run.rec(1)
    ex.execute(a["own"]["takes"][0]["id"])                                                               # половина первой позиции уже закрыта тейком
    b_ids = {b["own"]["stop"]["id"], *[tk["id"] for tk in b["own"]["takes"]]}
    size_before = ex.pos()["size"]
    run.step([fills(first, {"reason": "reverse", "take": None, "share": 1.0, "price": 99.0})])
    assert a["status"] == "closed" and b["status"] == "open"
    closes = [c for c in ex.calls if c[0] == "close_amount"]
    assert closes == [("close_amount", XAU, "long", pytest.approx(a["own"]["amount"] / 2))]               # ровно остаток первой позиции
    assert ex.pos()["size"] == pytest.approx(b["own"]["amount"]) and size_before - ex.pos()["size"] == pytest.approx(a["own"]["amount"] / 2)
    assert set(ex.live) == b_ids                                                                         # ордера первой сняты, второй — на месте
    assert not WHOLE_POSITION_CALLS & set(ex.kinds()) and any("обратный сигнал" in t for t in run.said)


def test_a_close_that_fails_is_retried_and_never_closes_twice(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    first = sig(1, sw)
    run.add(first, sig(2, sw))
    run.step()
    a, b = run.rec(0), run.rec(1)
    ex.cancel_ids_broken = True                                                                          # позиция закроется, а снять её ордера не получится
    run.step([fills(first, {"reason": "weekend", "take": None, "share": 1.0, "price": 99.0})])
    assert a["status"] == "closing" and a["own"]["closed"] and len(run.texts("снять не удалось")) == 1
    size = ex.pos()["size"]
    run.step()
    assert a["status"] == "closing" and len(run.texts("снять не удалось")) == 1                         # ещё не вышло: тревога одна
    ex.cancel_ids_broken = False
    run.step()
    assert a["status"] == "closed" and ex.pos()["size"] == size                                          # повтор только снял ордера: второго закрытия нет
    assert len([c for c in ex.calls if c[0] == "close_amount"]) == 1 and set(ex.live) == {b["own"]["stop"]["id"], *[tk["id"] for tk in b["own"]["takes"]]}


def test_a_stop_triggered_on_the_exchange_closes_the_record_and_removes_its_takes_only(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    run.add(sig(1, sw), sig(2, sw))
    run.step()
    a, b = run.rec(0), run.rec(1)
    ex.execute(a["own"]["stop"]["id"])                                                                   # стоп первой позиции сработал на бирже
    run.step()
    assert a["status"] == "closed" and b["status"] == "open"
    assert set(ex.live) == {b["own"]["stop"]["id"], *[tk["id"] for tk in b["own"]["takes"]]}              # тейки первой сняты: они закрыли бы вторую позицию
    assert any("стоп на бирже сработал" in t for t in run.said) and ex.pos()["size"] == pytest.approx(b["own"]["amount"])
    assert not WHOLE_POSITION_CALLS & set(ex.kinds())


def test_all_takes_filled_closes_the_record_and_removes_the_stop(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    run.add(sig(1, sw), sig(2, sw))
    run.step()
    a, b = run.rec(0), run.rec(1)
    for tk in a["own"]["takes"]:
        ex.execute(tk["id"])
    run.step()
    assert a["status"] == "closed" and b["status"] == "open" and a["own"]["stop"]["id"] not in ex.live
    assert not any("сработал" in t for t in run.said)                                                    # тихо: тейки — штатный исход


def test_a_read_failure_never_looks_like_a_vanished_stop(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    run.add(sig(1, sw))
    run.step()
    ex.fail["live"] = "сеть"
    run.step()
    assert run.rec(0)["status"] == "open" and ex.kinds() == ["open_own"]


def test_after_the_calc_closed_the_position_the_exchange_part_is_closed_by_market_after_the_grace(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    first = sig(1, sw)
    run.add(first, sig(2, sw))
    run.step()
    a, b = run.rec(0), run.rec(1)
    run.step([fills(first, {"reason": "stop", "take": None, "share": 1.0, "price": 99.0}, closed=True)])
    assert a["status"] == "open" and first["closed_at"] is not None                                       # на бирже стоп ещё не сработал — ждём
    sw.clock_value += autotrade.VERIFY_GRACE + 1
    run.step()
    assert a["status"] == "closed" and b["status"] == "open"
    assert [c for c in ex.calls if c[0] == "close_amount"] == [("close_amount", XAU, "long", pytest.approx(a["own"]["amount"]))]
    assert ex.pos()["size"] == pytest.approx(b["own"]["amount"]) and not WHOLE_POSITION_CALLS & set(ex.kinds())


def test_after_the_calc_closed_the_position_a_position_the_exchange_already_closed_is_just_finished(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    first = sig(1, sw)
    run.add(first, sig(2, sw))
    run.step()
    a = run.rec(0)
    ex.execute(a["own"]["stop"]["id"])
    run.step([fills(first, {"reason": "stop", "take": None, "share": 1.0, "price": 99.0}, closed=True)])
    sw.clock_value += autotrade.VERIFY_GRACE + 1
    run.step()
    assert a["status"] == "closed" and "close_amount" not in ex.kinds()                                    # закрывать нечего: стоп сработал сам


# ---------- прерванный вход, лимитка, «по ходу цены» ----------
def test_an_interrupted_entry_in_stack_mode_is_not_adopted(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.held.append({"symbol": XAU, "side": "long", "size": 9.98, "entry": 100.2, "notional": 1000.0, "margin": 100.0, "leverage": 10})
    run = Run(sw)
    t = sig(1, sw)
    t["ex"]["bybit"].update(status="opening", symbol=XAU, stack=3)
    run.add(t)
    run.step()
    assert run.rec(0)["status"] == "unknown" and any("не может определить, сколько на бирже куплено этим входом" in x for x in run.said)
    assert "own" not in run.rec(0) and ex.calls == []


def test_a_pullback_limit_entry_is_not_stacked(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw)
    limit = {"level": 99.5, "ref": 100.0, "dir": "pullback", "pct": 0.5, "ttl": 4, "until": sw.clock_value + 4 * 3600}
    first, second = sig(1, sw, limit=limit), sig(2, sw, limit=limit)
    run.add(first, second)
    run.step()
    assert ex.kinds() == ["limit"] and run.rec(0)["status"] == "working" and run.rec(1)["status"] == "skipped"       # одна ждущая лимитка по тикеру — как раньше
    assert "own" not in run.rec(0) and any("уже ждёт ордер" in t for t in run.said)


def test_a_breakout_entry_stacks_like_a_market_entry(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw, stack=2)
    limit = {"level": 100.5, "ref": 100.0, "dir": "breakout", "pct": 0.5, "ttl": 4, "until": sw.clock_value + 4 * 3600}
    run.add(sig(1, sw, limit=limit), sig(2, sw, limit=limit))
    run.step()
    assert [run.rec(0)["status"], run.rec(1)["status"]] == ["working", "working"]                         # ордеров на бирже нет — ждут цену
    ex.price = 101.0
    run.step()
    assert [run.rec(0)["status"], run.rec(1)["status"]] == ["open", "open"] and ex.kinds().count("open_own") == 2
    assert run.rec(0)["own"]["amount"] > 0 and run.rec(1)["own"]["stop"]["id"] in ex.live


# ---------- настройка ----------
def test_the_setting_is_stored_and_junk_in_the_database_means_one_position(sw):
    start(sw)
    assert sw.db.tradfi_auto(None)["bybit"]["stack"] == 1 and sw.db.tradfi_subs(sw.user["id"])[0]["auto"]["bybit"]["stack"] == 1
    sw.db.set_tradfi_auto(sw.user["id"], 1, "bybit", stack=4)
    assert sw.db.tradfi_subs(sw.user["id"])[0]["auto"]["bybit"]["stack"] == 4
    for junk in (0, -2, True, "3", 2.5 - 3):
        assert sw.db.tradfi_auto({"bybit": {"stack": junk}})["bybit"]["stack"] == 1, junk
    assert sw.db.tradfi_auto({"bybit": {"stack": 6.0}})["bybit"]["stack"] == 6


def test_the_cap_comes_from_the_environment(monkeypatch):
    assert autotrade.stack_cap() == 10
    monkeypatch.setenv("TRADFI_AUTO_MAX_STACK", "3")
    assert autotrade.stack_cap() == 3
    monkeypatch.setenv("TRADFI_AUTO_MAX_STACK", "много")
    assert autotrade.stack_cap() == 10
    monkeypatch.setenv("TRADFI_AUTO_MAX_STACK", "0")
    assert autotrade.stack_cap() == 1
    monkeypatch.setenv("TRADFI_AUTO_MAX_STACK", "100000")
    assert autotrade.stack_cap() == 100


def test_the_setting_is_above_the_cap_and_is_limited_by_it(sw, monkeypatch):
    start(sw)
    monkeypatch.setenv("TRADFI_AUTO_MAX_STACK", "2")
    run = Run(sw, stack=9)                                                                               # в базе 9, предел сервера 2
    run.add(sig(1, sw), sig(2, sw), sig(3, sw))
    run.step()
    assert [run.rec(i)["status"] for i in range(3)] == ["open", "open", "skipped"] and any("2 из 2" in t for t in run.said)


# ---------- галочка «игнорировать чужие позиции» ----------
MANUAL = {"symbol": XAU, "side": "long", "size": 5.0, "entry": 99.0, "notional": 495.0, "margin": 50.0, "leverage": 10}


def test_ignore_foreign_flag_opens_next_to_a_manual_position_and_never_touches_it(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.held.append(dict(MANUAL))                                                                         # ручная позиция владельца
    run = Run(sw, stack=1, foreign=True)
    run.add(sig(1, sw))
    run.step()
    a = run.rec(0)
    assert a["status"] == "open" and ex.kinds() == ["open_own"] and not WHOLE_POSITION_CALLS & set(ex.kinds())
    assert ex.pos()["size"] == pytest.approx(5.0 + a["own"]["amount"])
    assert a["entry"] == pytest.approx(100.2)                                                            # цена входа — своя, а не средняя с ручной позицией по 99
    assert any("не от бота" in t for t in run.said)                                                      # в сообщении о входе сказано, что чужая часть не ведётся и не трогается
    run.step([fills(run.all[0], {"reason": "reverse", "take": None, "share": 1.0, "price": 99.0})])     # закрытие по развороту: только своя доля
    assert a["status"] == "closed" and ex.pos()["size"] == pytest.approx(5.0) and ex.live == {}
    assert [c for c in ex.calls if c[0] == "close_amount"] == [("close_amount", XAU, "long", pytest.approx(a["own"]["amount"]))]


def test_ignore_foreign_flag_keeps_the_limit_of_bot_positions(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.held.append(dict(MANUAL))
    run = Run(sw, stack=1, foreign=True)
    run.add(sig(1, sw), sig(2, sw))
    run.step()
    assert [run.rec(0)["status"], run.rec(1)["status"]] == ["open", "skipped"] and any("уже открыто 1 из 1" in t for t in run.said)
    assert ex.kinds() == ["open_own"]


def test_ignore_foreign_flag_does_not_help_against_an_opposite_position(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.held.append({**MANUAL, "side": "short"})
    run = Run(sw, stack=1, foreign=True)
    run.add(sig(1, sw))
    run.step()
    assert run.rec(0)["status"] == "skipped" and any("встречная позиция" in t for t in run.said) and ex.calls == []


def test_without_the_flag_the_skip_says_where_to_turn_it_on(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.held.append(dict(MANUAL))
    for stack in (1, 3):                                                                                 # и обычный режим, и режим нескольких позиций
        run = Run(sw, stack=stack)
        run.add(sig(stack, sw))
        run.step()
        assert run.rec(0)["status"] == "skipped" and any("игнор. чужих поз." in t for t in run.said), stack
    assert ex.calls == []


def test_ignore_foreign_flag_on_an_exchange_without_per_position_orders_changes_nothing(tmp_path, monkeypatch):
    w = AutoWorld(tmp_path, monkeypatch, exchanges={"bybit": FakeExchange("bybit")})                       # stackable = False: свой объём и ордера вести нечем
    start(w)
    w.fakes["bybit"].held.append(dict(MANUAL))
    run = Run(w, stack=1, foreign=True)
    run.add(sig(1, w))
    run.step()
    assert run.rec(0)["status"] == "skipped" and w.fakes["bybit"].calls == []


def test_a_breakout_entry_also_enters_next_to_a_manual_position_with_the_flag(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.held.append(dict(MANUAL))
    run = Run(sw, stack=1, foreign=True)
    limit = {"level": 100.5, "ref": 100.0, "dir": "breakout", "pct": 0.5, "ttl": 4, "until": sw.clock_value + 4 * 3600}
    run.add(sig(1, sw, limit=limit))
    run.step()
    assert run.rec(0)["status"] == "working"
    ex.price = 101.0                                                                                     # цена дошла до уровня
    run.step()
    assert run.rec(0)["status"] == "open" and ex.kinds() == ["open_own"] and ex.pos()["size"] > 5.0


def test_the_flag_is_stored_and_junk_in_the_database_means_off(sw):
    start(sw)
    assert sw.db.tradfi_auto(None)["bybit"]["foreign"] is False
    sw.db.set_tradfi_auto(sw.user["id"], 1, "bybit", foreign=True)
    assert sw.db.tradfi_subs(sw.user["id"])[0]["auto"]["bybit"]["foreign"] is True
    for junk in (1, "true", "да", None, 0):
        assert sw.db.tradfi_auto({"bybit": {"foreign": junk}})["bybit"]["foreign"] is False, junk


# ---------- разворот: вход в новую сторону ждёт закрытия прежней позиции ----------
def test_the_opposite_entry_waits_while_the_previous_position_of_the_config_is_still_being_closed(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw, stack=1)
    first = sig(1, sw)
    run.add(first)
    run.step()
    assert run.rec(0)["status"] == "open"
    short = sig(2, sw, side="short", reverse=True)
    run.add(short)
    original = ex.close_market

    def failing(symbol, side, share=1.0):                                                                # и повтор в том же проходе тоже
        if ex.fail_close:
            raise ExchangeError("биржа не ответила")
        return original(symbol, side, share)
    ex.fail_close = True
    ex.close_market = failing
    run.step([fills(first, {"reason": "reverse", "take": None, "share": 1.0, "price": 99.0}, closed=True)])
    assert run.rec(0)["status"] == "closing" and run.rec(1)["status"] == "pending"                       # вход не отброшен как «встречная позиция»
    assert not any("встречная позиция" in t for t in run.said)
    ex.fail_close = False
    sw.clock_value += 20
    run.step()
    assert run.rec(0)["status"] == "closed" and run.rec(1)["status"] == "open" and ex.pos("short") is not None and ex.pos("long") is None


def test_an_opposite_position_of_another_config_still_skips_the_entry(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.held.append({**MANUAL, "side": "short"})
    run = Run(sw, stack=1)
    run.add(sig(1, sw, reverse=True))
    run.step()
    assert run.rec(0)["status"] == "skipped" and any("встречная позиция" in t for t in run.said)


# ---------- лимит биржи на число TAKE_PROFIT-ордеров на рынок (RISEx: 10) ----------
def test_the_entry_that_would_exceed_the_take_profit_limit_is_skipped_before_any_order(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.max_tp = 4
    run = Run(sw, stack=5)
    run.add(sig(1, sw), sig(2, sw), sig(3, sw))                                                          # у каждой по два тейка: 2 + 2 = 4, третья — уже 6
    run.step()
    assert [run.rec(i)["status"] for i in range(3)] == ["open", "open", "skipped"]
    assert ex.kinds().count("open_own") == 2 and sum(1 for o in ex.live.values() if o["kind"] == "take") == 4        # третий вход не отправлялся вовсе
    assert any("TAKE_PROFIT" in t and "не больше 4" in t for t in run.said) and "TAKE_PROFIT" in run.rec(2)["reason"]


def test_the_entry_goes_through_again_once_take_profits_are_freed(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    ex.max_tp = 2
    run = Run(sw, stack=5)
    first = sig(1, sw)
    run.add(first)
    run.step()
    run.add(sig(2, sw))
    run.step()
    assert run.rec(1)["status"] == "skipped"
    run.step([fills(first, {"reason": "reverse", "take": None, "share": 1.0, "price": 99.0}, closed=True)])      # первая позиция закрыта, её тейки сняты
    run.add(sig(3, sw))
    run.step()
    assert run.rec(0)["status"] == "closed" and run.rec(2)["status"] == "open"


def test_a_failed_read_of_the_take_profit_orders_postpones_the_entry(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw, stack=3)
    run.add(sig(1, sw))
    ex.fail["takes_cap"] = "биржа не ответила"
    run.step()
    assert run.rec(0)["status"] == "pending" and ex.calls == []                                          # ордера не читаются — вход не отправляется, повтор на следующем проходе
    sw.clock_value += 20
    run.step()
    assert run.rec(0)["status"] == "open"


def test_a_breakout_entry_over_the_take_profit_limit_is_dropped_when_the_price_arrives(sw):
    start(sw)
    ex = sw.fakes["bybit"]
    run = Run(sw, stack=3)
    limit = {"level": 100.5, "ref": 100.0, "dir": "breakout", "pct": 0.5, "ttl": 4, "until": sw.clock_value + 4 * 3600}
    run.add(sig(1, sw), sig(2, sw, limit=limit))
    run.step()                                                                                           # первая — по рынку, вторая ждёт цену
    assert run.rec(0)["status"] == "open" and run.rec(1)["status"] == "working"
    ex.max_tp = 2                                                                                        # к моменту, когда цена дошла до уровня, свободных тейков уже нет
    ex.price = 101.0
    run.step()
    assert run.rec(1)["status"] == "skipped" and ex.kinds().count("open_own") == 1 and any("TAKE_PROFIT" in t for t in run.said)


def test_a_limit_free_exchange_is_not_affected(sw):
    start(sw)
    run = Run(sw, stack=5)
    run.add(*[sig(i, sw) for i in range(1, 6)])
    run.step()
    assert [run.rec(i)["status"] for i in range(5)] == ["open"] * 5
