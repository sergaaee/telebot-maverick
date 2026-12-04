"""TradFi: вход лимитным ордером вместо рынка (engine.limit_order / run_trade(fill=…) / simulate(params.limit)).

Цена сигнала — закрытие свечи 0 (100). Лимитка на откат 0.5 %: лонг ждёт 99.5, шорт 100.5; по ходу цены — наоборот. Стоп и тейк — 1 % от цены ИСПОЛНЕНИЯ.
"""
import math
from datetime import datetime, timezone

import pytest

from app.tradfi import engine as E
from test_tradfi_engine import candles, flat, sim_params

LONG, SHORT = 1, -1


def lim(**kw):
    return {"pct": 0.5, "dir": "pullback", "ttl": 4.0, **kw}


def run(rows, entries=((0, LONG),), limit=None, **kw):
    m = candles(rows)
    return m, *E.simulate(m, list(entries), sim_params(limit=limit or lim(), **kw))


def rows_with(*extra, pre=2):
    """Свеча сигнала (закрытие 100), pre спокойных свечей и затем extra."""
    return flat(1) + flat(pre) + list(extra) + flat(5)


# ---------- уровень и исполнение ----------
def test_pullback_long_fills_at_the_level_and_levels_are_counted_from_the_fill_price():
    m, trades, skipped = run(rows_with((100, 100.2, 99.4, 99.8), (99.8, 100.6, 99.7, 100.5)))
    assert skipped == [] and len(trades) == 1
    t = trades[0]
    assert (t.entry_index, t.fill_index, t.open_index) == (0, 3, 3) and t.entry == pytest.approx(99.5) and t.ref == 100 and t.limit_level == pytest.approx(99.5)
    assert t.takes[0] == pytest.approx(99.5 * 1.01) and t.stop == pytest.approx(99.5 * 0.99)
    assert [(f.index, f.reason, round(f.price, 6)) for f in t.fills] == [(4, "take", round(99.5 * 1.01, 6))] and t.ambiguous is False
    assert t.pnl == pytest.approx(10.0)                                                                  # 1 % от объёма 1000 $ (маржа 100 × плечо 10)


def test_a_candle_that_opens_beyond_the_level_fills_at_the_open():
    m, trades, _ = run(rows_with((99.0, 99.2, 98.9, 99.1)))
    assert trades[0].entry == 99.0 and trades[0].fill_index == 3
    m, trades, _ = run(rows_with((100.9, 101.0, 100.6, 100.8)), entries=[(0, SHORT)])               # шорт: уровень 100.5, открылась выше — по открытию
    assert trades[0].entry == 100.9 and trades[0].side == SHORT


def test_pullback_short_waits_above_and_breakout_orders_use_the_opposite_side():
    rows = rows_with((100, 100.3, 99.6, 100), (100, 100.6, 99.9, 100.2))
    m, trades, _ = run(rows, entries=[(0, SHORT)])
    assert trades[0].fill_index == 4 and trades[0].entry == pytest.approx(100.5)                              # high 100.3 уровня 100.5 не достиг, 100.6 — достиг
    m, trades, _ = run(rows, limit=lim(dir="breakout"))                                                 # по ходу: лонг ждёт 100.5 сверху
    assert trades[0].fill_index == 4 and trades[0].entry == pytest.approx(100.5) and trades[0].limit_level == pytest.approx(100.5)
    m, trades, _ = run(rows_with((100, 100.3, 99.4, 100)), entries=[(0, SHORT)], limit=lim(dir="breakout"))
    assert trades[0].fill_index == 3 and trades[0].entry == pytest.approx(99.5)                               # шорт по ходу — ниже цены сигнала
    m, trades, _ = run(rows_with((101.0, 101.2, 100.9, 101.1)), limit=lim(dir="breakout"))             # гэп вверх: исполнение по открытию, хуже уровня
    assert trades[0].entry == 101.0


def test_takes_do_not_count_in_the_fill_candle_but_the_stop_does():
    m, trades, _ = run(rows_with((100, 101.5, 99.4, 101.2)))                                            # тейк 100.495 внутри свечи исполнения — не засчитан
    t = trades[0]
    assert t.fill_index == 3 and t.exit_index == math.inf and t.fills == [] and t.pnl is None
    m, trades, _ = run(rows_with((100, 100.1, 98.0, 99.0)))                                             # на откат стоп (98.505) ниже входа — он сработал после входа
    t = trades[0]
    assert [(f.index, f.reason, round(f.price, 3)) for f in t.fills] == [(3, "stop", 98.505)] and t.ambiguous is False
    assert t.pnl == pytest.approx(-10.0)
    m, trades, _ = run(rows_with((100, 101.0, 99.0, 100.2)), limit=lim(dir="breakout"))                 # по ходу цены минимум мог быть раньше входа: стоп 99.495
    t = trades[0]
    assert t.fills[0].reason == "stop" and t.ambiguous is True


def test_equity_counts_the_open_position_from_the_fill_candle():
    rows = rows_with((100, 100.2, 99.4, 99.9), (99.9, 100.0, 99.8, 99.9))
    m, trades, _ = run(rows)
    eq = E.equity_curve(m, trades, 0, 1000.0)
    assert eq[2] == 1000.0 and eq[3] == pytest.approx(1000 + 1000 * (99.9 - 99.5) / 99.5)               # на закрытии свечи исполнения позиция уже переоценена
    bal = E.balance_curve(m, trades, 0, 1000.0)
    assert bal[3] == 1000.0


# ---------- срок, места и маржа ----------
def test_an_order_not_filled_within_the_ttl_is_skipped_and_the_fill_after_it_does_not_count():
    dip = (100, 100.2, 99.0, 99.5)
    params = sim_params(limit=lim(ttl=5 / 60))                       # срок 5 минут от закрытия свечи сигнала (60 с): до 360 с включительно
    trades, skipped = E.simulate(candles(flat(6) + [dip] + flat(5)), [(0, LONG)], params)
    assert trades == [] and skipped == [(1, 0, "limit")]             # свеча 6 закрывается в 420 с — уже после срока
    trades, skipped = E.simulate(candles(flat(5) + [dip] + flat(5)), [(0, LONG)], params)
    assert len(trades) == 1 and trades[0].fill_index == 5 and skipped == []   # свеча 5 закрывается ровно в срок (360 с): исполняется


def test_unfilled_order_keeps_its_place_and_margin_until_it_expires():
    rows = flat(40)
    m = candles(rows)
    params = sim_params(limit=lim(ttl=10 / 60), limits={1: 1, -1: 1})
    trades, skipped = E.simulate(m, [(0, LONG), (5, LONG), (15, LONG)], params)
    assert skipped == [(1, 0, "limit"), (1, 5, "busy"), (1, 15, "limit")]                              # ордер от 0 живёт до свечи 10; к 15-й место свободно
    trades, skipped = E.simulate(m, [(0, LONG), (5, LONG)], sim_params(limit=lim(ttl=10 / 60), share=60.0))
    assert [s[2] for s in skipped] == ["limit", "funds"]                                               # маржа ждущего ордера зарезервирована
    trades, skipped = E.simulate(m, [(0, LONG), (5, SHORT)], sim_params(limit=lim(ttl=10 / 60), limits={1: 1, -1: 1}))
    assert [s[2] for s in skipped] == ["limit", "limit"]                                                # ордер на другую сторону место не занимает


def test_data_ending_before_the_deadline_leaves_the_order_pending_and_it_is_not_counted_as_skipped():
    m = candles(flat(20))
    trades, skipped = E.simulate(m, [(5, LONG)], sim_params(limit=lim(ttl=4.0)))
    assert trades == [] and skipped == [(1, 5, "pending")]
    assert E.summarize(m, (trades, skipped), 0, sim_params(limit=lim()))["skipped"] == 0
    trades, skipped = E.simulate(m, [(5, LONG), (8, LONG)], sim_params(limit=lim(ttl=4.0), limits={1: 1, -1: 1}))
    assert skipped == [(1, 5, "pending"), (1, 8, "busy")]                                              # ждущий ордер занимает место бессрочно


def test_the_opposite_signal_cancels_a_pending_order_only_with_reversals():
    rows = flat(30)
    m = candles(rows)
    entries = [(0, LONG), (10, SHORT)]
    trades, skipped = E.simulate(m, entries, sim_params(limit=lim(ttl=4.0), reversals=E.reversal_minutes(entries)))
    assert skipped == [(1, 0, "cancel"), (-1, 10, "pending")] and trades == []
    trades, skipped = E.simulate(m, entries, sim_params(limit=lim(ttl=4.0)))                          # без reverse стороны независимы: обе ждут
    assert skipped == [(1, 0, "pending"), (-1, 10, "pending")]
    # исполненный до сигнала ордер закрывается обратным сигналом по закрытию его свечи, как обычная позиция
    rows = flat(3) + [(100, 100.1, 99.4, 99.8)] + flat(30)
    entries = [(0, LONG), (10, SHORT)]
    trades, skipped = E.simulate(candles(rows), entries, sim_params(limit=lim(ttl=4.0), reversals=E.reversal_minutes(entries)))
    assert trades[0].fill_index == 3 and [(f.index, f.reason) for f in trades[0].fills] == [(10, "reverse")]


def test_reverse_signal_in_the_fill_candle_closes_at_its_close():
    rows = flat(3) + [(100, 100.1, 99.4, 99.8)] + flat(10)
    entries = [(0, LONG), (3, SHORT)]
    trades, skipped = E.simulate(candles(rows), entries, sim_params(limit=lim(), reversals=E.reversal_minutes(entries)))
    long_trade = trades[0]
    assert long_trade.side == LONG and long_trade.fill_index == 3 and [(f.index, f.reason, f.price) for f in long_trade.fills] == [(3, "reverse", 99.8)]


def test_orders_do_not_live_into_the_weekend_when_entries_or_positions_are_restricted():
    friday = int(datetime(2026, 1, 9, 20, 0, tzinfo=timezone.utc).timestamp())                         # пятница 15:00 по Нью-Йорку, выходные с 01:00 UTC субботы
    n = 12 * 60
    rows = flat(n)
    rows[400] = (100, 100.2, 99.0, 99.5)                                                                # минута 400 после пятничных 20:00 UTC — это уже суббота
    m = candles(rows, start=friday)
    sat = (int(datetime(2026, 1, 10, 1, 0, tzinfo=timezone.utc).timestamp()) - friday) // 60
    assert 400 > sat
    trades, skipped = E.simulate(m, [(sat - 30, LONG)], sim_params(limit=lim(ttl=24.0), weekend={"noEntry": True, "close": False}))
    assert trades == [] and skipped == [(1, sat - 30, "limit")]
    trades, skipped = E.simulate(m, [(sat - 30, LONG)], sim_params(limit=lim(ttl=24.0), weekend={"noEntry": False, "close": True}))
    assert trades == [] and skipped == [(1, sat - 30, "limit")]
    trades, skipped = E.simulate(m, [(sat - 30, LONG)], sim_params(limit=lim(ttl=24.0)))               # без ограничений ордер живёт и в выходные
    assert len(trades) == 1 and trades[0].fill_index == 400
    rows[sat - 10] = (100, 100.2, 99.0, 99.5)
    trades, skipped = E.simulate(candles(rows, start=friday), [(sat - 30, LONG)], sim_params(limit=lim(ttl=24.0), weekend={"noEntry": True, "close": True}))
    assert trades[0].fill_index == sat - 10 and trades[0].fills[-1].reason == "weekend"                  # исполнился до выходных — закрыт перед ними


def test_limit_off_is_exactly_the_old_market_entry():
    rows = flat(1) + [(100, 101.5, 99.5, 101)] + flat(3)
    m = candles(rows)
    base = E.simulate(m, [(0, LONG)], sim_params())
    off = E.simulate(m, [(0, LONG)], sim_params(limit=None))
    assert [(t.entry_index, t.entry, t.pnl, t.fill_index) for t in base[0]] == [(0, 100.0, 10.0, None)] == [(t.entry_index, t.entry, t.pnl, t.fill_index) for t in off[0]]
    assert base[0][0].open_index == 0 and base[0][0].first_float == 1


# ---------- настройки ----------
def test_parse_limit_validates_the_fields_and_zero_percent_means_market():
    assert E.parse_limit({}) == (None, "") and E.parse_limit({"limitPct": "0"}) == (None, "") and E.parse_limit({"limitPct": ""}) == (None, "")
    assert E.parse_limit({"limitPct": "0,5", "limitDir": "breakout", "limitTtl": "2"}) == ({"pct": 0.5, "dir": "breakout", "ttl": 2.0}, "")
    assert E.parse_limit({"limitPct": "0.3"}) == ({"pct": 0.3, "dir": "pullback", "ttl": 4.0}, "")           # пустые направление и срок — на откат и 4 часа
    for bad in ({"limitPct": "x"}, {"limitPct": "21"}, {"limitPct": "1", "limitDir": "sideways"}, {"limitPct": "1", "limitTtl": "0"},
                {"limitPct": "1", "limitTtl": "169"}, {"limitPct": "1", "limitTtl": "abc"}):
        limit, problem = E.parse_limit(bad)
        assert limit is None and problem.startswith("Вход лимиткой"), bad
    assert E.parse_limit({"limitPct": "0", "limitTtl": "abc"}) == (None, "")                                # срок не проверяется, пока вход по рынку


def test_compute_reports_a_wrong_limit_field_and_ignores_it_when_off():
    from tradfi_scenarios import DEPTHS, MAX_LEVERAGE, TREND_META, make_scenario
    sc = make_scenario(3)
    saved = {**sc["saved"], "trade": {**sc["saved"]["trade"], "limitPct": "99"}}
    comp = E.compute(saved, sc["book"], DEPTHS, TREND_META, sc["minutes"], MAX_LEVERAGE, "average", fee=sc["fee"])
    assert comp.params is None and any("Вход лимиткой" in p for p in comp.problems)
    off = E.compute({**sc["saved"], "trade": {**sc["saved"]["trade"], "limitPct": "0", "limitTtl": "zzz"}}, sc["book"], DEPTHS, TREND_META, sc["minutes"], MAX_LEVERAGE, "average", fee=sc["fee"])
    base = E.compute(sc["saved"], sc["book"], DEPTHS, TREND_META, sc["minutes"], MAX_LEVERAGE, "average", fee=sc["fee"])
    assert off.params is not None and off.params["limit"] is None
    assert [(t.entry_index, t.entry, t.pnl) for t in off.rows["total"][0]] == [(t.entry_index, t.entry, t.pnl) for t in base.rows["total"][0]]


def test_compute_with_a_limit_changes_entries_and_never_trades_before_the_signal():
    from tradfi_scenarios import DEPTHS, MAX_LEVERAGE, TREND_META, make_scenario
    sc = make_scenario(5)
    market = E.compute(sc["saved"], sc["book"], DEPTHS, TREND_META, sc["minutes"], MAX_LEVERAGE, "average", fee=sc["fee"])
    saved = {**sc["saved"], "trade": {**sc["saved"]["trade"], "limitPct": "0.3", "limitDir": "pullback", "limitTtl": "2"}}
    got = E.compute(saved, sc["book"], DEPTHS, TREND_META, sc["minutes"], MAX_LEVERAGE, "average", fee=sc["fee"])
    trades, skipped = got.rows["total"]
    assert got.entries == market.entries                                                                # сигналы те же — меняется только вход
    assert trades and all(t.fill_index is not None and t.fill_index > t.entry_index for t in trades)
    assert all((t.entry < t.ref) if t.side == LONG else (t.entry > t.ref) for t in trades)             # откат: лонг ниже цены сигнала, шорт выше
    assert len(trades) + sum(1 for s in skipped if s[2] in E.LIMIT_REASONS) <= len(got.entries)


# ---------- бэктест целиком (сервис, схема, ответ страницы) ----------
from test_tradfi_api import make_client, post, S0              # noqa: E402  (данные: золото, лонг на минуте 119, шорт на 299, лонг на 479; цена 100 → 101.5 → 99 → 96.5)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    return make_client(tmp_path, monkeypatch)


def test_backtest_with_a_limit_entry_recalculates_trades_and_explains_skips(client):
    s, market = post(client)
    assert s == 200 and len(market["trades"]) == 3 and market["tradfi"]["limit"] is None and not any("лимитк" in w for w in market["warnings"])
    s, r = post(client, tradfi={"limitPct": "0.5", "limitTtl": "4"})
    assert s == 200 and len(r["trades"]) == 1
    t = r["trades"][0]
    assert (t["side"], t["entry"], t["reason"]) == ("long", pytest.approx(99.5), "SL")
    assert t["signal_ts"] == (S0 + 4 * 1800) * 1000 and t["entry_ts"] == (S0 + 300 * 60) * 1000                    # сигнал на снимке 4, лимитка исполнилась на свече 300
    assert t["limit"] == {"level": pytest.approx(99.5), "ref": 100.0, "dir": "pullback", "wait_h": pytest.approx(3.0)}
    assert t["sl"] == pytest.approx(99.5 * 0.99) and t["pnl_usd"] == pytest.approx(-11.0)                         # стоп 1 % от цены исполнения, комиссия 2 × 0.05 %
    assert r["skipped_reasons"] == {"лимитка не исполнилась за 4 ч": 1, "позиция этой стороны уже открыта (лимит позиций)": 1}
    assert r["tradfi"]["limit"] == {"pct": 0.5, "dir": "pullback", "ttl": 4.0, "filled": 1, "unfilled": 1, "cancelled": 0, "pending": 0}
    assert any(w.startswith("Вход лимиткой: 1 сделок открыты лимиткой; 1 сигналов пропущены: лимитка не исполнилась за 4 ч") for w in r["warnings"])
    assert [(x["side"], x["taken"], x["reason"]) for x in r["signals"]] == [("long", True, None), ("short", False, "лимитка не исполнилась за 4 ч"),
                                                                              ("long", False, "позиция этой стороны уже открыта (лимит позиций)")]


def test_limit_ttl_direction_and_validation_come_from_the_tradfi_block(client):
    s, r = post(client, tradfi={"limitPct": "0.5", "limitTtl": "2"})
    assert s == 200 and r["skipped_reasons"] == {"лимитка не исполнилась за 2 ч": 2} and len(r["trades"]) == 1 and r["trades"][0]["entry"] == pytest.approx(98.505)
    s, r = post(client, tradfi={"limitPct": "0.5", "limitDir": "breakout"})
    assert s == 200 and [(t["side"], t["entry"]) for t in r["trades"]] == [("long", pytest.approx(100.5)), ("short", pytest.approx(101.5 * 0.995))]
    s, r = post(client, tradfi={"limitPct": "0"})                                                                   # 0 % — по рынку, как без поля
    assert s == 200 and len(r["trades"]) == 3 and all("limit" not in t for t in r["trades"])
    s, r = post(client, tradfi={"limitPct": "50"})
    assert s == 422 and "Вход лимиткой" in r["detail"]
    s, r = post(client, tradfi={"limitDir": "sideways"})
    assert s == 422


def test_limit_settings_change_the_result_cache_key(client):
    a = post(client, tradfi={"limitPct": "0.5"})[1]
    b = post(client, tradfi={"limitPct": "0.25"})[1]
    c = post(client)[1]
    assert len(a["trades"]) == 1 and len(c["trades"]) == 3 and a["trades"][0]["entry"] != b["trades"][0]["entry"]
