"""Автоторговля TradFi в режиме «одна позиция по тикеру» (без учёта ордеров по id): закрытие и перенос стопа действуют на ВСЮ позицию стороны.
Если рядом с позицией сделки на бирже появился чужой размер (ручная сделка, другой конфиг с «игнор. чужих поз.»), бот не должен закрывать его и менять его стопы."""
import pytest

from app.tradfi import autotrade
from test_tradfi_api import exit_, params
from test_tradfi_autotrade import AutoWorld, FakeExchange, start

XAU = "XAU/USDT:USDT"


class GuardExchange(FakeExchange):
    """Биржа, которая умеет закрывать часть позиции и показывает стопы (как Hyperliquid / BloFin); помнит стоп, поставленный при входе."""
    stackable = True

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.stops = []

    def open_market(self, symbol, side, notional, leverage=1.0, stop=None, takes=None):
        res = super().open_market(symbol, side, notional, leverage, stop, takes)
        if stop:
            self.stops = [stop]
        return res

    def stop_prices(self, symbol, side):
        return list(self.stops)

    def close_amount(self, symbol, side, amount):
        self.calls.append(("close_amount", symbol, side, amount))
        p = next((p for p in self.held if p["symbol"] == symbol and p["side"] == side), None)
        if p is None:
            return {"status": "skipped", "note": "позиции нет"}
        done = min(amount, p["size"])
        p["size"] -= done
        if p["size"] <= 1e-12:
            self.held.remove(p)
        return {"status": "sent", "closed": done}

    def set_stop(self, symbol, side, price):
        self.stops = [price]
        return super().set_stop(symbol, side, price)


@pytest.fixture()
def gw(tmp_path, monkeypatch):
    return AutoWorld(tmp_path, monkeypatch, exchanges={"bybit": GuardExchange("bybit")})


def opened(gw, **kw):
    start(gw, **kw)
    gw.feed(121, 4)
    gw.notifier.run_once()
    ex = gw.fakes["bybit"]
    rec = gw.trades()[0]["ex"]["bybit"]
    assert rec["status"] == "open" and ex.kinds() == ["open"] and not rec.get("own")                 # режим «одна позиция по тикеру»
    return ex, rec


def calc_closes_and_waits(gw):
    gw.feed(130, 4)                                                                                    # расчёт: тейк достигнут, сделка закрыта
    gw.notifier.run_once()
    gw.clock_value += autotrade.VERIFY_GRACE + 10
    gw.notifier.run_once()


def foreign(ex, size):
    """Чужой размер в ту же сторону: на бирже позиция по тикеру становится больше, чем у сделки."""
    ex.held[0]["size"] += size


def test_a_trade_stopped_on_the_exchange_does_not_take_the_foreign_position_with_it(gw):
    ex, rec = opened(gw)
    mine = rec["amount"]
    ex.stops = []                                                                                      # стоп сделки сработал на бирже: её размер ушёл, остался чужой
    ex.held[0]["size"] = mine * 0.5                                                                    # чужая позиция поменьше
    calc_closes_and_waits(gw)
    assert "close" not in ex.kinds() and "clear" not in ex.kinds() and "close_amount" not in ex.kinds()          # ничего не закрыто и чужие ордера не сняты
    assert ex.held and ex.held[0]["size"] == pytest.approx(mine * 0.5)
    assert any("Я эту позицию не закрываю" in t for t in gw.api.texts)
    assert gw.trades() == []                                                                           # запись сделки завершена


def test_a_bigger_foreign_size_is_never_closed_with_a_stopped_trade(gw):
    ex, rec = opened(gw)
    mine = rec["amount"]
    foreign(ex, mine * 3)                                                                              # на бирже 4× размера сделки
    ex.stops = []                                                                                      # стоп сделки сработал
    ex.held[0]["size"] = mine * 3                                                                      # осталось чужое
    calc_closes_and_waits(gw)
    assert not {"close", "clear", "close_amount"} & set(ex.kinds())
    assert ex.held[0]["size"] == pytest.approx(mine * 3)


def test_if_the_stop_did_not_fire_only_the_size_of_this_trade_is_closed(gw):
    ex, rec = opened(gw)
    mine = rec["amount"]
    foreign(ex, mine * 2)                                                                              # рядом чужие 2× размера; стоп сделки на бирже на месте (не сработал)
    calc_closes_and_waits(gw)
    assert ("close_amount", XAU, "long", pytest.approx(mine)) in ex.calls                              # по рынку reduce-only только объём этой сделки
    assert "close" not in ex.kinds() and "clear" not in ex.kinds()
    assert ex.held[0]["size"] == pytest.approx(mine * 2)                                               # чужое цело
    assert any("закрыт только её объём" in t for t in gw.api.texts)


def test_reversal_with_a_foreign_size_closes_only_this_trade(gw):
    ex, rec = opened(gw, tradfi={"reverse": True, "exits": {"long": exit_(5, 5), "short": exit_(5, 5)}})
    mine = rec["amount"]
    foreign(ex, mine)                                                                                  # рядом чужой размер ровно как у сделки
    gw.feed(310, 10)                                                                                   # разворот: расчёт закрывает лонг (и открывает шорт, но он пропускается из-за позиции на бирже)
    gw.notifier.run_once()
    assert ("close_amount", XAU, "long", pytest.approx(mine)) in ex.calls and "close" not in ex.kinds()
    assert sum(p["size"] for p in ex.held if p["side"] == "long") == pytest.approx(mine)


def test_without_foreign_size_everything_works_as_before(gw):
    ex, rec = opened(gw)
    calc_closes_and_waits(gw)                                                                          # стоп на месте, размер как у сделки: обычное закрытие позиции целиком
    assert ex.kinds()[:2] == ["open", "close"] and ex.held == []
    assert gw.trades() == []


def test_breakeven_does_not_replace_the_stops_of_a_foreign_position(gw):
    exits = params()["tradfi"]["exits"]
    exits["long"] = exit_(0.5, 1, takeCount="2", take2="1.5", breakeven=True)
    start(gw, tradfi={"exits": exits})
    gw.feed(121, 4)
    gw.notifier.run_once()
    ex = gw.fakes["bybit"]
    rec = gw.trades()[0]["ex"]["bybit"]
    foreign(ex, rec["amount"])                                                                         # рядом чужая позиция в ту же сторону
    gw.feed(130, 4)                                                                                    # расчёт: тейк 1 — по правилу безубыток
    gw.notifier.run_once()
    rec = gw.trades()[0]["ex"]["bybit"]                                                                # состояние читается из базы заново
    assert "stop" not in ex.kinds() and not rec.get("be") and rec["be_skipped"]
    assert any("стоп в безубыток не переношу" in t for t in gw.api.texts)
    gw.feed(135, 4)
    gw.notifier.run_once()
    assert len([t for t in gw.api.texts if "стоп в безубыток не переношу" in t]) == 1                  # предупреждение — один раз
