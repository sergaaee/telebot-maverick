"""«В безубыток после движения цены» (be_after_move_pct, только бэктест): стоп переносится в цену входа, когда цена ушла в пользу позиции на X %, не дожидаясь тейка."""
import json

import pytest

from app import runcache, service
from app.config import load_settings
from app.core import backtest
from app.core.backtest import AvgPosition, _scan, normalize_tps, run_events
from app.schemas import BacktestParams

M = 60_000
T0 = 1_700_000_000_000 // M * M
ONE = normalize_tps([(5.0, 100)])                       # один тейк далеко: до него дело не доходит
TWO = normalize_tps([(2.0, 50), (5.0, 50)])


def bars(*rows):
    """(open, high, low, close) по минутам -> свечи."""
    return [(T0 + i * M, o, h, l, c) for i, (o, h, l, c) in enumerate(rows)]


def run(candles, levels=ONE, d=1, **kw):
    return run_events([(T0, d)], candles, levels, 2.0, fee=0.0, slip=0.0, **kw)


def test_long_returns_to_entry_after_the_move_and_exits_at_break_even_instead_of_the_stop():
    c = bars((100, 100.1, 99.95, 100), (100, 100.7, 100.05, 100.6), (100.6, 100.65, 99.9, 100), (100, 100, 97, 97.5))
    off = run(c)[0]
    on = run(c, be_move=0.5)[0]
    assert off["reason"] == "SL" and off["exit"] == pytest.approx(98.0) and off["be_ts"] is None
    assert on["reason"] == "BE" and on["exit"] == pytest.approx(100.0) and on["pnl_pct"] == pytest.approx(0.0)
    assert on["be_ts"] == T0 + 1 * M                    # стоп перенесён на свече, где цена дошла до +0.5 %, а закрыт на следующей, где вернулась ко входу


def test_short_is_symmetric():
    c = bars((100, 100.1, 99.95, 100), (100, 99.95, 99.3, 99.4), (99.4, 100.1, 99.35, 100), (100, 103, 100, 102.5))
    off = run(c, d=-1)[0]
    on = run(c, d=-1, be_move=0.5)[0]
    assert off["reason"] == "SL" and off["exit"] == pytest.approx(102.0)
    assert on["reason"] == "BE" and on["exit"] == pytest.approx(100.0) and on["be_ts"] == T0 + 1 * M


def test_the_stop_is_not_moved_before_the_price_gets_there():
    c = bars((100, 100.1, 99.95, 100), (100, 100.3, 99.9, 100.1), (100.1, 100.2, 97, 97.5))      # максимум +0.3 % < 0.5 %
    on = run(c, be_move=0.5)[0]
    assert on["reason"] == "SL" and on["exit"] == pytest.approx(98.0) and on["be_ts"] is None


def test_in_the_candle_that_reaches_the_level_and_also_touches_the_entry_the_worse_order_is_taken():
    """Внутри свечи порядок неизвестен: цена дошла до +0.5 % и коснулась входа — считаем, что вернулась уже после переноса стопа."""
    c = bars((100, 100.1, 99.95, 100), (100, 100.7, 99.9, 100.2), (100.2, 100.2, 97, 97.5))
    on = run(c, be_move=0.5)[0]
    assert on["reason"] == "BE" and on["exit"] == pytest.approx(100.0) and on["be_ts"] == T0 + 1 * M


def test_the_stop_wins_when_the_same_candle_also_reaches_it_first_in_the_checked_order():
    """Действующий стоп проверяется раньше переноса: свеча и до +0.5 %, и до стопа — это стоп."""
    c = bars((100, 100.1, 99.95, 100), (100, 100.7, 97.5, 98))
    on = run(c, be_move=0.5)[0]
    assert on["reason"] == "SL" and on["exit"] == pytest.approx(98.0)


def test_works_with_a_single_take_where_be_after_tp1_does_nothing():
    c = bars((100, 100.1, 99.95, 100), (100, 100.7, 100.05, 100.6), (100.6, 100.65, 99.9, 100), (100, 100, 97, 97.5))
    assert run(c, be_after_tp1=True)[0]["reason"] == "SL"             # нужно минимум 2 тейка
    assert run(c, be_after_tp1=True, be_move=0.5)[0]["reason"] == "BE"


def test_a_level_before_the_first_take_wins_over_the_take_for_be_ts_and_after_it_the_take_does():
    # TP1 на +2 %: при be_move 0.5 перенос раньше (свеча 1), при be_move 3 — после TP1 (свеча 2)
    c = bars((100, 100.1, 99.95, 100), (100, 100.7, 100.05, 100.6), (100.6, 102.2, 100.5, 102), (102, 102, 99.9, 100), (100, 100, 97, 97.5))
    early = run(c, TWO, be_after_tp1=True, be_move=0.5)[0]
    assert early["be_ts"] == T0 + 1 * M and early["reason"] == "BE" and early["tp_hits"] == 1
    late = run(c, TWO, be_after_tp1=True, be_move=3.0)[0]
    assert late["be_ts"] == T0 + 2 * M and late["reason"] == "BE"
    only_move = run(c, TWO, be_move=3.0)[0]                          # без переноса после TP1 уровень 3 % до остатка не дошёл: стоп остался
    assert only_move["reason"] == "SL" and only_move["be_ts"] is None


def test_a_gap_open_beyond_the_level_moves_the_stop_on_that_candle():
    c = bars((100, 100.1, 99.95, 100), (101, 101.2, 100.9, 101.1), (101.1, 101.1, 99.9, 100), (100, 100, 97, 97.5))
    on = run(c, be_move=0.5)[0]
    assert on["be_ts"] == T0 + 1 * M and on["reason"] == "BE"


def test_slippage_applies_to_the_break_even_exit():
    c = bars((100, 100.1, 99.95, 100), (100, 100.7, 100.05, 100.6), (100.6, 100.65, 99.9, 100), (100, 100, 97, 97.5))
    on = run_events([(T0, 1)], c, ONE, 2.0, fee=0.0, slip=0.001, be_move=0.5)[0]
    assert on["reason"] == "BE" and on["exit"] == pytest.approx(100.1 * 0.999)


def test_no_move_requested_changes_nothing():
    c = bars((100, 100.1, 99.95, 100), (100, 100.7, 100.05, 100.6), (100.6, 100.65, 99.9, 100), (100, 100, 97, 97.5))
    base = run(c)
    for off in (None, 0, 0.0):
        again = run(c, be_move=off)
        assert [{k: v for k, v in t.items() if k != "_be_k"} for t in again] == [{k: v for k, v in t.items() if k != "_be_k"} for t in base]


def test_a_level_never_reached_changes_nothing():
    c = bars((100, 100.1, 99.95, 100), (100, 100.3, 99.9, 100.1), (100.1, 100.2, 97, 97.5))
    off, on = run(c)[0], run(c, be_move=5.0)[0]
    assert {k: v for k, v in off.items() if k != "_be_k"} == {k: v for k, v in on.items() if k != "_be_k"}


def test_the_level_is_not_counted_on_the_fill_candle_of_a_limit_entry():
    c = bars((100, 100.7, 99.9, 100.6), (100.6, 100.3, 99.9, 100), (100, 100, 97, 97.5))
    events = _scan(c, 0, 1, 100.0, [(105.0, 1.0)], 98.0, 0.0, False, no_tp_first=True, be_move=0.5, info=(info := {}))
    assert info == {} and events[-1][3] == "SL"                       # свеча 0 не считается, дальше +0.5 % не было
    events = _scan(c, 0, 1, 100.0, [(105.0, 1.0)], 98.0, 0.0, False, no_tp_first=False, be_move=0.5, info=(info := {}))
    assert info == {"be_k": 0} and events[-1][3] == "BE"


def test_a_reversal_before_the_level_is_reached_leaves_no_break_even_mark():
    c = bars((100, 100.1, 99.95, 100), (100, 100.2, 99.9, 100), (100, 100.7, 100.05, 100.6), (100.6, 100.65, 99.9, 100))
    trades = run_events([(T0, 1), (T0 + 1 * M, -1)], c, ONE, 2.0, fee=0.0, slip=0.0, be_move=0.5)
    long = trades[0]
    assert long["reason"] == "REV" and long["be_ts"] is None             # стоп мог бы быть перенесён только на свече 2, а позицию закрыл разворот на свече 1


def test_each_leg_of_a_pyramid_moves_its_own_stop():
    c = bars((100, 100.1, 99.95, 100), (100, 100.2, 99.95, 100), (100, 100.7, 100.05, 100.6), (100.6, 100.65, 99.5, 99.9), (99.9, 99.9, 90, 91))
    trades = run_events([(T0, 1), (T0 + 1 * M, 1)], c, ONE, 2.0, fee=0.0, slip=0.0, pyramid={"max": 1, "gap_h": 0}, be_move=0.5)
    assert [t["reason"] for t in trades] == ["BE", "BE"] and [t["exit"] for t in trades] == [pytest.approx(100.0)] * 2


AVG = {"max": 1, "gap_h": 0, "avg": True, "w0": 10, "w": 10}
# вход 100, добор против позиции по 99 на равные суммы: средняя цена 20 / (10/100 + 10/99) = 99.497
AVG_BARS = bars((100, 100.1, 99.9, 100), (99, 99.2, 98.9, 99), (99, 100.05, 99.0, 100), (100, 100, 99.3, 99.5), (99.5, 99.5, 90, 91))


def test_an_averaged_position_measures_the_move_from_the_average_entry():
    """Уровень +0.5 % от средней 99.497 — это 99.995: свеча 2 (максимум 100.05) его достигла, хотя от первого входа (100.5) цена так и не ушла."""
    (t,) = run_events([(T0, 1), (T0 + 1 * M, 1)], AVG_BARS, ONE, 2.0, fee=0.0, slip=0.0, pyramid=AVG, be_move=0.5)
    avg = 20 / (10 / 100 + 10 / 99)
    assert t["avg"] and t["reason"] == "BE" and t["exit"] == pytest.approx(avg) and t["be_ts"] == T0 + 2 * M


def test_an_averaged_position_without_the_option_hits_the_stop():
    (t,) = run_events([(T0, 1), (T0 + 1 * M, 1)], AVG_BARS, ONE, 2.0, fee=0.0, slip=0.0, pyramid=AVG)
    assert t["reason"] == "SL" and t["be_ts"] is None


# ---------------- через run_backtest и кеш расчётов ----------------
def make_run(**kw):
    from test_runcache import make
    return make(**kw)


def key(eff):
    return runcache.make_key(eff, "a", None, "BTC")


def test_the_cache_key_of_existing_configs_is_not_changed_by_the_new_field():
    eff = {"sl_pct": 1.0, "leverage": 3}
    assert key(eff) == key({**eff, "be_after_move_pct": None}) == key({**eff, "be_after_move_pct": 0}) == key({**eff, "be_after_move_pct": 0.0})
    assert key({**eff, "be_after_move_pct": 0.5}) != key(eff) and key({**eff, "be_after_move_pct": 0.5}) != key({**eff, "be_after_move_pct": 0.6})


def test_run_backtest_applies_the_option_and_the_snapshot_path_gives_the_same_result(tmp_path, monkeypatch):
    from test_runcache import FakeStore, make
    sigs, candles = make()
    defaults = load_settings().defaults
    base = {"top_enabled": False, "sl_pct": 0.3, "tps": [{"pct": 5, "share": 100}], "side": "both"}

    def run(params, cache, store):
        monkeypatch.setenv("RESULT_CACHE", "on" if cache else "off")
        return service.run_backtest(store, defaults, BacktestParams(**{**base, **params}), now_ms=0)

    off = run({}, False, FakeStore(tmp_path / "a", sigs, candles))
    on = run({"be_after_move_pct": 0.2}, False, FakeStore(tmp_path / "b", sigs, candles))
    assert off["params"].get("be_after_move_pct") in (None, 0)
    assert on["params"]["be_after_move_pct"] == 0.2
    reasons = lambda r: {t["reason"] for t in r["trades"]}
    assert "BE" in reasons(on) and "BE" not in reasons(off)
    assert [t["be_ts"] is not None for t in on["trades"] if t["reason"] == "BE"] == [True] * sum(t["reason"] == "BE" for t in on["trades"])
    # снимок прошлого расчёта на дописанных данных даёт то же, что расчёт с нуля
    store = FakeStore(tmp_path / "c", sigs[:600], candles[:len(candles) - 1500])
    run({"be_after_move_pct": 0.2}, True, store)
    store.sigs, store.candles_ = sigs, candles
    cached = run({"be_after_move_pct": 0.2}, True, store)
    assert json.dumps(cached, sort_keys=True, default=str) == json.dumps(on, sort_keys=True, default=str)


# ---------------- API ----------------
from test_api import client  # noqa: E402,F401


def test_api_defaults_have_the_option_off_and_the_backtest_accepts_it(client):
    d = client.get("/api/config").json()["defaults"]
    assert d["be_after_move_pct"] is None
    j = client.post("/api/backtest", json={"side": "long", "sl_pct": 1.0, "tps": [{"pct": 50, "share": 100}], "be_after_move_pct": 0.1}).json()
    assert j["params"]["be_after_move_pct"] == 0.1
    assert client.post("/api/backtest", json={"be_after_move_pct": -1}).status_code == 422
    assert client.post("/api/backtest", json={"be_after_move_pct": 101}).status_code == 422
    assert client.post("/api/backtest", json={"be_after_move_pct": 0}).status_code == 200            # 0 — выключено


def test_a_config_with_the_option_cannot_be_added_to_the_monitor_or_the_bot():
    from app import botconfigs
    from app.config import load_settings

    s = load_settings()
    base = {"symbol": "BTC/USDT:USDT", "source": s.default_source, "side": "long"}
    botconfigs.validate(base, s.defaults)                                    # без параметра — как обычно
    botconfigs.validate({**base, "be_after_move_pct": None}, s.defaults)
    botconfigs.validate({**base, "be_after_move_pct": 0}, s.defaults)
    with pytest.raises(botconfigs.ConfigError, match="только в бэктесте"):
        botconfigs.validate({**base, "be_after_move_pct": 0.5}, s.defaults)
