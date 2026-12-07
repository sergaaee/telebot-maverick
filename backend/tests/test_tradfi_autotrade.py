"""Автоторговля по конфигам TradFi: вход по сигналу на биржах, стоп и тейки от цены биржи, безубыток, закрытие по развороту и после закрытия по расчёту, пропуски по понятным причинам,
восстановление после обрыва. Биржа подменена записывающим адаптером; данные растут по ходу теста (как в test_tradfi_notify)."""
import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.db import Database
from app.main import create_app
from app.tradfi.store import TradfiStore

from app.tradfi import autotrade, notify, tickers
from app.trading import DryRunAdapter, ExchangeAdapter, ExchangeError
from test_tradfi_api import S0, SNAP, exit_, params
from test_tradfi_api import make_client
from test_tradfi_notify import FakeApi, World


class FakeExchange(ExchangeAdapter):
    """Подставная биржа: помнит позиции и вызовы; price — цена контракта на ней (отличается от цены расчёта, как у настоящих бирж)."""
    real = True
    min_notional = 5.0

    def __init__(self, name="bybit", price=100.2, equity=1000.0, free=900.0):
        self.name, self.label = name, name
        self.price, self.equity, self.free = price, equity, free
        self.slip = 0.0                                                 # на сколько реальная цена исполнения отличается от цены тикера перед ордером
        self.calls, self.held, self.fail = [], [], {}

    def _maybe_fail(self, what):
        if what in self.fail:
            raise ExchangeError(self.fail.pop(what))

    def positions(self):
        self._maybe_fail("positions")
        return [dict(p) for p in self.held]

    def account(self):
        return {"equity": self.equity, "free": self.free, "used": 0.0}

    def last_price(self, symbol):
        self._maybe_fail("price")
        return self.price

    def open_market(self, symbol, side, notional, leverage=1.0, stop=None, takes=None):
        self._maybe_fail("open")
        self.calls.append(("open", symbol, side, notional, leverage, stop, takes))
        self.held.append({"symbol": symbol, "side": side, "size": notional / self.price, "entry": self.price + self.slip, "notional": notional, "margin": notional / leverage, "leverage": leverage})
        return {"status": "sent", "price": self.price, "amount": notional / self.price, "notional": notional, "leverage": leverage, "margin": notional / leverage, "orders": []}

    def set_stop(self, symbol, side, price):
        self._maybe_fail("stop")
        self.calls.append(("stop", symbol, side, price))
        return {"status": "sent", "stop": price}

    def close_market(self, symbol, side, share=1.0):
        self._maybe_fail("close")
        self.calls.append(("close", symbol, side, share))
        self.held = [p for p in self.held if not (p["symbol"] == symbol and p["side"] == side)]
        return {"status": "sent", "closed": 1.0}

    def clear_orders(self, symbol, side):
        self.calls.append(("clear", symbol, side))
        return 0

    def kinds(self):
        return [c[0] for c in self.calls]

    def check_symbol(self, symbol):
        return {"ok": symbol.startswith("XAU"), "symbol": symbol, "price": self.price, "max_leverage": 50, "note": ""}


class AutoWorld(World):
    def __init__(self, tmp_path, monkeypatch, exchanges=None):
        monkeypatch.setenv("TRADFI_AUTO_MAX_AGE_MIN", "20")
        monkeypatch.setenv("TRADFI_AUTO_MAX_BASIS_PCT", "0")             # в этих тестах цена фейковой биржи не следует за расчётом; проверка расхождения цен — в своих тестах ниже
        monkeypatch.delenv("TRADE_EXCHANGE", raising=False)
        super().__init__(tmp_path, monkeypatch)
        self.fakes = exchanges if exchanges is not None else {"bybit": FakeExchange("bybit")}
        trader = autotrade.AutoTrader(self.db, lambda uid, ex: self.fakes.get(ex) or DryRunAdapter(), clock=lambda: self.clock_value)
        self.notifier = self.make(auto=trader)

    def enable(self, ex="bybit", sub_id=1, **patch):
        return self.db.set_tradfi_auto(self.user["id"], sub_id, ex, open=True, **patch)

    def trades(self, sub_id=1):
        return self.state(sub_id).get("trades", [])


@pytest.fixture()
def aw(tmp_path, monkeypatch):
    return AutoWorld(tmp_path, monkeypatch)


def start(aw, **kw):
    """Подписка по умолчанию, welcome отправлен, автоторговля включена на Bybit."""
    aw.subscribe(**kw)
    aw.notifier.run_once()
    aw.api.sent.clear()
    aw.enable()


def test_an_entry_opens_a_position_with_levels_from_the_exchange_price(aw):
    start(aw)
    aw.feed(121, 4)                                                    # сигнал в минуте 120; тейк (+1 %) ещё не достигнут
    aw.notifier.run_once()
    ex = aw.fakes["bybit"]
    kind, symbol, side, notional, leverage, stop, takes = ex.calls[0]
    assert (kind, symbol, side) == ("open", "XAU/USDT:USDT", "long")
    assert (notional, leverage) == (pytest.approx(1000.0), 10)                       # 10 % от депозита 1000 $ с плечом 10 — как в расчёте
    assert stop == pytest.approx(100.2 * 0.99) and takes == [(pytest.approx(100.2 * 1.01), 100.0)]              # уровни от цены биржи (100,2), а не от цены расчёта (100)
    texts = aw.api.texts
    assert any(t.startswith("🤖 <b>Автоторговля · xyz:GOLD · Bybit</b>") and "ЛОНГ" in t and "открыт по рынку" in t and "<code>XAUUSDT</code>" in t for t in texts)
    trade = aw.trades()[0]
    assert trade["ex"]["bybit"]["status"] == "open" and trade["ex"]["bybit"]["entry"] == pytest.approx(100.2)
    log = aw.db.list_auto_log(aw.user["id"], 10)
    assert log[0]["kind"] == "open" and log[0]["status"] == "sent" and log[0]["details"]["config"] == "TradFi · золото"


def test_breakeven_moves_the_stop_to_the_exchange_entry_after_take_one(aw):
    exits = params()["tradfi"]["exits"]
    exits["long"] = exit_(0.5, 1, takeCount="2", take2="1.5", breakeven=True)
    start(aw, tradfi={"exits": exits})
    aw.feed(121, 4)
    aw.notifier.run_once()
    ex = aw.fakes["bybit"]
    assert ex.kinds() == ["open"]
    aw.feed(130, 4)                                                    # цена дошла до тейка 1: расчёт переносит стоп в безубыток
    aw.notifier.run_once()
    assert ex.calls[1] == ("stop", "XAU/USDT:USDT", "long", pytest.approx(100.2))
    assert any("Стоп перенесён в безубыток" in t for t in aw.api.texts)
    aw.feed(131, 4)
    aw.notifier.run_once()
    assert ex.kinds().count("stop") == 1                                  # второй раз стоп не переносится


def test_reversal_and_weekend_close_the_exchange_position(aw):
    start(aw, tradfi={"reverse": True, "exits": {"long": exit_(5, 5), "short": exit_(5, 5)}})
    aw.feed(121, 4)
    aw.notifier.run_once()
    ex = aw.fakes["bybit"]
    assert ex.kinds() == ["open"]
    aw.feed(310, 10)                                                   # снимок 10: стрелка вниз -> расчёт закрывает лонг по развороту и открывает шорт
    aw.notifier.run_once()
    assert ex.kinds() == ["open", "close", "clear", "open"]                  # закрытие встречной позиции всегда раньше входа в обратную сторону
    assert ex.calls[1] == ("close", "XAU/USDT:USDT", "long", 1.0) and ex.calls[3][2] == "short"
    assert any("закрыта по рынку" in t and "обратный сигнал" in t for t in aw.api.texts)


def test_a_position_closed_by_the_calculation_is_closed_on_the_exchange_after_a_grace_period(aw):
    start(aw)
    aw.feed(121, 4)
    aw.notifier.run_once()
    ex = aw.fakes["bybit"]
    aw.feed(130, 4)                                                    # расчёт: тейк 1 % достигнут, позиция закрыта; на «бирже» тейк не исполнился (в заглушке позиция осталась)
    aw.notifier.run_once()
    assert ex.kinds() == ["open"] and aw.trades()[0]["closed_at"] is not None
    aw.clock_value += autotrade.VERIFY_GRACE + 10
    aw.notifier.run_once()
    assert ex.kinds()[:2] == ["open", "close"] and ex.held == []
    assert any("расчёт закрыл позицию" in t for t in aw.api.texts) and aw.trades() == []


def test_a_position_the_exchange_already_closed_is_just_confirmed(aw):
    start(aw)
    aw.feed(121, 4)
    aw.notifier.run_once()
    ex = aw.fakes["bybit"]
    ex.held.clear()                                                    # тейк исполнился на самой бирже
    aw.feed(130, 4)
    aw.notifier.run_once()
    aw.clock_value += autotrade.VERIFY_GRACE + 10
    aw.notifier.run_once()
    assert ex.kinds() == ["open", "clear"] and aw.trades() == []         # закрывать нечего, остатки ордеров сняты


# ---------- пропуски ----------
def skipped(aw):
    return [t for t in aw.api.texts if "Вход пропущен" in t or "Вход не выполнен" in t]


def test_an_instrument_without_a_ticker_on_the_exchange_is_skipped(aw, tmp_path):
    aw.fakes["bybit"].held.clear()
    start(aw)
    aw.state()                                                         # подписка по золоту; Bybit для XYZ100 тикера не имеет — проверяем напрямую
    with pytest.raises(tickers.NoTicker):
        tickers.trade_symbol("xyz100", "bybit")
    assert tickers.trade_symbol("xyz100", "upscale") == "NAS100/USDT:USDT"
    assert tickers.trade_symbol("cl", "hyperliquid2") == "XYZ-CL/USDT:USDT"
    assert tickers.trade_symbol("sp500", "bybit") == "SPY/USDT:USDT" and tickers.trade_symbol("cl", "upscale") == "WTI/USDT:USDT"


def test_an_existing_position_or_an_opposite_one_blocks_the_entry(aw):
    start(aw)
    ex = aw.fakes["bybit"]
    ex.held.append({"symbol": "XAU/USDT:USDT", "side": "long", "size": 1.0, "entry": 99.0})
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert ex.calls == [] and "уже есть позиция long" in skipped(aw)[0]
    assert aw.trades() == []


def test_an_opposite_position_is_not_closed_by_the_bot(aw):
    start(aw)
    ex = aw.fakes["bybit"]
    ex.held.append({"symbol": "XAU/USDT:USDT", "side": "short", "size": 1.0, "entry": 99.0})
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert ex.calls == [] and "встречная позиция" in skipped(aw)[0]


def test_a_stale_signal_is_not_traded(aw):
    start(aw)
    aw.feed(121, 4)
    aw.clock_value = S0 + SNAP * 4 + 25 * 60                          # сервер проснулся через 25 минут после сигнала (предел 20)
    aw.notifier.run_once()
    ex = aw.fakes["bybit"]
    assert ex.calls == [] and "сигнал устарел" in skipped(aw)[0]


def test_an_entry_the_calculation_has_already_closed_is_not_made(aw):
    start(aw)
    aw.feed(131, 4)                                                    # к моменту расчёта цена уже на 1,5 % выше входа: тейк 1 % пройден, позиция по расчёту закрыта
    aw.notifier.run_once()
    ex = aw.fakes["bybit"]
    assert ex.calls == [] and "по расчёту позиция уже закрыта" in skipped(aw)[0] and aw.trades() == []


def test_the_price_guard_cancels_an_entry_when_the_market_ran_away(aw):
    start(aw)
    t = autotrade.AutoTrader(aw.db, lambda uid, ex: aw.fakes["bybit"], clock=lambda: aw.clock_value)
    trade = {"id": "x", "instrument": "gold", "name": "золото", "side": "long", "time": aw.clock_value, "entry": 100.0, "stop_pct": 1.0, "liq_pct": 9.0, "takes": [{"pct": 1.0, "share": 1.0}],
             "breakeven": False, "margin": 100.0, "size": 1000.0, "share": 10, "leverage": 10, "max_leverage": 25, "calc_price": 101.2, "closed_at": None, "ex": {"bybit": {"status": "pending", "tries": 0, "cfg": {"base": "config", "trade_pct": None, "leverage": None}}}}
    sub = aw.db.tradfi_subs(aw.user["id"])[0]
    said = []
    t.step(sub, {"trades": [trade]}, [], 101.2, "xyz:GOLD", said.append)
    assert aw.fakes["bybit"].calls == [] and "цена уже ушла" in said[0]


def test_transient_errors_before_the_order_are_retried_then_the_entry_goes_through(aw):
    start(aw)
    ex = aw.fakes["bybit"]
    ex.fail["positions"] = "биржа не отвечает"
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert ex.calls == [] and aw.trades()[0]["ex"]["bybit"]["status"] == "pending"
    aw.clock_value += 30
    aw.notifier.run_once()
    assert ex.kinds() == ["open"] and aw.trades()[0]["ex"]["bybit"]["status"] == "open"


def test_a_rejected_order_is_reported_and_not_repeated(aw):
    start(aw)
    ex = aw.fakes["bybit"]
    ex.fail["open"] = "Bybit: недостаточно средств"
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert any("Вход не выполнен" in t and "недостаточно средств" in t for t in aw.api.texts)
    aw.clock_value += 30
    aw.notifier.run_once()
    assert ex.calls == [] and aw.trades() == []                          # повторных попыток после отказа биржи нет


def test_not_enough_free_margin_skips_without_an_order(aw):
    start(aw)
    aw.fakes["bybit"].free = 50.0
    aw.feed(121, 4)
    for _ in range(autotrade.OPEN_TRIES + 1):
        aw.clock_value += 10
        aw.notifier.run_once()
    assert aw.fakes["bybit"].calls == [] and any("не хватает свободной маржи" in t for t in skipped(aw))


# ---------- размер ----------
def test_size_from_the_account_equity_and_own_share_and_leverage(aw):
    start(aw)
    aw.enable(base="account", trade_pct=5, leverage=4)
    aw.feed(121, 4)
    aw.notifier.run_once()
    notional, leverage = aw.fakes["bybit"].calls[0][3:5]
    assert (notional, leverage) == (pytest.approx(1000 * 0.05 * 4), 4)       # 5 % капитала 1000 $ × плечо 4


def test_leverage_is_limited_by_the_instrument_maximum(aw):
    start(aw)
    aw.enable(leverage=100)
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert aw.fakes["bybit"].calls[0][4] == 25                          # максимум GOLD в базе — 25×


# ---------- симуляция, несколько бирж, управление ----------
def test_without_a_connected_account_the_actions_are_only_simulated(tmp_path, monkeypatch):
    aw = AutoWorld(tmp_path, monkeypatch, exchanges={})
    start(aw)
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert any("симуляция: ордер не отправлялся" in t for t in aw.api.texts)
    assert aw.db.list_auto_log(aw.user["id"], 5)[0]["status"] == "dry_run"
    assert aw.trades()[0]["ex"]["bybit"]["status"] == "open" and aw.trades()[0]["ex"]["bybit"]["dry"]


def test_two_exchanges_trade_their_own_tickers_and_failures_do_not_interfere(tmp_path, monkeypatch):
    aw = AutoWorld(tmp_path, monkeypatch, exchanges={"bybit": FakeExchange("bybit", price=100.3), "upscale": FakeExchange("upscale", price=100.5), "hyperliquid": FakeExchange("hyperliquid", price=100.1)})
    aw.fakes["bybit"].fail["open"] = "Bybit: нужно подписать соглашение TradFi"
    start(aw)
    aw.enable("upscale")
    aw.enable("hyperliquid")
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert aw.fakes["upscale"].calls[0][1] == "XAU/USDT:USDT" and aw.fakes["upscale"].calls[0][5] == pytest.approx(100.5 * 0.99)
    assert aw.fakes["hyperliquid"].calls[0][1] == "XYZ-GOLD/USDT:USDT" and aw.fakes["hyperliquid"].calls[0][5] == pytest.approx(100.1 * 0.99)
    assert aw.fakes["bybit"].calls == [] and any("соглашение TradFi" in t for t in aw.api.texts)
    assert {ex: r["status"] for t in aw.trades() for ex, r in t["ex"].items()} == {"hyperliquid": "open", "bybit": "failed", "upscale": "open"}


def test_risex_trades_its_own_ticker_is_labelled_and_a_skipped_take_is_reported(tmp_path, monkeypatch):
    class Risex(FakeExchange):
        def open_market(self, *a, **kw):
            return {**super().open_market(*a, **kw), "warn": "тейк 101 пропущен: его доля 0.05 меньше минимального ордера RISEx 0.1"}
    aw = AutoWorld(tmp_path, monkeypatch, exchanges={"risex": Risex("risex", price=100.4)})
    aw.subscribe()
    aw.notifier.run_once()
    aw.api.sent.clear()
    aw.enable("risex")
    aw.feed(121, 4)
    aw.notifier.run_once()
    ex = aw.fakes["risex"]
    assert ex.calls[0][:3] == ("open", "XAU/USDT:USDT", "long") and ex.calls[0][5] == pytest.approx(100.4 * 0.99)                  # уровни — от цены RISEx
    opened = next(t for t in aw.api.texts if t.startswith("🤖 <b>Автоторговля · xyz:GOLD · RISEx</b>"))
    assert "<code>XAU/USDC</code>" in opened and "⚠️ тейк 101 пропущен" in opened
    assert aw.trades()[0]["ex"]["risex"]["status"] == "open"


def test_risex_is_a_tradfi_exchange_with_its_own_tickers_and_never_a_crypto_one(aw, monkeypatch):
    from app.db import EXCHANGES, TRADFI_EXCHANGES
    assert "risex" in TRADFI_EXCHANGES and "risex" not in EXCHANGES
    assert {n: tickers.trade_symbol(n, "risex") for n in ("gold", "silver", "cl", "sp500", "xyz100")} == {
        "gold": "XAU/USDT:USDT", "silver": "XAG/USDT:USDT", "cl": "CL/USDT:USDT", "sp500": "SPY/USDT:USDT", "xyz100": "QQQ/USDT:USDT"}
    assert {n: tickers.label(n, "risex") for n in ("gold", "silver", "cl", "sp500", "xyz100")} == {"gold": "XAU/USDC", "silver": "XAG/USDC", "cl": "CL/USDC", "sp500": "SPY/USDC", "xyz100": "QQQ/USDC"}
    assert all(tickers.comparable(n, "risex") for n in ("gold", "silver", "cl")) and not tickers.comparable("sp500", "risex") and not tickers.comparable("xyz100", "risex")   # SPY и QQQ — ETF другого масштаба
    monkeypatch.setenv("TRADFI_TICKERS", "gold:risex=XAUT;cl:risex=")
    assert tickers.trade_symbol("gold", "risex") == "XAUT/USDT:USDT" and tickers.label("gold", "risex") == "XAUT/USDC"
    with pytest.raises(tickers.NoTicker):
        tickers.trade_symbol("cl", "risex")
    auto = aw.db.tradfi_auto(None)
    assert list(auto) == list(TRADFI_EXCHANGES) and auto["risex"] == {"open": False, "base": "config", "trade_pct": None, "leverage": None, "stack": 1, "foreign": False}


def test_turning_off_risex_automation_touches_only_tradfi_and_crypto_configs_do_not_know_it(aw):
    start(aw)
    aw.enable("risex")
    uid = aw.user["id"]
    assert aw.db.tradfi_subs(uid)[0]["auto"]["risex"]["open"] and aw.db.tradfi_subs(uid)[0]["auto"]["bybit"]["open"]
    assert aw.db.disable_all_auto(uid, "risex") == 1                                                                 # отключение RISEx: выключается только RISEx
    auto = aw.db.tradfi_subs(uid)[0]["auto"]
    assert auto["risex"]["open"] is False and auto["bybit"]["open"] is True
    assert aw.db.disable_all_auto(uid, "risex") == 0
    cfg, _ = aw.db.add_config(uid, "крипто", {"symbol": "BTCUSDT"})
    aw.db.set_auto(uid, cfg["id"], open_=True, manage=True, exchange="bybit")
    aw.db.set_catchup(uid, cfg["id"], on=True, armed=True)
    assert "risex" not in aw.db.get_config(cfg["id"])["ex"]                                                          # у крипто-конфигов RISEx нет
    assert aw.db.disable_all_auto(uid, "risex") == 0                                                                 # крипто-автомод и «догнать сигнал» отключение RISEx не трогает
    c = aw.db.get_config(cfg["id"])
    assert c["ex"]["bybit"]["open"] and c["ex"]["bybit"]["manage"] and c["catchup"]["armed"] is True


def test_the_global_switch_and_the_panic_button_turn_automation_off(aw, monkeypatch):
    start(aw)
    monkeypatch.setenv("TRADFI_AUTOTRADE", "false")
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert aw.fakes["bybit"].calls == [] and aw.trades() == []
    monkeypatch.delenv("TRADFI_AUTOTRADE")
    assert aw.db.tradfi_subs(aw.user["id"])[0]["auto"]["bybit"]["open"] is True
    assert aw.db.disable_all_auto(aw.user["id"]) == 1
    assert aw.db.tradfi_subs(aw.user["id"])[0]["auto"]["bybit"]["open"] is False


def test_positions_are_managed_through_a_pause_and_without_telegram(aw):
    exits = params()["tradfi"]["exits"]
    exits["long"] = exit_(5, 5)
    start(aw, tradfi={"exits": exits, "reverse": True})
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert aw.fakes["bybit"].kinds() == ["open"]
    aw.db.pause_tradfi_sub(aw.user["id"], 1, True)
    aw.db.unlink_telegram(aw.user["id"])                                # и на паузе, и без чата открытая на бирже позиция ведётся до конца
    aw.feed(310, 10)
    aw.notifier.run_once()
    assert "close" in aw.fakes["bybit"].kinds()
    assert "open" not in aw.fakes["bybit"].kinds()[1:]                    # новый шорт на паузе не открывается


def test_an_entry_interrupted_by_a_restart_is_resolved_not_repeated(aw):
    start(aw)
    ex = aw.fakes["bybit"]
    aw.feed(121, 4)
    aw.notifier.run_once()
    st = aw.state()
    st["trades"][0]["ex"]["bybit"]["status"] = "opening"                  # процесс упал после ордера, до записи ответа
    aw.db.save_tradfi_state(1, st)
    aw.notifier.run_once()
    assert ex.kinds() == ["open"] and aw.trades()[0]["ex"]["bybit"]["status"] == "open" and aw.trades()[0]["ex"]["bybit"]["adopted"]
    assert any("Проверьте, что стоп и тейки встали" in t for t in aw.api.texts)
    ex.held.clear()
    st = aw.state()
    st["trades"][0]["ex"]["bybit"]["status"] = "opening"
    aw.db.save_tradfi_state(1, st)
    aw.notifier.run_once()
    assert aw.trades() == [] and any("вход прервался" in t for t in aw.api.texts)


# ---------- адреса API ----------
@pytest.fixture()
def web(tmp_path, monkeypatch):
    make_client(tmp_path, monkeypatch)
    monkeypatch.setenv("TRADFI_AUTO_MAX_AGE_MIN", "20")
    settings = load_settings()
    db = Database(settings.db_file)
    db.add_user("local", "local-password-123")
    db.link_telegram("local", 555)
    fakes = {"bybit": FakeExchange("bybit"), "upscale": FakeExchange("upscale")}
    trader = autotrade.AutoTrader(db, lambda uid, ex: fakes.get(ex) or DryRunAdapter())
    api = FakeApi()
    notifier = notify.TradfiNotifier(db, TradfiStore(str(settings.tradfi_db)), settings.defaults, api, pause=lambda seconds: None, auto=trader)
    assert notifier.start(background=False)
    monkeypatch.setattr(db, "list_exchange_accounts", lambda uid: [{"exchange": "bybit", "testnet": True, "net": "testnet"}, {"exchange": "upscale", "testnet": False, "net": None}])
    return TestClient(create_app(settings, tradfi_notifier=notifier)), notifier, db, fakes


def add_sub(client):
    r = client.post("/api/tradfi/signals", json={"name": "золото", "params": params()})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_api_auto_settings_are_validated_and_shown(web, monkeypatch):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    status = client.get("/api/tradfi/signals").json()
    assert status["auto_enabled"] is True and [e["name"] for e in status["exchanges"]] == ["hyperliquid", "bybit", "upscale", "blofin", "risex"]
    assert status["subs"][0]["auto"]["risex"] == {"open": False, "base": "config", "trade_pct": None, "leverage": None, "stack": 1, "foreign": False} and status["subs"][0]["tickers"]["risex"] == "XAU/USDC"
    assert status["subs"][0]["auto"]["bybit"] == {"open": False, "base": "config", "trade_pct": None, "leverage": None, "stack": 1, "foreign": False}
    assert status["subs"][0]["tickers"]["bybit"] == "XAUUSDT" and status["subs"][0]["tickers"]["upscale"] == "XAU" and status["subs"][0]["tickers"]["hyperliquid"] == "xyz:GOLD"
    r = client.put(f"/api/tradfi/signals/{sub_id}/auto", json={"exchange": "bybit", "open": True, "base": "account", "trade_pct": 5, "leverage": 4})
    assert r.status_code == 200 and r.json()["subs"][0]["auto"]["bybit"] == {"open": True, "base": "account", "trade_pct": 5, "leverage": 4, "stack": 1, "foreign": False}
    r = client.put(f"/api/tradfi/signals/{sub_id}/auto", json={"exchange": "bybit", "trade_pct": None})                 # «как в конфиге»
    assert r.json()["subs"][0]["auto"]["bybit"]["trade_pct"] is None and r.json()["subs"][0]["auto"]["bybit"]["open"] is True
    r = client.put(f"/api/tradfi/signals/{sub_id}/auto", json={"exchange": "risex", "open": True, "trade_pct": 3})                      # RISEx — тоже биржа автоторговли TradFi
    assert r.status_code == 200 and r.json()["subs"][0]["auto"]["risex"]["open"] is True and r.json()["subs"][0]["auto"]["risex"]["trade_pct"] == 3
    for body, code in (({"exchange": "bybit", "base": "wallet"}, 422), ({"exchange": "bybit", "trade_pct": 0}, 422), ({"exchange": "bybit", "leverage": 500}, 422), ({"exchange": "kraken", "open": True}, 422)):
        assert client.put(f"/api/tradfi/signals/{sub_id}/auto", json=body).status_code == code, body
    assert client.put("/api/tradfi/signals/99/auto", json={"exchange": "bybit", "open": True}).status_code == 404
    monkeypatch.setenv("TRADFI_TICKERS", "gold:upscale=")                                                          # на Upscale этого инструмента нет
    r = client.put(f"/api/tradfi/signals/{sub_id}/auto", json={"exchange": "upscale", "open": True})
    assert r.status_code == 422 and "нет тикера" in r.json()["detail"]
    monkeypatch.delenv("TRADFI_TICKERS")
    monkeypatch.setenv("TRADFI_AUTOTRADE", "false")
    r = client.put(f"/api/tradfi/signals/{sub_id}/auto", json={"exchange": "upscale", "open": True})
    assert r.status_code == 409 and "TRADFI_AUTOTRADE" in r.json()["detail"]
    assert client.put(f"/api/tradfi/signals/{sub_id}/auto", json={"exchange": "upscale", "open": False}).status_code == 200            # выключить можно всегда


def test_api_stack_setting_is_validated_stored_and_capped_by_the_environment(web, monkeypatch):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    url = f"/api/tradfi/signals/{sub_id}/auto"
    assert client.get("/api/tradfi/signals").json()["subs"][0]["auto"]["bybit"]["stack"] == 1
    r = client.put(url, json={"exchange": "bybit", "stack": 3})
    assert r.status_code == 200 and r.json()["subs"][0]["auto"]["bybit"]["stack"] == 3 and r.json()["subs"][0]["auto"]["upscale"]["stack"] == 1       # у каждой биржи своё значение
    assert client.put(url, json={"exchange": "bybit", "open": True}).json()["subs"][0]["auto"]["bybit"]["stack"] == 3                                  # другие поля его не сбрасывают
    for bad in (0, -1, 11, 2.5, "много"):
        r = client.put(url, json={"exchange": "bybit", "stack": bad})
        assert r.status_code == 422, bad
    assert client.get("/api/tradfi/signals").json()["subs"][0]["auto"]["bybit"]["stack"] == 3
    monkeypatch.setenv("TRADFI_AUTO_MAX_STACK", "4")
    assert client.put(url, json={"exchange": "bybit", "stack": 4}).status_code == 200
    r = client.put(url, json={"exchange": "bybit", "stack": 5})
    assert r.status_code == 422 and "от 1 до 4" in r.json()["detail"] and "TRADFI_AUTO_MAX_STACK" in r.json()["detail"]


def test_api_ignore_foreign_positions_setting_is_stored_per_exchange_and_validated(web):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    url = f"/api/tradfi/signals/{sub_id}/auto"
    assert client.get("/api/tradfi/signals").json()["subs"][0]["auto"]["bybit"]["foreign"] is False                      # по умолчанию выключено
    r = client.put(url, json={"exchange": "bybit", "foreign": True})
    auto = r.json()["subs"][0]["auto"]
    assert r.status_code == 200 and auto["bybit"]["foreign"] is True and auto["upscale"]["foreign"] is False              # у каждой биржи своё значение
    assert client.put(url, json={"exchange": "bybit", "stack": 2}).json()["subs"][0]["auto"]["bybit"]["foreign"] is True  # другие поля его не сбрасывают
    assert client.put(url, json={"exchange": "bybit", "foreign": "много"}).status_code == 422
    assert client.put(url, json={"exchange": "bybit", "foreign": False}).json()["subs"][0]["auto"]["bybit"]["foreign"] is False


def test_api_enabling_needs_a_linked_telegram(web):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    db.unlink_telegram(db.get_user("local")["id"])
    r = client.put(f"/api/tradfi/signals/{sub_id}/auto", json={"exchange": "bybit", "open": True})
    assert r.status_code == 409 and "Telegram" in r.json()["detail"]


def test_api_tickers_table_and_live_check(web, monkeypatch):
    client, notifier, db, fakes = web
    plain = client.get("/api/tradfi/tickers").json()
    assert [r["instrument"] for r in plain["rows"]] == ["gold", "silver", "cl", "sp500", "xyz100"]
    row = {r["instrument"]: r for r in plain["rows"]}
    assert row["cl"]["ex"]["upscale"]["ticker"] == "WTI" and row["sp500"]["ex"]["bybit"]["ticker"] == "SPYUSDT" and row["xyz100"]["ex"]["bybit"]["ticker"] is None
    assert row["xyz100"]["ex"]["upscale"]["ticker"] == "NAS100" and row["gold"]["ex"]["hyperliquid"]["check"] is None
    assert {n: row[n]["ex"]["risex"]["ticker"] for n in row} == {"gold": "XAU/USDC", "silver": "XAG/USDC", "cl": "CL/USDC", "sp500": "SPY/USDC", "xyz100": "QQQ/USDC"}
    checked = {r["instrument"]: r for r in client.get("/api/tradfi/tickers", params={"check": "true"}).json()["rows"]}
    assert checked["gold"]["ex"]["bybit"]["check"]["ok"] is True and checked["silver"]["ex"]["bybit"]["check"]["ok"] is False
    assert checked["gold"]["ex"]["upscale"]["check"]["max_leverage"] == 50 and checked["gold"]["ex"]["hyperliquid"]["check"] is None          # счёт Hyperliquid не подключён


def test_api_removal_is_confirmed_while_positions_are_open(web):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    client.put(f"/api/tradfi/signals/{sub_id}/auto", json={"exchange": "bybit", "open": True})
    state = db.tradfi_subs(db.get_user("local")["id"])[0]["state"]
    state["trades"] = [{"id": "p1", "instrument": "gold", "name": "золото", "side": "long", "time": 1, "closed_at": None, "ex": {"bybit": {"status": "open", "tries": 0}}}]
    db.save_tradfi_state(sub_id, state)
    status = client.get("/api/tradfi/signals").json()["subs"][0]
    assert status["trades"] == [{"time": 1, "side": "long", "ex": {"bybit": "open"}, "closed": False}]
    r = client.delete(f"/api/tradfi/signals/{sub_id}")
    assert r.status_code == 409 and "Bybit" in r.json()["detail"] and "безубыток" in r.json()["detail"]
    assert client.delete(f"/api/tradfi/signals/{sub_id}", params={"force": "true"}).status_code == 200
    assert client.get("/api/tradfi/signals").json()["subs"] == []


def test_concurrent_setting_changes_do_not_overwrite_each_other(aw):
    import threading
    start(aw)
    uid = aw.user["id"]
    patches = [{"trade_pct": 5}, {"leverage": 4}, {"base": "account"}, {"open": True}]
    errors = []

    def apply(patch):
        try:
            aw.db.set_tradfi_auto(uid, 1, "upscale", **patch)
        except Exception as e:                                          # noqa: BLE001 — любая ошибка здесь и есть провал теста
            errors.append(e)
    threads = [threading.Thread(target=apply, args=(p,)) for p in patches * 5]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and aw.db.tradfi_subs(uid)[0]["auto"]["upscale"] == {"open": True, "base": "account", "trade_pct": 5, "leverage": 4, "stack": 1, "foreign": False}


def test_the_entry_after_a_reversal_waits_while_the_exchange_still_lists_the_closed_position(aw):
    """Закрыли позицию по развороту, а список позиций биржи ещё показывает её: вход в обратную сторону не пропускается, а ждёт следующего прохода."""
    start(aw, tradfi={"reverse": True, "exits": {"long": exit_(5, 5), "short": exit_(5, 5)}})
    aw.feed(121, 4)
    aw.notifier.run_once()
    ex = aw.fakes["bybit"]
    stale = list(ex.held)
    original_close = ex.close_market

    def lagging_close(symbol, side, share=1.0):
        res = original_close(symbol, side, share)
        ex.held = stale                                                # биржа ещё не обновила список позиций
        return res
    ex.close_market = lagging_close
    aw.feed(310, 10)
    aw.notifier.run_once()
    assert [c[0] for c in ex.calls] == ["open", "close", "clear"] and aw.trades()[-1]["ex"]["bybit"]["status"] == "pending"
    ex.held = []                                                       # список обновился
    aw.clock_value += 20
    aw.notifier.run_once()
    assert [c[0] for c in ex.calls][-1] == "open" and ex.calls[-1][2] == "short"


def test_the_entry_after_a_reversal_waits_when_the_close_itself_did_not_go_through(aw):
    """Закрытие по развороту не прошло с первой попытки (биржа не ответила), позиция на бирже ещё прежняя: вход в обратную сторону не отбрасывается как «встречная позиция» (это был
    баг: на одной бирже позиция разворачивалась, на другой только закрывалась, а новый вход пропускался), а ждёт, пока закрытие повторится."""
    start(aw, tradfi={"reverse": True, "exits": {"long": exit_(5, 5), "short": exit_(5, 5)}})
    aw.feed(121, 4)
    aw.notifier.run_once()
    ex = aw.fakes["bybit"]
    original, failures = ex.close_market, [2]                          # закрытие не проходит дважды подряд: и при разворотном сигнале, и при повторе в том же проходе

    def failing(symbol, side, share=1.0):
        if failures[0] > 0:
            failures[0] -= 1
            raise ExchangeError("биржа не ответила")
        return original(symbol, side, share)
    ex.close_market = failing
    aw.feed(310, 10)
    aw.notifier.run_once()
    assert [t["ex"]["bybit"]["status"] for t in aw.trades()] == ["closing", "pending"]
    assert not any("встречная позиция" in t or "Вход пропущен" in t for t in aw.api.texts)
    assert ex.kinds() == ["open"]
    aw.clock_value += 20
    aw.notifier.run_once()                                             # закрытие повторилось и прошло: в том же проходе — вход в новую сторону
    assert ex.kinds() == ["open", "close", "clear", "open"] and ex.calls[-1][2] == "short" and ex.calls[1][2] == "long"
    assert not any("встречная позиция" in t for t in aw.api.texts)


def test_a_really_foreign_opposite_position_still_skips_the_entry(aw):
    """Встречная позиция, которую бот не вёл (ручная сделка), по-прежнему отменяет вход — ждать закрытия нечего."""
    start(aw, tradfi={"reverse": True, "exits": {"long": exit_(5, 5), "short": exit_(5, 5)}})
    ex = aw.fakes["bybit"]
    ex.held.append({"symbol": "XAU/USDT:USDT", "side": "short", "size": 1.0, "entry": 100.0, "notional": 100.0, "margin": 10.0, "leverage": 10})
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert ex.kinds() == [] and aw.trades() == [] or aw.trades()[-1]["ex"]["bybit"]["status"] == "skipped"
    assert any("встречная позиция" in t for t in aw.api.texts)


def test_api_returns_the_tracked_config_so_it_can_be_applied_in_the_backtest(web):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    r = client.get(f"/api/tradfi/signals/{sub_id}/config")
    assert r.status_code == 200 and r.json()["name"] == "золото" and r.json()["instrument"] == "gold"
    saved = r.json()["params"]
    assert saved["entry_mode"] == "tradfi" and saved["symbol"] == "tradfi:gold" and saved["tradfi"]["exits"]["long"]["stop"] == "1"
    back = client.post("/api/backtest", json=saved)                                      # то, что вернулось, годится как тело бэктеста
    assert back.status_code == 200 and back.json()["tradfi"]["instrument"] == "gold"
    assert client.get("/api/tradfi/signals/99/config").status_code == 404


# ---------- безубыток по реальной цене входа и расхождение цен между биржами ----------
def test_breakeven_uses_the_real_average_entry_from_the_exchange_position(aw):
    exits = params()["tradfi"]["exits"]
    exits["long"] = exit_(0.5, 1, takeCount="2", take2="1.5", breakeven=True)
    ex = aw.fakes["bybit"]
    ex.slip = 0.15                                                       # тикер был 100,2, а исполнилось по 100,35
    start(aw, tradfi={"exits": exits})
    aw.feed(121, 4)
    aw.notifier.run_once()
    rec = aw.trades()[0]["ex"]["bybit"]
    assert rec["entry"] == pytest.approx(100.35) and rec["entry_ref"] == pytest.approx(100.2)
    assert any("Исполнено по 100.35 (цена перед ордером 100.2)" in t for t in aw.api.texts)
    ex.held[0]["entry"] = 100.4                                          # к моменту тейка 1 биржа пересчитала среднюю цену — берётся свежая
    aw.feed(130, 4)
    aw.notifier.run_once()
    assert ex.calls[1] == ("stop", "XAU/USDT:USDT", "long", pytest.approx(100.4))


def test_breakeven_falls_back_to_the_order_price_when_the_position_is_not_readable(aw):
    exits = params()["tradfi"]["exits"]
    exits["long"] = exit_(0.5, 1, takeCount="2", take2="1.5", breakeven=True)
    start(aw, tradfi={"exits": exits})
    aw.feed(121, 4)
    aw.notifier.run_once()
    ex = aw.fakes["bybit"]
    ex.fail["positions"] = "биржа не отвечает"                          # список позиций не отдался при переносе стопа
    aw.feed(130, 4)
    aw.notifier.run_once()
    assert ex.calls[1] == ("stop", "XAU/USDT:USDT", "long", pytest.approx(100.2))


def test_an_entry_waits_and_then_is_skipped_when_the_exchange_price_is_far_from_hyperliquid(aw, monkeypatch):
    monkeypatch.setenv("TRADFI_AUTO_MAX_BASIS_PCT", "0.5")
    start(aw)
    ex = aw.fakes["bybit"]
    ex.price = 101.0                                                     # у расчёта (Hyperliquid) цена 100: расхождение 1 % при допустимых 0,5 %
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert ex.calls == [] and aw.trades()[0]["ex"]["bybit"]["status"] == "pending" and "отличается от цены Hyperliquid" in aw.trades()[0]["ex"]["bybit"]["last"]
    ex.price = 100.3                                                     # цены сошлись — вход проходит на следующем проходе
    aw.clock_value += 20
    aw.notifier.run_once()
    assert ex.kinds() == ["open"]


def test_a_persistent_price_gap_ends_in_a_clear_skip_with_the_threshold_named(aw, monkeypatch):
    monkeypatch.setenv("TRADFI_AUTO_MAX_BASIS_PCT", "0.5")
    start(aw)
    ex = aw.fakes["bybit"]
    ex.price = 101.0
    aw.feed(121, 4)
    for _ in range(autotrade.OPEN_TRIES + 1):
        aw.clock_value += 10
        aw.notifier.run_once()
    assert ex.calls == [] and any("Вход пропущен" in t and "+1.00 %" in t and "TRADFI_AUTO_MAX_BASIS_PCT" in t for t in aw.api.texts)


def test_the_price_gap_check_can_be_turned_off_or_loosened(aw, monkeypatch):
    start(aw)
    ex = aw.fakes["bybit"]
    ex.price = 101.0
    monkeypatch.setenv("TRADFI_AUTO_MAX_BASIS_PCT", "2")
    aw.feed(121, 4)
    aw.notifier.run_once()
    assert ex.kinds() == ["open"]                                        # 1 % при допустимых 2 % — вход есть


def test_contracts_of_another_scale_are_not_compared_with_hyperliquid(aw, monkeypatch):
    monkeypatch.setenv("TRADFI_AUTO_MAX_BASIS_PCT", "0.5")
    assert tickers.comparable("gold", "bybit") and tickers.comparable("cl", "upscale") and tickers.comparable("sp500", "hyperliquid2")
    assert not tickers.comparable("sp500", "bybit") and not tickers.comparable("xyz100", "upscale") and tickers.comparable("xyz100", "hyperliquid")
    start(aw)
    sub = aw.db.tradfi_subs(aw.user["id"])[0]
    trade = {"id": "s", "instrument": "sp500", "name": "индекс", "side": "long", "time": aw.clock_value, "entry": 6000.0, "stop_pct": 1.0, "liq_pct": 9.0, "takes": [{"pct": 1.0, "share": 1.0}],
             "breakeven": False, "margin": 100.0, "size": 1000.0, "share": 10, "leverage": 10, "max_leverage": 25, "calc_price": 6000.0, "closed_at": None,
             "ex": {"bybit": {"status": "pending", "tries": 0, "cfg": {"base": "config", "trade_pct": None, "leverage": None}}}}
    ex = aw.fakes["bybit"]
    ex.price = 600.0                                                     # SPY в десять раз дешевле индекса — это не расхождение цен
    said = []
    autotrade.AutoTrader(aw.db, lambda uid, name: ex, clock=lambda: aw.clock_value).step(sub, {"trades": [trade]}, [], 6000.0, "xyz:SP500", said.append)
    assert ex.kinds() == ["open"] and ex.calls[0][1] == "SPY/USDT:USDT" and ex.calls[0][5] == pytest.approx(600.0 * 0.99)
