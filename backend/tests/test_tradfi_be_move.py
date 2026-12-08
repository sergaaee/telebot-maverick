"""TradFi: «В безубыток после движения» (breakevenMove) — стоп уходит на цену входа, когда цена прошла X % в пользу позиции, не дожидаясь тейка. Только бэктест.
Порядок цен внутри минуты неизвестен: стоп, достигнутый в той же минуте, что и уровень переноса, срабатывает раньше (ambiguous);
минута дошла до уровня и вернулась ко входу — безубыток."""
import math
from types import SimpleNamespace

import pytest

from app.tradfi import engine as E
from app.tradfi import notify
from app.tradfi.service import be_ts
from app.tradfi.store import Minutes
from test_tradfi_api import GOLD, MINUTES, S0, exit_, gold_closes, make_client, make_db, params, post
from test_tradfi_notify import World


def candles(rows, step=60, start=0):
    m = Minutes()
    for i, (o, h, l, c) in enumerate(rows):
        m.start.append(start + i * step)
        m.end.append(start + (i + 1) * step)
        m.o.append(o), m.h.append(h), m.l.append(l), m.c.append(c)
    return m


def flat(n, price=100.0):
    return [(price, price, price, price)] * n


E0 = (100, 100, 100, 100)                      # свеча сигнала: вход по закрытию, цена 100


def run(rows, side=1, takes=((2, 1.0),), stop=1, move=0.5, **kw):
    """Сделка по закрытию свечи 0 (цена 100): стоп 1 %, тейк 2 %, перенос после движения на 0,5 % (уровень 100,5 / 99,5 у шорта)."""
    return E.run_trade(candles(rows), 0, side, [{"pct": p, "share": s} for p, s in takes], stop, be_move=move, **kw)


def seen(trade):
    return [(f.index, f.reason, f.take, round(f.price, 6), round(f.share, 6)) for f in trade.fills]


# ---------- движок ----------
def test_a_long_returns_to_the_entry_after_the_move_and_is_closed_at_breakeven():
    rows = [E0, (100.1, 100.6, 100.1, 100.5), (100.5, 100.5, 99.8, 100.0)]            # 1: дошла до 100,5 (стоп → 100); 2: ушла ниже входа
    t = run(rows)
    assert seen(t) == [(2, "breakeven", None, 100.0, 1.0)] and t.be_index == 1 and t.exit_index == 2 and t.ambiguous is False
    t = run(rows, move=None)                                                          # без переноса: стоп 99 не задет, сделка висит
    assert t.fills == [] and t.exit_index == math.inf and t.be_index is None


def test_a_short_mirrors_the_long():
    rows = [E0, (99.9, 99.9, 99.4, 99.5), (99.5, 100.2, 99.5, 100.0)]
    t = run(rows, side=-1)
    assert seen(t) == [(2, "breakeven", None, 100.0, 1.0)] and t.be_index == 1 and t.ambiguous is False
    assert run(rows, side=-1, move=None).fills == []


def test_without_reaching_the_level_nothing_changes():
    rows = [E0, (100, 100.4, 99.8, 100.2), (100.2, 100.3, 98.9, 99.0)]               # максимум 100,4 < 100,5: стоп 99 — обычный
    with_move, without = run(rows), run(rows, move=None)
    assert seen(with_move) == seen(without) == [(2, "stop", None, 99.0, 1.0)]
    assert with_move.be_index is None and with_move.ambiguous is False and without.ambiguous is False


def test_a_zero_move_is_the_same_as_none():
    rows = [E0, (100.1, 100.6, 100.1, 100.5), (100.5, 100.5, 99.8, 100.0)]
    assert run(rows, move=0).fills == [] and run(rows, move=0).be_index is None


def test_a_candle_opening_beyond_the_level_moves_the_stop_at_once():
    rows = [E0, (100.7, 100.9, 99.9, 100.2)]                                           # открылась выше 100,5; внутри свечи цена дошла до входа
    t = run(rows)
    assert seen(t) == [(1, "breakeven", None, 100.0, 1.0)] and t.be_index == 1 and t.ambiguous is False


def test_one_candle_reaching_both_the_stop_and_the_level_takes_the_stop_and_is_flagged():
    t = run([E0, (100, 100.6, 98.9, 100)])
    assert seen(t) == [(1, "stop", None, 99.0, 1.0)] and t.ambiguous is True and t.be_index is None
    s = run([E0, (100, 101.1, 99.4, 100)], side=-1)                                    # шорт: стоп 101, уровень 99,5
    assert seen(s) == [(1, "stop", None, 101.0, 1.0)] and s.ambiguous is True


def test_a_candle_that_reached_the_level_and_closed_back_at_the_entry_is_breakeven():
    t = run([E0, (100.1, 100.6, 99.95, 99.97)])                                        # закрылась ниже входа: перенос и выход по входу
    assert seen(t) == [(1, "breakeven", None, 100.0, 1.0)] and t.ambiguous is False and t.be_index == 1
    t = run([E0, (100.2, 100.6, 99.8, 100.4)])                                         # закрылась выше, но заходила под вход — что раньше, неизвестно
    assert seen(t) == [(1, "breakeven", None, 100.0, 1.0)] and t.ambiguous is True
    t = run([E0, (100.2, 100.6, 100.1, 100.4), (100.4, 100.4, 100.2, 100.3)])         # не заходила под вход: сделка висит со стопом на входе
    assert t.fills == [] and t.be_index == 1 and t.exit_index == math.inf


def test_the_move_also_protects_the_rest_after_a_partial_take_and_works_with_one_take():
    rows = [E0, (100.1, 101.2, 100.1, 101.0), (101.0, 101.0, 99.9, 100.0)]
    t = run(rows, takes=((1, 0.5), (2, 0.5)))                                          # тейк 1 % и перенос 0,5 % в одной свече; остаток вышел по входу
    assert seen(t) == [(1, "take", 1, 101.0, 0.5), (2, "breakeven", None, 100.0, 0.5)] and t.be_index == 1
    assert [f.reason for f in run(rows, takes=((1, 0.5), (2, 0.5)), move=None).fills] == ["take"]            # без переноса остаток не закрыт
    one = run([E0, (100.1, 101.2, 100.1, 101.0)], takes=((1, 1.0),))                   # единственный тейк исполнен: переносить нечего
    assert seen(one) == [(1, "take", 1, 101.0, 1.0)] and one.be_index is None


def test_the_move_and_the_breakeven_after_the_first_take_do_not_conflict():
    rows = [E0, (100.1, 100.6, 100.1, 100.5), (100.5, 101.2, 100.5, 101.1), (101.1, 101.1, 99.9, 100.0)]
    t = run(rows, takes=((1, 0.5), (2, 0.5)), breakeven=True)                          # перенос по движению раньше тейка: свеча 1
    assert t.be_index == 1 and seen(t) == [(2, "take", 1, 101.0, 0.5), (3, "breakeven", None, 100.0, 0.5)]
    t = run(rows, takes=((1, 0.5), (2, 0.5)), breakeven=True, move=2)                  # уровень 2 % выше первого тейка: стоп уже перенесён тейком
    assert t.be_index is None and [f.reason for f in t.fills] == ["take", "breakeven"]


def test_the_candle_of_a_limit_fill_does_not_count_for_the_move():
    rows = [E0, (100.3, 100.8, 99.9, 100.2), (100.2, 100.3, 100.0, 100.1), (100.1, 100.1, 98.9, 99.0)]
    t = E.run_trade(candles(rows), 0, 1, [{"pct": 2, "share": 1.0}], 1, be_move=0.5, fill=(1, 100.0, False))
    assert t.be_index is None and seen(t) == [(3, "stop", None, 99.0, 1.0)]            # максимум свечи исполнения 100,8 перенос не включил


def test_simulate_passes_the_move_from_the_exit_settings():
    exit_cfg = {"takes": [{"pct": 2.0, "share": 1.0}], "stop": 1.0, "breakeven": False, "move": 0.5}
    plain = {**exit_cfg, "move": None}
    rows = [E0, (100.1, 100.6, 100.1, 100.5), (100.5, 100.5, 99.8, 100.0)] + flat(3, 100.0)
    base = {"fee": 0.0, "deposit": 1000.0, "share": 10.0, "leverage": 10.0, "compound": False, "maintenance": E.maintenance_for(25),
            "limits": {1: math.inf, -1: math.inf}, "weekend": {"noEntry": False, "close": False}}
    trades, _ = E.simulate(candles(rows), [(0, 1)], {**base, "exits": {1: exit_cfg, -1: exit_cfg}})
    assert [f.reason for f in trades[0].fills] == ["breakeven"] and trades[0].be_index == 1 and trades[0].pnl == pytest.approx(0.0)
    trades, _ = E.simulate(candles(rows), [(0, 1)], {**base, "exits": {1: plain, -1: plain}})
    assert trades[0].fills == [] and trades[0].be_index is None


# ---------- поле выхода ----------
def test_the_move_field_is_parsed_per_side():
    base = {"takeCount": "1", "take": "1", "stop": "1", "shares": {"1": ["100"]}}
    move = lambda v: E.parse_exit({**base, "breakevenMove": v})
    assert move("")["value"]["move"] is None and move("0")["value"]["move"] is None and move("  ")["value"]["move"] is None
    assert E.parse_exit(base)["value"]["move"] is None                                  # поля нет вообще (старые настройки)
    assert move("0,5")["value"]["move"] == 0.5 and move("1.25")["value"]["move"] == 1.25
    for bad in ("abc", "-1", "1e999", "1_0"):
        got = move(bad)
        assert got["value"] is None and "В безубыток после движения" in got["problem"], bad
    assert E.DEFAULT_EXIT["breakevenMove"] == ""


def test_the_time_of_the_move_is_the_earliest_of_the_first_take_and_the_price_move():
    m = candles(flat(10), step=60, start=1000)
    fills = [{"label": "TP1", "ts": 1_300_000}, {"label": "SL", "ts": 1_500_000}]
    trade = lambda be_index: SimpleNamespace(be_index=be_index)
    assert be_ts(trade(None), fills, True, m) == 1_300_000 and be_ts(trade(None), fills, False, m) is None
    assert be_ts(trade(2), fills, False, m) == (1000 + 2 * 60) * 1000                    # перенос по движению
    assert be_ts(trade(2), fills, True, m) == (1000 + 2 * 60) * 1000                     # он раньше тейка
    assert be_ts(trade(9), fills, True, m) == 1_300_000                                  # тейк раньше
    assert be_ts(trade(None), [], True, m) is None


# ---------- API ----------
@pytest.fixture()
def client(tmp_path, monkeypatch):
    return make_client(tmp_path, monkeypatch)


def test_backtest_api_moves_the_stop_and_the_chart_gets_the_time_of_the_move(client):
    closes = gold_closes()
    for i in range(125, 200):
        closes[i] = 100.6                                                            # лонг входит по 100 на минуте 119; с 125-й цена 100,6 — выше уровня 0,5 %
    for i in range(200, 300):
        closes[i] = 99.9                                                             # потом возвращается под вход, но стоп 1 % (99) не задет
    path = client.app.state.settings.tradfi_db
    path.unlink()
    make_db(path, closes=closes)
    long_exit = lambda **kw: {"long": exit_(2, 1, **kw), "short": exit_(2, 1)}
    s, plain = post(client, tradfi={"exits": long_exit()})
    s2, moved = post(client, tradfi={"exits": long_exit(breakevenMove="0.5")})
    assert s == s2 == 200
    a, b = plain["trades"][0], moved["trades"][0]
    assert a["fills"][0]["label"] != "BE" and a["be_ts"] is None and a["be"] is False                      # без поля — как раньше
    assert b["reason"] == "BE" and b["exit"] == pytest.approx(100.0) and b["fills"][0]["label"] == "BE"
    assert b["be_ts"] == (S0 + 125 * 60) * 1000 and b["exit_ts"] == (S0 + 200 * 60) * 1000 and b["pnl_usd"] == pytest.approx(-1.0)        # только комиссия 0,1 % от 1000 $
    assert moved["stats"]["total"]["be"] >= 1
    s3, blank = post(client, tradfi={"exits": long_exit(breakevenMove="")})
    assert blank["trades"] == plain["trades"]                                        # пустое поле — выключено, результат тот же


def test_backtest_api_rejects_a_broken_move(client):
    s, r = post(client, tradfi={"exits": {"long": exit_(1, 1, breakevenMove="abc"), "short": exit_(2, 1)}})
    assert s == 422 and "В безубыток после движения" in r["detail"]
    s, r = post(client, tradfi={"exits": {"long": exit_(1, 1), "short": exit_(2, 1, breakevenMove="-2")}})
    assert s == 422 and "В безубыток после движения" in r["detail"]


# ---------- сигналы и автоторговля ----------
def test_telegram_signals_and_autotrade_refuse_the_move(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    exits = {"long": exit_(1, 1, breakevenMove="0.5"), "short": exit_(2, 1)}
    with pytest.raises(notify.Refused) as e:
        world.subscribe(tradfi={"exits": exits})
    assert e.value.status == 422 and "только в бэктесте" in str(e.value) and "В безубыток после движения" in str(e.value)
    exits = {"long": exit_(1, 1), "short": exit_(2, 1, breakevenMove="1")}                # любая из сторон
    with pytest.raises(notify.Refused):
        world.subscribe(tradfi={"exits": exits})
    world.subscribe(tradfi={"exits": {"long": exit_(1, 1, breakevenMove="0"), "short": exit_(2, 1, breakevenMove="")}})       # 0 и пусто — не включено
