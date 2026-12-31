"""TradFi: вход лимиткой в живой части — сообщения в Telegram (ордер, исполнение, срок, отмена обратным сигналом) и автоторговля на бирже (лимитный ордер, защита после исполнения,
снятие ордера). Данные растут по ходу теста, как в test_tradfi_notify; биржа подменена записывающим адаптером с лимитными ордерами.

Цена: 100 до сигнала (снимок 4 — минута 120, свеча входа 119, цена сигнала 100). Лимитка на откат 0.5 % — уровень 99.5, по ходу цены — 100.5."""
import pytest

from app.tradfi import autotrade, messages, signals
from app.trading import DryRunAdapter, ExchangeError
from test_tradfi_api import MINUTES, S0, SNAP
from test_tradfi_autotrade import AutoWorld, FakeExchange, start

LIMIT = {"limitPct": "0.5", "limitTtl": "4"}
BREAKOUT = {"limitPct": "0.5", "limitTtl": "4", "limitDir": "breakout"}
XAU = "XAU/USDT:USDT"


class LimitExchange(FakeExchange):
    """FakeExchange с лимитными ордерами: ордер стоит, пока тест не исполнит его (fill) или не отменят."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.orders, self.cancel_broken = {}, False

    def place_limit_entry(self, symbol, side, notional, price, leverage=1.0):
        self._maybe_fail("limit")
        oid = f"o{len(self.orders) + 1}"
        self.calls.append(("limit", symbol, side, notional, leverage, price))
        self.orders[oid] = {"symbol": symbol, "side": side, "price": price, "amount": notional / price, "filled": 0.0, "status": "open", "leverage": leverage, "notional": notional}
        return {"status": "sent", "order_id": oid, "symbol": symbol, "side": side, "amount": notional / price, "price": price, "notional": notional, "leverage": leverage}

    def order_state(self, order_id, symbol):
        self._maybe_fail("state")
        o = self.orders[order_id]
        return {"status": o["status"], "filled": o["filled"], "amount": o["amount"], "avg": o["price"] if o["filled"] else None}

    def cancel_order_id(self, order_id, symbol):
        if self.cancel_broken:
            raise ExchangeError("сеть недоступна")
        self._maybe_fail("cancel")
        self.calls.append(("cancel", order_id))
        if self.orders[order_id]["status"] == "open":
            self.orders[order_id]["status"] = "canceled"
        return {"status": "sent", "order_id": order_id}

    def protect(self, symbol, side, amount, stop=None, takes=None):
        self._maybe_fail("protect")
        self.calls.append(("protect", symbol, side, amount, stop, takes))
        return {"status": "sent", "orders": []}

    def open_orders(self):
        return [{"symbol": o["symbol"], "side": "buy" if o["side"] == "long" else "sell", "type": "limit", "amount": o["amount"], "price": o["price"], "trigger": None, "reduce_only": False, "ts": None}
                for o in self.orders.values() if o["status"] == "open"]

    def fill(self, order_id, part=1.0):
        o = self.orders[order_id]
        o["filled"] = o["amount"] * part
        if part >= 1:
            o["status"] = "filled"
        self.held.append({"symbol": o["symbol"], "side": o["side"], "size": o["filled"], "entry": o["price"], "notional": o["notional"] * part, "margin": o["notional"] * part / o["leverage"],
                          "leverage": o["leverage"]})


def path(world, *ranges):
    """Цены закрытия по минутам: 100, а в ranges [(с, по, цена)] — свои."""
    closes = [100.0] * MINUTES
    for lo, hi, price in ranges:
        closes[lo:hi] = [price] * (hi - lo)
    world.closes = closes


@pytest.fixture()
def lw(tmp_path, monkeypatch):
    return AutoWorld(tmp_path, monkeypatch, exchanges={"bybit": LimitExchange("bybit")})


def mine(lw):
    return [t for t in lw.api.texts if t.startswith("🤖")]


def tg(lw):
    return [t for t in lw.api.texts if not t.startswith("🤖")]


def rec(lw, ex="bybit"):
    return lw.trades()[0]["ex"][ex]


# ---------- Telegram: сигнал-ордер, исполнение, итог ----------
def test_signal_is_an_order_then_filled_then_the_take_comes_from_the_fill_price(lw):
    path(lw, (130, 140, 99.4), (140, MINUTES, 100.6))
    lw.subscribe(tradfi=LIMIT)
    lw.notifier.run_once()
    lw.api.sent.clear()
    lw.feed(121, 4)
    lw.notifier.run_once()
    text = tg(lw)[0]
    assert "вход лимиткой" in text and "<b>Лимитка:</b> <code>99.500</code>" in text and "0,5 % ниже цены сигнала <code>100.00</code>, на откат" in text
    assert "Ждёт исполнения до" in text and "Тейк:</b> <code>100.50</code>" in text and "позиции не будет" in text      # тейк и стоп отсчитаны от уровня ордера
    position = lw.state()["positions"][0]
    assert position["order"] == "pending" and position["limit"]["level"] == pytest.approx(99.5) and position["limit"]["until"] == S0 + 120 * 60 + 4 * 3600
    lw.feed(131, 4)                                                                                    # свеча 130 дошла до 99.4: ордер исполнен по 99.5
    lw.notifier.run_once()
    filled = [t for t in tg(lw) if "ЛИМИТКА ИСПОЛНЕНА" in t]
    assert len(filled) == 1 and "Вход <code>99.500</code>" in filled[0] and "Стоп: <code>98.505</code>" in filled[0] and "Тейк: <code>100.50</code>" in filled[0]
    position = lw.state()["positions"][0]
    assert position["order"] == "filled" and position["entry"] == pytest.approx(99.5) and position["opened"] == S0 + 130 * 60
    lw.feed(141, 4)                                                                                    # тейк 1 % от цены исполнения: 100.495
    lw.notifier.run_once()
    result = [t for t in tg(lw) if "ТЕЙК" in t]
    assert len(result) == 1 and "Вход <code>99.500</code>" in result[0] and "100.50" in result[0]
    st = lw.state()
    assert st["closed"] == 1 and st["wins"] == 1 and st["positions"] == [] and st["pnl"] == pytest.approx(10.0 - 1.0, abs=0.5)


def test_an_unfilled_order_expires_and_is_not_counted_as_a_trade(lw):
    lw.subscribe(tradfi={"limitPct": "0.5", "limitTtl": "0.5"})                                        # срок — 30 минут: до минуты 150
    lw.notifier.run_once()
    lw.api.sent.clear()
    lw.feed(121, 4)
    lw.notifier.run_once()
    assert len(tg(lw)) == 1 and lw.state()["positions"]
    lw.feed(149, 4)
    lw.notifier.run_once()
    assert len(tg(lw)) == 1                                                                            # срок ещё не вышел
    lw.feed(151, 4)
    lw.notifier.run_once()
    assert "ЛИМИТКА НЕ ИСПОЛНИЛАСЬ" in tg(lw)[-1] and "не исполнился за 0,5 ч" in tg(lw)[-1] and "позиции не было" in tg(lw)[-1]
    st = lw.state()
    assert st["positions"] == [] and st["closed"] == 0 and st["wins"] == 0 and st["pnl"] == 0


def test_an_opposite_signal_cancels_a_pending_order_when_reverse_is_on(lw):
    lw.subscribe(tradfi={**LIMIT, "reverse": True})
    lw.notifier.run_once()
    lw.api.sent.clear()
    lw.feed(121, 4)
    lw.notifier.run_once()
    lw.feed(301, 10)                                                                                   # снимок 10: стрелка вниз (шорт) — лонговый ордер ещё стоит и снимается
    lw.notifier.run_once()
    assert any("ЛИМИТКА ОТМЕНЕНА" in t and "обратный сигнал" in t for t in tg(lw))
    assert [p["side"] for p in lw.state()["positions"]] == [-1] and lw.state()["closed"] == 0           # остался только свежий шорт-ордер


def test_without_reverse_the_orders_of_both_sides_wait_independently(lw):
    lw.subscribe(tradfi=LIMIT)
    lw.notifier.run_once()
    lw.feed(121, 4)
    lw.notifier.run_once()
    lw.feed(301, 10)
    lw.notifier.run_once()
    assert sorted(p["side"] for p in lw.state()["positions"]) == [-1, 1] and not any("ОТМЕНЕНА" in t for t in lw.api.texts)


def test_welcome_and_example_describe_the_limit_entry(lw):
    lw.subscribe(tradfi=LIMIT)
    lw.notifier.run_once()
    assert "Вход лимитным ордером на 0,5 % от цены сигнала (на откат), живёт 4 ч" in lw.api.texts[0]
    lw.api.sent.clear()
    lw.feed(121, 4)
    sent = lw.notifier.example(lw.user, 1)
    assert sent == 1 and "ПРИМЕР" in lw.api.texts[0] and "вход лимиткой" in lw.api.texts[0]


def test_old_positions_without_a_limit_are_followed_as_before(lw):
    lw.subscribe()
    lw.notifier.run_once()
    lw.api.sent.clear()
    lw.feed(121, 4)
    lw.notifier.run_once()
    position = lw.state()["positions"][0]
    assert "limit" not in position and "order" not in position and "лимит" not in tg(lw)[0].lower().replace("лимит позиций", "")
    assert signals.follow is not None


# ---------- автоторговля: лимитный ордер на бирже ----------
def test_a_limit_order_is_placed_at_the_calc_level_in_the_exchange_scale_and_protected_after_the_fill(lw):
    path(lw, (130, 140, 99.4), (140, MINUTES, 100.6))
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    kind, symbol, side, notional, leverage, price = ex.calls[0]
    assert (kind, symbol, side, notional, leverage) == ("limit", XAU, "long", pytest.approx(1000.0), 10)
    assert price == pytest.approx(99.5 * 100.2 / 100.0)                                                # уровень расчёта 99.5 в масштабе цены биржи (100.2 против 100.0 у расчёта)
    assert rec(lw)["status"] == "working" and rec(lw)["order_id"] == "o1" and ex.kinds() == ["limit"] and ex.held == []
    placed = mine(lw)[0]
    assert "вход лимиткой на откат" in placed and "Лимитка: <code>99.699</code>" in placed and "стоп и тейки встанут после исполнения" in placed
    lw.feed(131, 4)                                                                                    # расчёт исполнил ордер, а на бирже он ещё стоит — ждём биржу
    lw.notifier.run_once()
    assert rec(lw)["status"] == "working" and ex.kinds() == ["limit"]
    ex.fill("o1")
    lw.notifier.run_once()
    assert ex.kinds() == ["limit", "protect"]
    _, _, _, size, stop, takes = ex.calls[1]
    assert stop == pytest.approx(price * 0.99) and takes == [(pytest.approx(price * 1.01), 100.0)]     # стоп и тейки — от реальной цены исполнения
    assert rec(lw)["status"] == "open" and rec(lw)["entry"] == pytest.approx(price) and rec(lw)["entry_ref"] == pytest.approx(price)
    assert any("ЛИМИТКА ИСПОЛНЕНА" in t and "Стоп: <code>98.702</code>" in t for t in mine(lw))
    log = lw.db.list_auto_log(lw.user["id"], 10)
    assert [e["kind"] for e in log][:2] == ["protect", "limit_entry"] and log[1]["details"]["level"] == pytest.approx(price)


def test_breakeven_and_close_work_after_a_limit_fill(lw):
    exits = {"long": {"takeCount": "2", "take": "0.5", "take2": "1.5", "stop": "1", "breakeven": True, "shares": {"1": ["100"], "2": ["50", "50"], "3": ["40", "30", "30"]}},
             "short": {"takeCount": "1", "take": "1", "take2": "2", "take3": "3", "stop": "1", "breakeven": False, "shares": {"1": ["100"], "2": ["50", "50"], "3": ["40", "30", "30"]}}}
    path(lw, (130, 135, 99.4), (135, MINUTES, 100.2))
    start(lw, tradfi={**LIMIT, "exits": exits})
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    lw.feed(131, 4)
    lw.notifier.run_once()
    ex.fill("o1")
    lw.notifier.run_once()
    assert ex.kinds() == ["limit", "protect"]
    lw.feed(140, 4)                                                                                    # тейк 1 (0.5 % от 99.5 = 99.9975) пройден: стоп в безубыток на цену исполнения
    lw.notifier.run_once()
    assert ex.kinds()[:3] == ["limit", "protect", "stop"] and ex.calls[2][3] == pytest.approx(rec(lw)["entry"])


def test_an_order_not_filled_by_the_deadline_is_cancelled_on_the_exchange(lw):
    start(lw, tradfi={"limitPct": "0.5", "limitTtl": "0.5"})
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    assert ex.kinds() == ["limit"]
    lw.feed(151, 4)
    lw.notifier.run_once()
    assert ex.kinds() == ["limit", "cancel"] and lw.trades() == []                                     # сделка закончена, из списка живых убрана
    assert any("Лимитный ордер" in t and "снят" in t and "Позиции нет" in t for t in mine(lw))
    assert [e["kind"] for e in lw.db.list_auto_log(lw.user["id"], 10)][:1] == ["cancel_entry"]


def test_the_exchange_deadline_cancels_even_when_the_calculation_has_no_news(lw):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    t = lw.trades()[0]
    t["ex"]["bybit"]["expires"] = lw.clock_value + 60                                                  # срок биржевого ордера короче расчётного
    st = lw.state()
    st["trades"] = [t]
    lw.db.save_tradfi_state(1, st)
    lw.clock_value += 120
    lw.notifier.run_once()
    assert ex.kinds() == ["limit", "cancel"] and any("не исполнилась за срок жизни ордера" in t for t in mine(lw))


def test_an_opposite_signal_cancels_the_exchange_order(lw):
    start(lw, tradfi={**LIMIT, "reverse": True})
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    lw.feed(301, 10)
    lw.notifier.run_once()
    assert ex.kinds()[:2] == ["limit", "cancel"] and any("пришёл обратный сигнал" in t for t in mine(lw))


def test_a_partially_filled_order_is_protected_when_it_has_to_be_cancelled(lw):
    start(lw, tradfi={"limitPct": "0.5", "limitTtl": "0.5"})
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    ex.fill("o1", 0.5)
    ex.orders["o1"]["status"] = "open"
    lw.feed(151, 4)
    lw.notifier.run_once()
    assert ex.kinds() == ["limit", "cancel", "protect"] and rec(lw)["status"] == "open"
    assert ex.calls[2][3] == pytest.approx(ex.orders["o1"]["amount"] * 0.5) and any("Исполнено частично" in t for t in mine(lw))


def test_turning_the_exchange_off_cancels_its_working_order(lw):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    lw.db.set_tradfi_auto(lw.user["id"], 1, "bybit", open=False)
    lw.notifier.run_once()
    assert lw.fakes["bybit"].kinds() == ["limit", "cancel"] and any("автоторговля на этой бирже выключена" in t for t in mine(lw))


def test_a_vanished_order_without_a_position_ends_the_entry(lw):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    ex.orders["o1"]["status"] = "canceled"                                                             # биржа сообщила об отмене, позиции нет
    lw.notifier.run_once()
    assert ex.kinds() == ["limit"] and lw.trades() == [] and any("ордера на бирже больше нет" in t for t in mine(lw))


@pytest.mark.parametrize("status", ["filled", "unknown"])
def test_a_filled_order_waits_for_the_position_to_show_up(lw, status):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    ex.fill("o1")
    ex.orders["o1"]["status"] = status
    late, ex.held = ex.held, []                                                                        # ордер уже ушёл из активных, а позиция в ответах ещё не появилась
    lw.notifier.run_once()
    assert rec(lw)["status"] == "working" and ex.kinds() == ["limit"] and not any("вход не состоялся" in t for t in mine(lw))
    ex.held = late
    lw.notifier.run_once()
    assert ex.kinds() == ["limit", "protect"] and rec(lw)["status"] == "open"


def test_a_filled_order_whose_position_never_shows_up_ends_with_an_alarm(lw):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    ex.orders["o1"]["status"] = "filled"
    lw.notifier.run_once()
    assert rec(lw)["status"] == "working"
    lw.clock_value += autotrade.GONE_WAIT + 1
    lw.notifier.run_once()
    assert ex.kinds() == ["limit"] and any("Стоп и тейки НЕ поставлены" in t for t in mine(lw))


def test_an_order_that_vanished_without_a_trace_is_watched_until_the_position_appears(lw):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    ex.orders["o1"]["status"] = "unknown"
    lw.notifier.run_once()
    lw.clock_value += autotrade.GONE_WAIT + 1
    lw.notifier.run_once()
    lw.notifier.run_once()
    assert rec(lw)["status"] == "working" and sum("Продолжаю следить" in t for t in mine(lw)) == 1
    ex.fill("o1")
    ex.orders["o1"]["status"] = "unknown"
    lw.notifier.run_once()
    assert ex.kinds() == ["limit", "protect"] and rec(lw)["status"] == "open"


def test_a_filled_order_whose_status_is_unknown_is_taken_by_the_position(lw):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    ex.fill("o1")
    ex.orders["o1"]["status"] = "unknown"
    lw.notifier.run_once()
    assert ex.kinds() == ["limit", "protect"] and rec(lw)["status"] == "open"


def test_a_failed_protection_after_the_fill_is_retried_on_the_next_pass(lw):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    ex.fill("o1")
    ex.fail["protect"] = "биржа отвергла стоп"
    lw.notifier.run_once()
    assert rec(lw)["status"] == "working" and rec(lw)["protect_tries"] == 1 and ex.kinds() == ["limit"]
    assert sum("пока НЕ встали" in t and "биржа отвергла стоп" in t for t in mine(lw)) == 1
    lw.notifier.run_once()                                                                             # со второй попытки защита встала
    assert rec(lw)["status"] == "open" and ex.kinds() == ["limit", "protect"] and any("ЛИМИТКА ИСПОЛНЕНА" in t for t in mine(lw))


def test_a_position_that_cannot_be_protected_is_reported_as_unprotected_after_the_last_try(lw):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    ex.fill("o1")
    for _ in range(autotrade.PROTECT_TRIES):
        ex.fail["protect"] = "биржа отвергла стоп"
        lw.notifier.run_once()
    assert lw.trades() == [] and ex.kinds() == ["limit"]
    last = mine(lw)[-1]
    assert "стоп и тейки НЕ встали" in last and "БЕЗ защиты" in last and "поставьте стоп вручную" in last
    assert sum("пока НЕ встали" in t for t in mine(lw)) == 1                                           # промежуточное предупреждение одно


def test_a_refused_limit_order_is_reported_and_not_repeated(lw):
    start(lw, tradfi=LIMIT)
    lw.fakes["bybit"].fail["limit"] = "объём меньше минимального"
    lw.feed(121, 4)
    lw.notifier.run_once()
    assert lw.trades() == [] and any("Вход не выполнен" in t and "объём меньше минимального" in t for t in mine(lw))
    lw.notifier.run_once()
    assert lw.fakes["bybit"].kinds() == [] and len(mine(lw)) == 1


def test_a_breakout_entry_waits_for_the_price_and_then_enters_at_market(lw):
    path(lw, (130, MINUTES, 100.6))
    start(lw, tradfi=BREAKOUT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    assert ex.calls == [] and rec(lw)["status"] == "working" and rec(lw)["order_id"] is None and rec(lw)["level"] == pytest.approx(100.5 * 100.2 / 100.0)
    assert any("Жду цену" in t and "войду по рынку" in t for t in mine(lw))
    lw.notifier.run_once()
    assert ex.calls == []                                                                              # цена 100.2 ниже уровня 100.70
    ex.price = 100.8
    lw.notifier.run_once()
    assert ex.kinds() == ["open"] and rec(lw)["status"] == "open"
    _, _, _, notional, _, stop, takes = ex.calls[0]
    assert stop == pytest.approx(100.8 * 0.99) and takes == [(pytest.approx(100.8 * 1.01), 100.0)]     # стоп и тейки — от цены входа
    assert any("ЛИМИТКА ИСПОЛНЕНА" in t and "Цена дошла до уровня" in t for t in mine(lw))


def test_without_a_connected_account_the_limit_entry_is_simulated_from_the_calculation(tmp_path, monkeypatch):
    aw = AutoWorld(tmp_path, monkeypatch, exchanges={})
    path(aw, (130, 140, 99.4), (140, MINUTES, 100.6))
    start(aw, tradfi=LIMIT)
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert aw.trades()[0]["ex"]["bybit"]["status"] == "working" and aw.trades()[0]["ex"]["bybit"]["dry"] is True
    assert any("симуляция: ордер не отправлялся" in t for t in mine(aw))
    aw.feed(131, 4)
    aw.notifier.run_once()
    r = aw.trades()[0]["ex"]["bybit"]
    assert r["status"] == "open" and r["dry"] is True and r["entry"] == pytest.approx(99.5)
    assert any("ЛИМИТКА ИСПОЛНЕНА" in t and "симуляция" in t for t in mine(aw))


def test_a_simulated_order_expires_with_the_calculation(tmp_path, monkeypatch):
    aw = AutoWorld(tmp_path, monkeypatch, exchanges={})
    start(aw, tradfi={"limitPct": "0.5", "limitTtl": "0.5"})
    aw.feed(121, 4)
    aw.notifier.run_once()
    aw.feed(151, 4)
    aw.notifier.run_once()
    assert aw.trades() == [] and any("Лимитный ордер" in t and "(симуляция)" in t and "Позиции нет" in t for t in mine(aw))


def test_removing_a_config_with_a_working_order_needs_confirmation_and_cancels_the_order(lw):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    why = lw.notifier.removal_blocker(lw.user, 1)
    assert "стоят лимитные ордера" in why and "Bybit" in why and "не будет снят по сроку" in why
    assert lw.notifier.drop_orders(lw.user, 1) == 1
    assert lw.fakes["bybit"].kinds() == ["limit", "cancel"] and any("конфиг удалён" in t for t in lw.api.texts)


def test_a_cancel_that_fails_is_repeated_and_warned_about_once(lw):
    start(lw, tradfi={"limitPct": "0.5", "limitTtl": "0.5"})
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    ex.cancel_broken = True
    lw.feed(151, 4)
    lw.notifier.run_once()
    assert rec(lw)["status"] == "working" and sum("снять не удалось" in t for t in mine(lw)) == 1
    assert rec(lw)["cancel_tries"] >= 2 and ex.kinds() == ["limit"]                                   # расчёт и опрос биржи пробуют снять оба, но предупреждение одно
    ex.cancel_broken = False
    lw.notifier.run_once()                                                                             # связь вернулась — ордер снят
    assert ex.kinds() == ["limit", "cancel"] and lw.trades() == [] and sum("снять не удалось" in t for t in mine(lw)) == 1
    assert any("Лимитный ордер" in t and "снят" in t for t in mine(lw))


def test_an_interrupted_placement_is_not_repeated(lw):
    start(lw, tradfi=LIMIT)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    st = lw.state()
    st["trades"][0]["ex"]["bybit"]["status"] = "opening"                                               # процесс упал между решением и ответом биржи
    lw.db.save_tradfi_state(1, st)
    lw.notifier.run_once()
    assert ex.kinds() == ["limit"] and lw.trades() == []
    assert any("постановка лимитного входа прервалась" in t and "проверьте открытые ордера" in t for t in mine(lw))


def test_market_trades_are_unchanged_by_the_new_code(lw):
    start(lw)
    lw.feed(121, 4)
    lw.notifier.run_once()
    ex = lw.fakes["bybit"]
    assert ex.kinds() == ["open"] and rec(lw)["status"] == "open" and lw.trades()[0]["limit"] is None


def crafted(i, lw, **kw):
    """Сделка автоторговли с лимитным входом, как её создаёт расчёт (для случаев, когда сигналов за проход несколько)."""
    t = {"id": f"x{i}", "instrument": "gold", "name": "золото", "side": "long", "time": lw.clock_value, "entry": 100.0, "stop_pct": 1.0, "liq_pct": 9.0, "takes": [{"pct": 1.0, "share": 1.0}],
         "breakeven": False, "margin": 100.0, "size": 1000.0, "share": 10, "leverage": 10, "max_leverage": 25, "calc_price": 100.0, "closed_at": None,
         "limit": {"level": 99.5, "ref": 100.0, "dir": "pullback", "pct": 0.5, "ttl": 4, "until": lw.clock_value + 4 * 3600},
         "ex": {"bybit": {"status": "pending", "tries": 0, "cfg": {"base": "config", "trade_pct": None, "leverage": None}}}}
    t.update(kw)
    return t


def step(lw, trades):
    trader = autotrade.AutoTrader(lw.db, lambda uid, ex: lw.fakes[ex], clock=lambda: lw.clock_value)
    said = []
    st = {"trades": trades}
    trader.step(lw.db.tradfi_subs(lw.user["id"])[0], st, [], 100.0, "xyz:GOLD", said.append)
    return said


def test_a_second_signal_of_the_same_config_does_not_add_a_second_limit_order_on_the_same_ticker(lw):
    start(lw, tradfi={**LIMIT, "maxLong": "3"})                                                        # по расчёту позиций может быть до трёх, на бирже по тикеру — одна
    ex = lw.fakes["bybit"]
    first, second = crafted(1, lw), crafted(2, lw)
    said = step(lw, [first, second])
    assert ex.kinds() == ["limit"] and first["ex"]["bybit"]["status"] == "working" and second["ex"]["bybit"]["status"] == "skipped"
    assert any("уже ждёт ордер" in t and "повторный вход пропущен" in t for t in said)
    ex.fill("o1")                                                                                      # исполнился единственный ордер: защита ставится один раз
    step(lw, [first, second])
    assert ex.kinds() == ["limit", "protect"] and first["ex"]["bybit"]["status"] == "open"


def test_a_foreign_entry_order_on_the_ticker_blocks_the_limit_entry_but_a_stop_or_take_does_not(lw):
    start(lw, tradfi=LIMIT)
    ex = lw.fakes["bybit"]
    ex.place_limit_entry("XAU/USDT:USDT", "short", 500.0, 105.0, 3)                                    # ордер на вход, поставленный не этим конфигом (другим конфигом или вручную)
    ex.calls.clear()
    t = crafted(1, lw)
    said = step(lw, [t])
    assert ex.calls == [] and t["ex"]["bybit"]["status"] == "skipped" and any("на бирже уже стоит ордер на вход по XAU" in x for x in said)
    ex.orders["o1"]["status"] = "canceled"                                                             # ордера нет — вход проходит
    t2 = crafted(2, lw)
    step(lw, [t2])
    assert ex.kinds() == ["limit"] and t2["ex"]["bybit"]["status"] == "working"


def test_a_failing_orders_request_delays_the_limit_entry_instead_of_placing_blind(lw):
    start(lw, tradfi=LIMIT)
    ex = lw.fakes["bybit"]
    ex.open_orders = lambda: (_ for _ in ()).throw(ExchangeError("биржа не отвечает"))
    t = crafted(1, lw)
    step(lw, [t])
    assert ex.calls == [] and t["ex"]["bybit"]["status"] == "pending" and t["ex"]["bybit"]["tries"] == 1
