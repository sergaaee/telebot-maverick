"""Режим TradFi: движок (app/tradfi/engine.py, week.py) — отдельные правила и сверка с JS-эталоном tradfi_smart на случайных сценариях."""
import json
import math
import shutil
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.tradfi import engine as E
from app.tradfi import week
from app.tradfi.store import Minutes, Snapshot
from tradfi_scenarios import DEPTHS, MAX_LEVERAGE, TREND_META, make_scenario

REF = Path(__file__).parent / "tradfi_ref"
NODE = shutil.which("node")


def candles(rows, step=60, start=0):
    """Минутные свечи из (open, high, low, close)."""
    m = Minutes()
    for i, (o, h, l, c) in enumerate(rows):
        m.start.append(start + i * step)
        m.end.append(start + (i + 1) * step)
        m.o.append(o), m.h.append(h), m.l.append(l), m.c.append(c)
    return m


def flat(n, price=100.0):
    return [(price, price, price, price)] * n


# ---------- выходные ----------
def test_weekend_boundaries_follow_new_york_time_and_daylight_saving():
    ts = lambda *a: int(datetime(*a, tzinfo=timezone.utc).timestamp())
    # зима (EST, UTC-5): пятница 20:00 = суббота 01:00 UTC, понедельник 00:00 = 05:00 UTC
    assert week.is_weekend(ts(2026, 1, 10, 0, 59)) is False and week.is_weekend(ts(2026, 1, 10, 1, 0)) is True
    assert week.is_weekend(ts(2026, 1, 12, 4, 59)) is True and week.is_weekend(ts(2026, 1, 12, 5, 0)) is False
    # лето (EDT, UTC-4): пятница 20:00 = суббота 00:00 UTC, понедельник 00:00 = 04:00 UTC
    assert week.is_weekend(ts(2026, 7, 10, 23, 59)) is False and week.is_weekend(ts(2026, 7, 11, 0, 0)) is True
    assert week.is_weekend(ts(2026, 7, 13, 3, 59)) is True and week.is_weekend(ts(2026, 7, 13, 4, 0)) is False
    # неделя перехода на летнее время (8 марта 2026): выходные кончаются уже по летнему времени
    assert week.is_weekend(ts(2026, 3, 9, 3, 59)) is True and week.is_weekend(ts(2026, 3, 9, 4, 0)) is False
    # ближайшее начало выходных после момента внутри выходных — следующая неделя
    assert week.next_weekend_start(ts(2026, 1, 11, 12)) == ts(2026, 1, 17, 1, 0)
    assert week.next_weekend_start(ts(2026, 1, 7, 12)) == ts(2026, 1, 10, 1, 0)


def test_new_york_offset_matches_the_time_zone_database():
    zoneinfo = pytest.importorskip("zoneinfo")
    try:
        tz = zoneinfo.ZoneInfo("America/New_York")
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("нет базы часовых поясов")
    start = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp())
    for t in range(start, start + 4 * 366 * 86400, 1800):
        assert week.offset(t) == datetime.fromtimestamp(t, tz).utcoffset().total_seconds(), t


# ---------- настройки ----------
def test_parse_value_follows_the_dashboard_rules():
    assert E.parse_value(None) is None and E.parse_value("  ") is None
    assert E.parse_value(" 1 5,5 ") == 15.5 and E.parse_value(3) == 3.0
    for bad in ("abc", "-1", "1_0", "inf", "nan", "1e400"):
        assert math.isnan(E.parse_value(bad)), bad


def test_old_saved_formats_become_signals_and_per_side_exits():
    old = E.normalize_strategy({"thresholds": {"5": {"hi": "1.8", "lo": ""}, "3": {"hi": "2", "lo": "0,9"}}, "mode": "all",
                                "trade": {"single": True, "take": "4", "stop": "2", "takeCount": "1"}}, "average")
    assert [(s["color"], [(c["depth"], c["op"], c["value"]) for c in s["conditions"]]) for s in old["signals"]] == [
        ("up", [("3", ">=", "2"), ("5", ">=", "1.8")]), ("down", [("3", "<=", "0,9")])]
    assert old["source"] == "average" and "single" not in old["trade"] and old["trade"]["maxLong"] == old["trade"]["maxShort"] == "1"
    assert old["trade"]["exits"]["long"]["take"] == old["trade"]["exits"]["short"]["take"] == "4"      # общие поля достались обеим сторонам
    assert old["trade"]["exits"]["long"] is not old["trade"]["exits"]["short"]
    each = E.normalize_strategy({"thresholds": {"5": {"hi": "1.8"}, "3": {"hi": "2"}}}, "snapshot")
    assert len(each["signals"]) == 2                                                                   # без mode=all каждое условие — отдельный сигнал
    new = E.normalize_strategy({"trade": {"single": False}, "source": "l4", "incomplete": 1, "trend": {"long": {"periods": [10]}}}, "snapshot")
    assert new["trade"]["maxLong"] == new["trade"]["maxShort"] == "" and new["source"] == "l4" and new["incomplete"] is True
    assert new["trend"]["long"] == {"direction": "above", "periods": [10], "frames": []} and new["trend"]["short"]["direction"] == "below"
    assert len(E.normalize_strategy({}, "average")["signals"]) == 2


def test_exit_and_trade_fields_are_validated_like_the_dashboard():
    base = dict(E.DEFAULT_EXIT, takeCount="2", take="1", take2="2", stop="1", breakeven=True)
    ok = E.parse_exit(base)
    assert ok["problem"] == "" and ok["value"]["breakeven"] is True
    assert ok["value"]["takes"] == [{"pct": 1.0, "share": 0.5}, {"pct": 2.0, "share": 0.5}]
    assert E.parse_exit({**base, "takeCount": "1"})["value"]["breakeven"] is False                    # безубыток нужен минимум 2 тейка
    for patch, text in [({"take2": "1"}, "дальше предыдущего"), ({"take": "0"}, "больше нуля"), ({"stop": ""}, "Стоп-лосс"),
                        ({"shares": {"2": ["60", "30"]}}, "100 %"), ({"takeCount": "4"}, "от 1 до 3")]:
        got = E.parse_exit({**base, **patch})
        assert got["value"] is None and text in got["problem"], patch
    rules = E.trade_rules(25)
    values = E.parse_trade({"fee": "", "deposit": "1000", "share": "100", "leverage": "25", "streakUp": "2", "streakDown": "1.5",
                            "maxLong": "", "maxShort": "0"}, rules)
    assert values == {"fee": 0.0, "deposit": 1000.0, "share": 100.0, "leverage": 25.0, "streakUp": 2.0, "streakDown": None,
                      "maxLong": math.inf, "maxShort": None}
    assert E.parse_trade({"leverage": "26", "share": "0", "deposit": "x"}, rules)["leverage"] is None
    assert E.maintenance_for(25) == pytest.approx(0.02) and E.liquidation_move(1, 10, 0.02) == pytest.approx(100 * (0.1 - 0.02) / 0.98)


# ---------- стрелки, серии, тренд ----------
def snap(time, ratios, ok=None, trend=None):
    s = Snapshot(time, ratios, ok or [True] * len(ratios))
    s.trend = trend if trend is not None else [0] * 25
    return s


def scanner(settings_patch=None, trade=None):
    saved = {"signals": [{"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": "2"}, {"depth": "5", "op": ">", "value": "1.8"}]},
                         {"color": "down", "on": True, "conditions": [{"depth": "5", "op": "<=", "value": "0.9"}]}],
             "trade": trade or {}, **(settings_patch or {})}
    settings = E.normalize_strategy(saved, "average")
    return E.Scanner(settings, DEPTHS, TREND_META, E.trade_rules(MAX_LEVERAGE))


def test_a_rule_needs_all_its_conditions_and_unknown_data_blocks_it():
    sc = scanner()
    r = sc.next(snap(1800, [1, 2.5, 2.0, 1]))
    assert [x.number for x in r["hits"]] == [1] and r["arrows"]["up"]["entry"] and "down" not in r["arrows"]
    r = sc.next(snap(3600, [1, 2.5, 1.5, 1]))                                   # на 5 % условие не выполнено
    assert r["hits"] == [] and r["arrows"] == {} and r["unknown"] is False
    r = sc.next(snap(5400, [1, 2.5, 2.0, 1], ok=[True, True, False, True]))     # на 5 % данные ненадёжны
    assert r["hits"] == [] and r["unknown"] is True
    sc = scanner({"incomplete": True})
    assert sc.next(snap(1800, [1, 2.5, 2.0, 1], ok=[True, True, False, True]))["arrows"]["up"]["entry"] is True
    r = scanner().next(snap(1800, [1, 2.5, None, 1]))                           # нет значения — решить нельзя
    assert r["hits"] == [] and r["unknown"] is True


def test_broken_signals_do_not_work_instead_of_getting_wider():
    sc = scanner({"signals": [
        {"color": "up", "on": False, "conditions": [{"depth": "3", "op": ">", "value": "1"}]},
        {"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": "1"}, {"depth": "5", "op": ">", "value": "x"}]},
        {"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": ""}]},
        {"color": "up", "on": True, "conditions": [{"depth": "9", "op": ">", "value": "1"}]},
        {"color": "down", "on": True, "conditions": [{"depth": "3", "op": "<", "value": "1"}]}]})
    assert [s.state for s in sc.signals] == ["выключен", "ошибка в значении", "нет значений", "нет значений", None]
    assert [r.number for r in sc.active] == [5]
    assert E.describe_rule(sc.signals[4]) == "3 % < 1" and E.describe_rule(sc.signals[1]).startswith("3 % > 1")


def test_streaks_each_and_once_and_a_gap_between_snapshots_breaks_the_series():
    hit, miss = [1, 3, 3, 1], [1, 1, 1, 1]
    times = [1800 * k for k in range(1, 10)]
    plan = [hit, hit, hit, miss, hit, hit, hit, hit, hit]
    for mode, want in (("each", [0, 0, 1, 0, 0, 0, 1, 1, 1]), ("once", [0, 0, 1, 0, 0, 0, 1, 0, 0])):
        sc = scanner(trade={"streakUp": "3", "streakMode": mode})
        got = [int(sc.next(snap(t, r))["arrows"].get("up", {}).get("entry", False)) for t, r in zip(times, plan)]
        assert got == want, mode
    sc = scanner(trade={"streakUp": "2"})
    assert [sc.next(snap(t, hit))["arrows"]["up"]["length"] for t in (1800, 3600, 7200, 9000)] == [1, 2, 1, 2]    # снимка 5400 нет — серия сначала
    assert E.Scanner(E.normalize_strategy({"trade": {"streakUp": "1.5"}}, "average"), DEPTHS, TREND_META, E.trade_rules(25)).required["up"] is None


def test_trend_filter_blocks_arrows_and_breaks_the_series():
    trend = {"long": {"direction": "above", "periods": [10, 20], "frames": ["1h", "1d"]}}
    sc = scanner({"trend": trend}, trade={"streakUp": "2"})
    flags = lambda **d: [d.get(f"{f}{p}", 0) for f in ("1h", "4h", "1d", "1w", "1M") for p in (10, 20, 50, 100, 200)]
    up = [1, 3, 3, 1]
    a = sc.next(snap(1800, up, trend=flags(**{"1h10": 1, "1h20": 1, "1d10": 1, "1d20": 1})))["arrows"]["up"]
    assert a["trend"] is None and a["length"] == 1 and a["entry"] is False
    a = sc.next(snap(3600, up, trend=flags(**{"1h10": 1, "1h20": -1, "1d10": 1, "1d20": 0})))["arrows"]["up"]
    assert a["entry"] is False and a["length"] == 0                                                    # отфильтрованная стрелка не сигнал
    assert a["trend"] == {"against": ["EMA 20 (1h)"], "unknown": ["EMA 20 (1d)"]}
    a = sc.next(snap(5400, up, trend=flags(**{"1h10": 1, "1h20": 1, "1d10": 1, "1d20": 1})))["arrows"]["up"]
    assert a["length"] == 1 and a["entry"] is False                                                    # серия началась заново
    assert sc.peek(snap(7200, up, trend=flags(**{"1h10": 1, "1h20": 1, "1d10": 1, "1d20": 1}))) == [
        {"color": "up", "rules": [sc.signals[0]], "trend": None, "length": 2, "need": 2.0, "entry": True}]
    assert sc.run["up"] == 1                                                                           # peek серию не двигает


def test_entry_minute_requires_a_candle_closing_at_the_snapshot_or_up_to_300_seconds_before():
    end = [60, 120, 180, 1800, 1860]
    assert E.entry_minute(end, 1800) == 3 and E.entry_minute(end, 1860) == 4
    assert E.entry_minute(end, 1900) == 4 and E.entry_minute(end, 2160) == 4 and E.entry_minute(end, 2161) == -1
    assert E.entry_minute(end, 30) == -1 and E.entry_minute([], 100) == -1
    assert E.entry_minute(end, 600) == -1                                                              # ближайшая слева закрылась на 420 с раньше
    assert E.first_ending_at(end, 121) == 2


# ---------- сделка ----------
def trade_on(rows, side=1, takes=((1, 1.0),), stop=1, **kw):
    """Сделка по закрытию свечи 0: цена входа — close первой строки; takes — (pct, share)."""
    return E.run_trade(candles(rows), 0, side, [{"pct": p, "share": s} for p, s in takes], stop, **kw)


def reasons(trade):
    return [(f.index, f.reason, f.take, round(f.price, 6), round(f.share, 6)) for f in trade.fills]


def test_take_and_stop_levels_and_the_gap_rule():
    t = trade_on([(100, 100, 100, 100), (100, 101.5, 99.5, 101)])
    assert reasons(t) == [(1, "take", 1, 101.0, 1.0)] and t.exit_index == 1 and t.ambiguous is False
    t = trade_on([(100, 100, 100, 100), (100, 100.5, 98.9, 99)])
    assert reasons(t) == [(1, "stop", None, 99.0, 1.0)]
    t = trade_on([(100, 100, 100, 100), (98, 99, 97, 98)])                                           # открылась за стопом: исполнение по открытию
    assert reasons(t) == [(1, "stop", None, 98.0, 1.0)]
    t = trade_on([(100, 100, 100, 100), (102, 103, 101, 102)])                                       # открылась за тейком
    assert reasons(t) == [(1, "take", 1, 102.0, 1.0)]
    s = trade_on([(100, 100, 100, 100), (100, 100.5, 99.5, 100), (100, 99.5, 98.5, 99)], side=-1, takes=((1, 1.0),), stop=1)   # шорт: стоп сверху
    assert reasons(s)[0][:2] == (2, "take") and s.stop == pytest.approx(101.0) and s.takes == [pytest.approx(99.0)]


def test_when_one_candle_reaches_both_stop_and_take_the_stop_wins_and_it_is_flagged():
    t = trade_on([(100, 100, 100, 100), (100, 102, 98, 100)])
    assert reasons(t) == [(1, "stop", None, 99.0, 1.0)] and t.ambiguous is True
    t = trade_on([(100, 100, 100, 100), (100, 100.5, 98.5, 100), (100, 102, 100, 101)], stop=1)
    assert t.ambiguous is False and t.fills[0].reason == "stop"


def test_partial_takes_and_breakeven():
    rows = [(100, 100, 100, 100), (100, 101.2, 99.8, 101), (101, 102.2, 100.9, 102), (102, 102.5, 99.9, 100)]
    t = trade_on(rows, takes=((1, 0.5), (2, 0.5)), stop=1, breakeven=False)
    assert reasons(t) == [(1, "take", 1, 101.0, 0.5), (2, "take", 2, 102.0, 0.5)]
    rows = [(100, 100, 100, 100), (100, 101.2, 100.0, 101), (101, 101.5, 99.5, 100.4)]
    t = trade_on(rows, takes=((1, 0.5), (2, 0.5)), stop=1, breakeven=True)
    assert reasons(t) == [(1, "take", 1, 101.0, 0.5), (2, "breakeven", None, 100.0, 0.5)] and t.ambiguous is False
    # свеча взяла тейк и ушла ниже входа, закрылась выше: что было раньше, неизвестно — безубыток засчитан, но помечен
    rows = [(100, 100, 100, 100), (100.2, 101.2, 99.5, 101)]
    t = trade_on(rows, takes=((1, 0.5), (2, 0.5)), stop=1, breakeven=True)
    assert reasons(t) == [(1, "take", 1, 101.0, 0.5), (1, "breakeven", None, 100.0, 0.5)] and t.ambiguous is True
    rows = [(100, 100, 100, 100), (100.6, 101.2, 100.5, 101), (101, 101.9, 100.5, 101.5)] + flat(3, 101.5)
    t = trade_on(rows, takes=((1, 0.5), (2, 0.5)), stop=1, breakeven=True)
    assert t.exit_index == math.inf and [f.reason for f in t.fills] == ["take"]                      # позиция всё ещё открыта


def test_liquidation_comes_first_when_the_stop_is_beyond_it():
    move = E.liquidation_move(1, 25, E.maintenance_for(25))
    assert move == pytest.approx(100 * (0.04 - 0.02) / 0.98)
    t = trade_on([(100, 100, 100, 100), (100, 100, 97, 98)], stop=5, liquidation_pct=move)
    assert [f.reason for f in t.fills] == ["liquidation"] and t.liquidation == pytest.approx(100 * (1 - move / 100))
    t = trade_on([(100, 100, 100, 100), (100, 100, 97, 98)], stop=1, liquidation_pct=move)
    assert [f.reason for f in t.fills] == ["stop"]


def test_reversal_and_weekend_close_use_the_candle_close_after_takes_and_stops_inside_it():
    rows = [(100, 100, 100, 100)] + [(100, 100.2, 99.8, 100)] * 4
    t = trade_on(rows, close_at=2)
    assert reasons(t) == [(2, "reverse", None, 100.0, 1.0)] and t.exit_index == 2
    t = trade_on(rows, close_at=3, weekend_at=2)
    assert [(f.index, f.reason) for f in t.fills] == [(2, "weekend")]
    rows = [(100, 100, 100, 100), (100, 100.5, 99.5, 100), (100, 102, 99.9, 101)]                    # тейк внутри свечи сигнала успел сработать
    assert [f.reason for f in trade_on(rows, close_at=2).fills] == ["take"]


def test_fee_is_taken_from_the_volume_and_a_loss_cannot_exceed_the_margin():
    t = trade_on([(100, 100, 100, 100), (100, 101.5, 99.9, 101)])
    t.margin, t.size = 100.0, 1000.0
    assert E.fill_pnl(t, t.fills[0], 0.0) == pytest.approx(10.0)
    assert E.fill_pnl(t, t.fills[0], 0.2) == pytest.approx(8.0)                                      # 1000 * (1 - 0.2) / 100
    stopped = trade_on([(100, 100, 100, 100), (100, 100, 0.01, 50)], stop=5)
    stopped.margin, stopped.size = 100.0, 1000.0
    assert E.fill_pnl(stopped, stopped.fills[0], 0.0) == pytest.approx(-50.0)                       # стоп 5 % при плече 10 — полмаржи
    liq = trade_on([(100, 100, 100, 100), (100, 100, 80, 80)], stop=50, liquidation_pct=9.0)
    liq.margin, liq.size = 100.0, 1000.0
    assert liq.fills[0].reason == "liquidation" and E.fill_pnl(liq, liq.fills[0], 0.2) == -100.0


# ---------- развороты и депозит ----------
def test_reversals_ignore_minutes_with_entries_in_both_directions():
    got = E.reversal_minutes([(5, 1), (9, -1), (12, 1), (12, -1), (20, -1)])
    assert got == {1: [9, 20], -1: [5]}                                                              # лонг закрывают шорт-входы, шорт — лонг-входы
    assert E.reversal_minutes([]) == {1: [], -1: []}


def sim_params(**kw):
    exit_ = {"takes": [{"pct": 1.0, "share": 1.0}], "stop": 1.0, "breakeven": False}
    base = {"fee": 0.0, "deposit": 1000.0, "share": 10.0, "leverage": 10.0, "compound": False, "maintenance": E.maintenance_for(25),
            "exits": {1: exit_, -1: exit_}, "limits": {1: math.inf, -1: math.inf}, "weekend": {"noEntry": False, "close": False}}
    return {**base, **kw}


def test_limits_cash_and_compounding_decide_which_entries_open():
    rows = flat(2) + [(100, 100, 100, 100)] * 40
    m = candles(rows)
    trades, skipped = E.simulate(m, [(0, 1), (1, 1), (2, -1)], sim_params(limits={1: 1, -1: 1}))
    assert [(t.side, t.entry_index) for t in trades] == [(1, 0), (-1, 2)] and skipped == [(1, 1, "busy")]
    trades, skipped = E.simulate(m, [(0, 1), (1, 1), (2, 1)], sim_params(share=60.0))
    assert len(trades) == 1 and [s[2] for s in skipped] == ["funds", "funds"]                       # маржа второй сделки не помещается в остаток
    assert trades[0].margin == 600.0 and trades[0].size == 6000.0
    trades, skipped = E.simulate(m, [(0, 1), (1, 1)], sim_params(share=60.0, compound=True))
    assert len(trades) == 1 and skipped == [(1, 1, "funds")]                                         # пока первая сделка открыта, счёт тот же
    trades, skipped = E.simulate(m, [(0, 1)], sim_params(deposit=0.05, share=10.0))
    assert trades == [] and skipped == [(1, 0, "funds")]                                             # меньше 0.01 $ маржи


def test_a_closed_position_frees_its_margin_and_adds_its_result_to_the_deposit():
    rows = [(100, 100, 100, 100), (100, 101.5, 99.9, 101)] + flat(3, 101)
    trades, skipped = E.simulate(candles(rows), [(0, 1), (2, 1)], sim_params(share=100.0, compound=True))
    assert skipped == [] and trades[0].margin == 1000.0 and trades[0].pnl == pytest.approx(100.0)    # +1 % от объёма 10 000 $
    assert trades[1].margin == pytest.approx(1100.0)                                                 # вся маржа и результат первой сделки (сложный процент)
    trades, _ = E.simulate(candles(rows), [(0, 1), (2, 1)], sim_params(share=100.0))
    assert trades[1].margin == 1000.0                                                                # без сложного процента — от начального депозита


def test_weekend_rules_skip_entries_and_close_positions_before_the_weekend():
    friday = int(datetime(2026, 1, 9, 20, 0, tzinfo=timezone.utc).timestamp())                       # пятница 15:00 по Нью-Йорку
    n = 12 * 60
    m = candles(flat(n), start=friday)
    sat = (int(datetime(2026, 1, 10, 1, 0, tzinfo=timezone.utc).timestamp()) - friday) // 60       # свеча, закрывающаяся в начале выходных
    assert m.end[sat - 1] == friday + sat * 60
    trades, skipped = E.simulate(m, [(10, 1), (sat + 5, 1)], sim_params(weekend={"noEntry": True, "close": True}))
    assert [(t.entry_index, t.fills[-1].reason, t.fills[-1].index) for t in trades] == [(10, "weekend", sat - 1)]
    assert skipped == [(1, sat + 5, "weekend")]
    trades, _ = E.simulate(m, [(10, 1)], sim_params())
    assert trades[0].exit_index == math.inf                                                          # без закрытия перед выходными позиция остаётся


def test_reversal_signal_closes_a_position_even_when_its_own_entry_is_skipped():
    rows = [(100, 100, 100, 100)] + [(100, 100.1, 99.9, 100)] * 30
    m = candles(rows)
    entries = [(0, 1), (10, -1)]
    only_long = [e for e in entries if e[1] == 1]
    reversals = E.reversal_minutes(entries)
    trades, _ = E.simulate(m, only_long, sim_params(reversals=reversals))
    assert [(f.index, f.reason) for f in trades[0].fills] == [(10, "reverse")]
    trades, _ = E.simulate(m, only_long, sim_params())
    assert trades[0].exit_index == math.inf


def test_statistics_on_a_hand_checked_example():
    rows = [(100, 100, 100, 100), (100, 101.5, 99.9, 101)] + flat(1438 + 1, 101) + [(101, 101, 98.9, 99)] + flat(5, 99)
    m = candles(rows)
    params = sim_params(share=100.0, leverage=1.0)
    result = E.simulate(m, [(0, 1), (1440, 1)], params)           # первая сделка берёт тейк +1 % (+10 $), вторая — стоп −1 % (−10 $)
    summary = E.summarize(m, result, 0, params)
    assert summary["trades"] == 2 and summary["winRate"] == 50.0 and summary["open"] == 0
    assert summary["profitFactor"] == pytest.approx(1.0) and summary["finalEquity"] == pytest.approx(1000.0) and summary["totalReturn"] == pytest.approx(0)
    assert summary["maxDrawdown"] < 0 and summary["takeHits"] == [1, 0, 0] and summary["skipped"] == 0
    assert E.max_drawdown([1000, 1100, 990, 1200], 1000) == pytest.approx(-10.0) and E.max_drawdown([], 5) == 0
    assert E.sharpe([]) is None and E.sharpe([0.01, 0.01]) is None and E.sharpe([0.01, 0.03]) == pytest.approx(0.02 / 0.01 * math.sqrt(365))


# ---------- сверка с JS-эталоном ----------
def _num(value):
    return {"Infinity": math.inf, "-Infinity": -math.inf, "NaN": math.nan}.get(value, value) if isinstance(value, str) else value


def same(a, b, path="$"):
    """Рекурсивное сравнение: числа с допуском 1e-9, остальное точно."""
    a, b = _num(a), _num(b)
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
        assert a == b, f"{path}: {a!r} != {b!r}"
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if math.isnan(a) or math.isnan(b):
            assert math.isnan(a) and math.isnan(b), f"{path}: {a!r} != {b!r}"
        else:
            assert a == b or abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b)), f"{path}: {a!r} != {b!r}"
    elif isinstance(a, dict) and isinstance(b, dict):
        assert set(a) == set(b), f"{path}: ключи {sorted(a)} != {sorted(b)}"
        for key in a:
            same(a[key], b[key], f"{path}.{key}")
    elif isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        assert len(a) == len(b), f"{path}: длина {len(a)} != {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            same(x, y, f"{path}[{i}]")
    else:
        assert a == b, f"{path}: {a!r} != {b!r}"


def run_js(sc):
    m = sc["minutes"]
    task = {
        "saved": sc["saved"], "source": "average", "maxLeverage": MAX_LEVERAGE, "depths": DEPTHS, "trend": TREND_META, "fee": sc["fee"],
        "book": [{"time": s.time, "ratios": s.ratios, "ok": s.ok, "trend": s.trend} for s in sc["book"]],
        "minutes": {"end": list(m.end), "open": list(m.o), "high": list(m.h), "low": list(m.l), "close": list(m.c)}, "probes": sc["probes"],
    }
    done = subprocess.run([NODE, "run.mjs"], input=json.dumps(task), capture_output=True, text=True, cwd=REF, timeout=300)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def py_view(sc, comp):
    """Расчёт Python в виде, который печатает run.mjs."""
    out = {
        "params": comp.params is not None, "active": [r.number for r in comp.scanner.active],
        "required": comp.scanner.required,
        "arrows": [{"time": s.time, "hits": [r.number for r in res["hits"]], "unknown": res["unknown"], "arrows": res["arrows"]} for s, res in comp.found],
        "entries": [list(e) for e in comp.entries],
        "timeOf": sorted([i, side, t] for (i, side), t in comp.time_of.items()), "missing": comp.missing, "from": comp.first_time,
        "rows": None, "reversals": comp.reversals and {str(k): v for k, v in comp.reversals.items()},
        "weekend": [[t, week.is_weekend(t), week.next_weekend_start(t)] for t in sc["probes"]],
    }
    if comp.rows:
        out["start"] = comp.start
        out["rows"] = {}
        m = sc["minutes"]
        for name, (trades, skipped) in comp.rows.items():
            equity = E.equity_curve(m, trades, comp.start, comp.params["deposit"])
            balance = E.balance_curve(m, trades, comp.start, comp.params["deposit"])
            out["rows"][name] = {
                "trades": [{"side": t.side, "entryIndex": t.entry_index, "entry": t.entry, "takes": t.takes, "stop": t.stop, "liquidation": t.liquidation,
                            "exitIndex": t.exit_index, "ambiguous": t.ambiguous, "margin": t.margin, "size": t.size, "pnl": t.pnl,
                            "fills": [{k: v for k, v in (("index", f.index), ("price", f.price), ("share", f.share), ("reason", f.reason),
                                                         ("take", f.take), ("pnl", f.pnl)) if not (k == "take" and v is None)} for f in t.fills]}
                           for t in trades],
                "skipped": [{"side": s[0], "entryIndex": s[1], "reason": s[2]} for s in skipped],
                "summary": E.summarize(m, (trades, skipped), comp.start, comp.params, equity),
                "equityTail": equity[-5:], "balanceTail": balance[-5:],
            }
    return out


def normalize_js(js):
    """Порядок timeOf в JS — по снимкам (в каждом сначала лонг), в Python сравниваем отсортированным."""
    js["timeOf"] = sorted(js["timeOf"])
    return js


SEEDS = [*range(40), *range(100, 120)]          # с 100-го — «жёсткие» сценарии: частые развороты, закрытие перед выходными, ликвидации


@pytest.mark.skipif(NODE is None, reason="нет Node.js для запуска JS-эталона")
@pytest.mark.parametrize("seed", SEEDS)
def test_python_engine_matches_the_javascript_reference(seed):
    sc = make_scenario(seed, hard=seed >= 100)
    js = normalize_js(run_js(sc))
    comp = E.compute(sc["saved"], sc["book"], DEPTHS, TREND_META, sc["minutes"], MAX_LEVERAGE, "average", fee=sc["fee"])
    same(py_view(sc, comp), js)


@pytest.mark.skipif(NODE is None, reason="нет Node.js для запуска JS-эталона")
def test_the_random_scenarios_exercise_every_kind_of_exit_and_skip():
    """Если сценарии ничего не открывают, сверка ничего не доказывает: проверяем, что встречаются все исходы."""
    seen = Counter()
    for seed in SEEDS:
        sc = make_scenario(seed, hard=seed >= 100)
        comp = E.compute(sc["saved"], sc["book"], DEPTHS, TREND_META, sc["minutes"], MAX_LEVERAGE, "average", fee=sc["fee"])
        seen["scenarios_with_params"] += comp.params is not None
        seen["missing"] += comp.missing > 0
        for trades, skipped in ([comp.rows["total"]] if comp.rows else []):
            seen["trades"] += len(trades)
            seen["open"] += sum(t.pnl is None for t in trades)
            seen["ambiguous"] += sum(t.ambiguous for t in trades)
            seen["short"] += sum(t.side < 0 for t in trades)
            for t in trades:
                for f in t.fills:
                    seen[f.reason if f.take is None else f"take{f.take}"] += 1
            for s in skipped:
                seen["skip_" + s[2]] += 1
    needed = ["trades", "short", "take1", "take2", "stop", "breakeven", "liquidation", "reverse", "weekend", "ambiguous", "open",
              "skip_busy", "skip_funds", "skip_weekend", "missing", "scenarios_with_params"]
    assert all(seen[k] > 0 for k in needed), {k: seen[k] for k in needed}
