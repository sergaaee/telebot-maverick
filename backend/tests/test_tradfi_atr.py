"""TradFi: стоп и тейки в ATR (а не только в %), таймфрейм и период ATR.
ATR — по Уайлдеру, по последней ЗАКРЫТОЙ свече таймфрейма на момент сигнала (конец свечи сигнала). Расстояния фиксируются на входе и переводятся в % от цены сигнала:
дальше всё как у обычных %-настроек (позиция, ведение, автоторговля). ATR недоступен (не прогрет или равен нулю) — сигнал пропускается с причиной."""
import math

import pytest

from app.core.atr import build_atr
from app.tradfi import engine as E
from app.tradfi import notify
from app.tradfi.store import Minutes
from tradfi_fixture import add_candles, add_instrument, connect, add_book
from test_tradfi_api import GOLD, MINUTES, S0, book_rows, exit_, gold_closes, make_client, params, post
from test_tradfi_notify import World


def candles(rows, step=60, start=0):
    m = Minutes()
    for i, (o, h, l, c) in enumerate(rows):
        m.start.append(start + i * step)
        m.end.append(start + (i + 1) * step)
        m.o.append(o), m.h.append(h), m.l.append(l), m.c.append(c)
    return m


BAR = (100, 101, 99, 100)                       # диапазон 2, закрытие 100 -> TR = 2, ATR = 2 (2 % от цены 100)
FIELDS = {"takeCount": "1", "take": "1", "take2": "2", "take3": "3", "stop": "1", "breakeven": False, "shares": {"1": ["100"], "2": ["50", "50"], "3": ["40", "30", "30"]}}


def parsed(**kw):
    got = E.parse_exit({**FIELDS, **kw})
    assert got["problem"] == "", got["problem"]
    return got["value"]


BASE = {"fee": 0.0, "deposit": 1000.0, "share": 10.0, "leverage": 10.0, "compound": False, "maintenance": E.maintenance_for(25),
        "limits": {1: math.inf, -1: math.inf}, "weekend": {"noEntry": False, "close": False}}


def simulate(m, signals, long=None, short=None, **extra):
    long = long or parsed()
    return E.simulate(m, signals, {**BASE, "exits": {1: long, -1: short or long}, **extra})


# ---------- поля выхода ----------
def test_the_default_is_percent_and_old_settings_without_atr_fields_are_percent():
    assert E.parse_exit(FIELDS)["value"]["atr"] is None
    assert E.DEFAULT_EXIT["stopUnit"] == "pct" and E.DEFAULT_EXIT["takeUnit"] == "pct" and E.DEFAULT_EXIT["atrTf"] == "15m" and E.DEFAULT_EXIT["atrPeriod"] == "14"
    assert parsed(stopUnit="pct", takeUnit="pct", atrTf="1h", atrPeriod="7")["atr"] is None           # таймфрейм и период без единиц в ATR ничего не значат
    assert parsed(stopUnit="", takeUnit=None)["atr"] is None


def test_the_atr_units_are_parsed_per_side_with_the_default_timeframe_and_period():
    both = parsed(stopUnit="atr", takeUnit="atr")["atr"]
    assert both == {"stop": True, "take": True, "tf": "15m", "period": 14}
    only_stop = parsed(stopUnit="atr", atrTf="4h", atrPeriod="20")["atr"]
    assert only_stop == {"stop": True, "take": False, "tf": "4h", "period": 20}
    assert parsed(takeUnit="atr", atrPeriod="")["atr"] == {"stop": False, "take": True, "tf": "15m", "period": 14}      # пустой период — по умолчанию
    assert parsed(takeUnit="atr", atrTf="")["atr"]["tf"] == "15m"
    assert parsed(stopUnit="atr", stop="0,5")["stop"] == 0.5                                              # число ATR может быть дробным


@pytest.mark.parametrize("fields, text", [
    ({"stopUnit": "usd"}, "в процентах или в ATR"),
    ({"takeUnit": "x", "stopUnit": "atr"}, "в процентах или в ATR"),
    ({"stopUnit": "atr", "atrTf": "2h"}, "таймфрейм"),
    ({"takeUnit": "atr", "atrTf": "1w"}, "таймфрейм"),
    ({"stopUnit": "atr", "atrPeriod": "0"}, "период"),
    ({"stopUnit": "atr", "atrPeriod": "201"}, "период"),
    ({"stopUnit": "atr", "atrPeriod": "14.5"}, "период"),
    ({"stopUnit": "atr", "atrPeriod": "-3"}, "период"),
    ({"stopUnit": "atr", "stop": "0"}, "Стоп-лосс должен быть больше нуля"),
])
def test_a_broken_atr_field_is_a_problem_with_a_readable_text(fields, text):
    got = E.parse_exit({**FIELDS, **fields})
    assert got["value"] is None and text in got["problem"]


def test_timeframe_and_period_are_not_checked_while_everything_is_in_percent():
    got = E.parse_exit({**FIELDS, "atrTf": "2h", "atrPeriod": "0"})
    assert got["problem"] == "" and got["value"]["atr"] is None                  # старый набор с мусором в этих полях не ломается


# ---------- пересчёт расстояний ----------
def test_resolve_levels_in_percent_is_a_passthrough():
    m = candles([BAR] * 10)
    takes, stop, value = E.resolve_levels(m, 5, parsed(take="1.5"))
    assert takes == [{"pct": 1.5, "share": 1.0}] and stop == 1.0 and value is None


def test_resolve_levels_turns_atr_into_percent_of_the_signal_price():
    m = candles([BAR] * 10)
    exit_cfg = parsed(takeCount="2", take="1", take2="2.5", stop="1.5", stopUnit="atr", takeUnit="atr", atrTf="1m", atrPeriod="2")
    takes, stop, value = E.resolve_levels(m, 5, exit_cfg)
    assert value == pytest.approx(2.0)                                           # ATR = 2 при цене сигнала 100 -> 2 %
    assert [t["pct"] for t in takes] == pytest.approx([2.0, 5.0]) and [t["share"] for t in takes] == [0.5, 0.5] and stop == pytest.approx(3.0)


def test_each_unit_is_converted_on_its_own():
    m = candles([BAR] * 10)
    takes, stop, _ = E.resolve_levels(m, 5, parsed(take="1.5", stop="2", stopUnit="atr", atrTf="1m", atrPeriod="2"))
    assert takes[0]["pct"] == 1.5 and stop == pytest.approx(4.0)                  # стоп 2 ATR = 4 %, тейк — как задан (1,5 %)
    takes, stop, _ = E.resolve_levels(m, 5, parsed(take="1.5", stop="2", takeUnit="atr", atrTf="1m", atrPeriod="2"))
    assert takes[0]["pct"] == pytest.approx(3.0) and stop == 2.0                  # тейк 1,5 ATR = 3 %, стоп 2 %


def test_the_percent_depends_on_the_price_at_the_signal():
    rows = [(200, 202, 198, 200)] * 3 + [(200, 254, 198, 250)] + [(250, 252, 248, 250)]       # TR третьей минуты 254 - 198 = 56; ATR(2) на её конце = (4 + 56) / 2 = 30
    m = candles(rows)
    _, stop, value = E.resolve_levels(m, 3, parsed(stopUnit="atr", atrTf="1m", atrPeriod="2", stop="2"))
    assert value == pytest.approx(30.0) and stop == pytest.approx(2 * 30 / 250 * 100)           # цена сигнала — закрытие свечи сигнала (250), а не открытие


def test_atr_uses_only_candles_closed_by_the_end_of_the_signal_candle():
    flat = [BAR] * 8
    spike = [(100, 150, 50, 100)] * 1                                               # огромная свеча сразу после сигнала
    m = candles(flat + spike)
    _, stop, value = E.resolve_levels(m, 7, parsed(stopUnit="atr", atrTf="1m", atrPeriod="2"))
    assert value == pytest.approx(2.0) and stop == pytest.approx(2.0)               # свеча-всплеск после сигнала в ATR не попала
    m = candles(flat[:7] + spike + [BAR])
    _, _, value = E.resolve_levels(m, 7, parsed(stopUnit="atr", atrTf="1m", atrPeriod="2"))
    assert value == pytest.approx((2 + 100) / 2)                                    # а если она сама свеча сигнала — закрыта к его концу и входит


def test_a_cold_or_zero_atr_resolves_to_none():
    m = candles([BAR] * 10)
    assert E.resolve_levels(m, 0, parsed(stopUnit="atr", atrTf="1m", atrPeriod="2")) is None         # одна закрытая свеча из двух
    assert E.resolve_levels(m, 5, parsed(stopUnit="atr", atrTf="1m", atrPeriod="200")) is None
    assert E.resolve_levels(m, 5, parsed(stopUnit="atr", atrTf="1h", atrPeriod="2")) is None         # часовых свечей ещё нет
    still = candles([(100, 100, 100, 100)] * 10)
    assert E.resolve_levels(still, 5, parsed(stopUnit="atr", atrTf="1m", atrPeriod="2")) is None     # рынок стоял: ATR равен нулю
    takes, stop, value = E.resolve_levels(still, 5, parsed())                                          # а в % та же свеча входит
    assert stop == 1.0 and value is None


def test_a_higher_timeframe_merges_minutes_into_bars():
    rows = [(100, 101, 99, 100)] * 30 + [(100, 103, 98, 100)] * 30 + [BAR] * 30
    m = candles(rows)
    at30 = m.atr("30m", 2)
    assert at30(1800 * 2) == pytest.approx((2 + 5) / 2)                              # две получасовки закрыты: TR 2 и 5 (диапазон 103 - 98)
    assert at30(1800 * 3) == pytest.approx((3.5 * 1 + 2) / 2)                        # третья (TR 2): по Уайлдеру
    assert at30(1800 * 2 - 60) is None                                               # вторая получасовка ещё не закрыта: одна свеча из двух


# ---------- симуляция ----------
def long_rows(after, warm=8):
    return [BAR] * warm + after


def test_a_long_with_atr_stop_and_take_closes_at_the_distances_from_the_signal_price():
    cfg = parsed(take="1", stop="1", takeUnit="atr", stopUnit="atr", atrTf="1m", atrPeriod="2")        # 1 ATR = 2 % от 100
    m = candles(long_rows([(100, 101, 99.5, 100.5), (100.5, 102.2, 100.0, 102.1)]))
    trades, skipped = simulate(m, [(7, 1)], cfg)
    t = trades[0]
    assert list(skipped) == [] and t.atr == pytest.approx(2.0) and t.stop_pct == pytest.approx(2.0) and t.takes_pct == pytest.approx([2.0])
    assert t.entry == 100 and t.stop == pytest.approx(98.0) and t.takes == pytest.approx([102.0])
    assert [(f.index, f.reason, round(f.price, 6)) for f in t.fills] == [(9, "take", 102.0)]


def test_a_long_atr_stop_is_hit():
    cfg = parsed(take="3", stop="1", takeUnit="atr", stopUnit="atr", atrTf="1m", atrPeriod="2")
    t = simulate(candles(long_rows([(100, 100.5, 97.5, 98.0)])), [(7, 1)], cfg)[0][0]
    assert [(f.reason, round(f.price, 6)) for f in t.fills] == [("stop", 98.0)]


def test_a_short_mirrors_the_long_and_each_side_has_its_own_settings():
    long_cfg = parsed(stopUnit="atr", takeUnit="atr", atrTf="1m", atrPeriod="2", stop="1", take="2")       # лонг: стоп 1 ATR, тейк 2 ATR
    short_cfg = parsed(stop="1", take="1")                                                                  # шорт — в %
    m = candles(long_rows([(100, 100.4, 97.9, 98.0)]))
    t = simulate(m, [(7, -1)], long_cfg, short_cfg)[0][0]
    assert t.atr is None and t.stop_pct == 1.0 and t.takes_pct == [1.0]                                    # у шорта ATR нет: расстояния как заданы
    assert [(f.reason, round(f.price, 6)) for f in t.fills] == [("take", 99.0)]
    short_atr = parsed(stopUnit="atr", takeUnit="atr", atrTf="1m", atrPeriod="2", stop="1", take="2")
    t = simulate(m, [(7, -1)], long_cfg, short_atr)[0][0]
    assert t.entry == 100 and t.stop == pytest.approx(102.0) and t.takes == pytest.approx([96.0]) and t.atr == pytest.approx(2.0)
    assert [(f.reason, round(f.price, 6)) for f in t.fills] == []                                           # тейк 96 ещё не достигнут (минимум 97,9)
    t = simulate(candles(long_rows([(100, 102.2, 99.5, 102.1)])), [(7, -1)], long_cfg, short_atr)[0][0]
    assert [(f.reason, round(f.price, 6)) for f in t.fills] == [("stop", 102.0)]


def test_mixed_units_atr_stop_with_percent_takes():
    cfg = parsed(take="1", stop="1.5", stopUnit="atr", atrTf="1m", atrPeriod="2")
    t = simulate(candles(long_rows([(100, 100.2, 99.0, 99.5)])), [(7, 1)], cfg)[0][0]
    assert t.stop_pct == pytest.approx(3.0) and t.takes_pct == [1.0] and t.stop == pytest.approx(97.0) and t.takes == pytest.approx([101.0])
    assert t.fills == []                                                                                    # цена между стопом (97) и тейком (101)


def test_atr_distances_are_the_same_as_the_equivalent_percent_settings():
    rows = long_rows([(100, 100.6, 99.4, 100.2), (100.2, 101.4, 100.1, 101.1), (101.1, 101.2, 99.8, 100.0)])
    by_atr = parsed(takeCount="2", take="0.5", take2="1", stop="1", takeUnit="atr", stopUnit="atr", atrTf="1m", atrPeriod="2", breakeven=True)
    by_pct = parsed(takeCount="2", take="1", take2="2", stop="2", breakeven=True)
    a, b = simulate(candles(rows), [(7, 1)], by_atr)[0][0], simulate(candles(rows), [(7, 1)], by_pct)[0][0]
    assert [(f.index, f.reason, f.take, round(f.price, 6), round(f.share, 6)) for f in a.fills] == [(f.index, f.reason, f.take, round(f.price, 6), round(f.share, 6)) for f in b.fills]
    assert a.pnl == pytest.approx(b.pnl) and a.exit_index == b.exit_index and a.atr == pytest.approx(2.0) and b.atr is None


def test_a_cold_atr_skips_the_signal_with_a_reason_and_a_warm_one_enters():
    cfg = parsed(stopUnit="atr", atrTf="1m", atrPeriod="5")
    m = candles(long_rows([BAR] * 3, warm=10))
    trades, skipped = simulate(m, [(2, 1), (9, 1)], cfg)                                                    # свеча 2 — закрыто только 3 свечи из 5
    assert [(s, i, r) for s, i, r in skipped] == [(1, 2, "atr")] and [t.entry_index for t in trades] == [9]


def test_a_skipped_signal_does_not_take_a_place_or_margin():
    cfg = parsed(stopUnit="atr", atrTf="1m", atrPeriod="5")
    m = candles([BAR] * 12)
    trades, skipped = simulate(m, [(1, 1), (8, 1)], cfg, limits={1: 1, -1: 1})                              # первый сигнал пропущен (холодный ATR) — лимит позиций свободен
    assert [t.entry_index for t in trades] == [8] and [r for *_, r in skipped] == ["atr"]


def test_margin_and_funds_checks_come_before_the_atr():
    cfg = parsed(stopUnit="atr", atrTf="1m", atrPeriod="5")
    m = candles([BAR] * 12)
    trades, skipped = simulate(m, [(1, 1)], cfg, weekend={"noEntry": False, "close": False}, deposit=0.0)
    assert trades == [] and [r for *_, r in skipped] == ["funds"]                                           # причина — нехватка маржи, а не ATR


def test_an_atr_stop_beyond_the_liquidation_is_liquidated():
    cfg = parsed(stopUnit="atr", takeUnit="atr", stop="3", take="5", atrTf="1m", atrPeriod="2")           # 3 ATR = 6 % при плече 10 (ликвидация ≈ 9,6 %? проверяем явно ниже)
    move = E.liquidation_move(1, 10.0, E.maintenance_for(25))
    big = parsed(stopUnit="atr", takeUnit="atr", stop=str(round(move / 2 + 1, 2)), take="50", atrTf="1m", atrPeriod="2")
    m = candles(long_rows([(100, 100.1, 100 - move - 1, 100 - move - 0.5)]))
    t = simulate(m, [(7, 1)], big)[0][0]
    assert t.stop_pct > move and [f.reason for f in t.fills] == ["liquidation"]                             # стоп дальше ликвидации — сработала ликвидация
    assert cfg["atr"]["stop"] is True


def test_a_limit_entry_keeps_the_percent_from_the_signal_price_and_applies_it_to_the_fill_price():
    cfg = parsed(stopUnit="atr", takeUnit="atr", stop="1", take="1", atrTf="1m", atrPeriod="2")
    rows = long_rows([(100, 100.3, 98.9, 99.2), (99.2, 101.5, 99.1, 101.4)])
    trades, skipped = simulate(candles(rows), [(7, 1)], cfg, limit={"pct": 1.0, "dir": "pullback", "ttl": 4.0})
    t = trades[0]
    assert t.entry == pytest.approx(99.0) and t.fill_index == 8 and t.atr == pytest.approx(2.0)             # лимитка на 1 % ниже цены сигнала
    assert t.stop_pct == pytest.approx(2.0) and t.stop == pytest.approx(99.0 * 0.98) and t.takes == pytest.approx([99.0 * 1.02])


def test_an_unfilled_limit_order_with_atr_is_still_a_planned_order():
    cfg = parsed(stopUnit="atr", takeUnit="atr", stop="1", take="1", atrTf="1m", atrPeriod="2")
    rows = long_rows([(100, 100.3, 99.5, 100.1)] * 3)
    trades, skipped = simulate(candles(rows), [(7, 1)], cfg, limit={"pct": 1.0, "dir": "pullback", "ttl": 0.05})
    plan = skipped.orders.get((7, 1))
    assert trades == [] and plan is not None and plan.atr == pytest.approx(2.0) and plan.stop_pct == pytest.approx(2.0)


# ---------- прогрев по срезу ----------
def test_a_slice_of_the_history_warms_the_atr_up_on_the_whole_series():
    full = candles([BAR] * 40)
    part = Minutes(full.start[30:], full.end[30:], full.o[30:], full.h[30:], full.l[30:], full.c[30:], parent=full)
    assert part.atr("1m", 14)(part.end[0]) == pytest.approx(2.0)                                           # до среза 30 свечей: период 14 прогрет
    alone = Minutes(full.start[30:], full.end[30:], full.o[30:], full.h[30:], full.l[30:], full.c[30:])
    assert alone.atr("1m", 14)(alone.end[0]) is None                                                       # без родителя — свечей мало
    assert part.atr("1m", 14) is full.atr("1m", 14)                                                        # считается один раз на всю серию


# ---------- сервис ----------
def make_wiggle_db(path, closes=None, wiggle=0.001):
    """Как test_tradfi_api.make_db, но у каждой минуты есть размах (high/low на wiggle от цены): иначе на ровных участках ATR равен нулю."""
    con = connect(path)
    add_instrument(con, "gold")
    add_candles(con, "gold", "1m", S0, MINUTES, 60, closes=closes or gold_closes(), wiggle=wiggle)
    add_book(con, "gold", "30m_avg", book_rows())
    con.commit()
    con.close()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    c = make_client(tmp_path, monkeypatch)
    path = c.app.state.settings.tradfi_db
    path.unlink()
    make_wiggle_db(path)
    return c


def atr_exits(**kw):
    return {"long": exit_(5, 5, takeUnit="atr", stopUnit="atr", atrTf="5m", atrPeriod="14", **kw), "short": exit_(2, 1)}


def test_backtest_api_atr_distances_equal_the_percent_ones_when_atr_is_a_fifth_of_a_percent(client):
    s, plain = post(client, tradfi={"exits": {"long": exit_(1, 1), "short": exit_(2, 1)}})
    s2, atr = post(client, tradfi={"exits": atr_exits()})
    assert s == s2 == 200 and plain["trades"] and atr["trades"]
    a, b = plain["trades"][0], atr["trades"][0]
    assert b["atr"] == pytest.approx(0.2) and b["sl_pct"] == pytest.approx(1.0) and b["tp_pcts"] == pytest.approx([1.0])      # ATR 5m = 0,2 при цене 100: 5 ATR = 1 %
    assert "atr" not in a and "sl_pct" not in a
    for key in ("entry", "exit", "reason", "pnl_usd", "exit_ts"):
        assert b[key] == pytest.approx(a[key]), key
    assert len(atr["trades"]) == len(plain["trades"])        # итог дальше не сравниваем: после скачков цены ATR у более поздних сделок уже не ровно 0,2


def test_backtest_api_the_timeframe_and_the_period_change_the_result(client):
    """Цена растёт на 0,05 за минуту: чем крупнее свеча, тем больше её диапазон. Сверка с независимым расчётом ядра по тем же минутам."""
    closes = [100 + 0.05 * i if i < 125 else 106.0 for i in range(MINUTES)]
    path = client.app.state.settings.tradfi_db
    path.unlink()
    make_wiggle_db(path, closes=closes)
    candles_ms = [(S0 * 1000 + i * 60000, o, max(o, c) * 1.001, min(o, c) * 0.999, c) for i, (o, c) in enumerate(zip([100.0] + closes[:-1], closes))]
    got = {}
    for tf, period in (("1m", 3), ("5m", 3), ("30m", 2)):
        s, r = post(client, tradfi={"exits": {"long": exit_(1, 1, takeUnit="atr", stopUnit="atr", atrTf=tf, atrPeriod=str(period)), "short": exit_(2, 1)}})
        assert s == 200
        first = next(t for t in r["trades"] if t["side"] == "long")
        got[tf] = first["atr"]
        entry_ms = first["signal_ts"]
        assert first["atr"] == pytest.approx(build_atr(candles_ms, tf, period)(entry_ms)), tf                  # ATR на конец свечи сигнала, как у ядра
        assert first["sl_pct"] == pytest.approx(first["atr"] / first["entry"] * 100)                           # 1 ATR в % от цены сигнала
    assert 0 < got["1m"] < got["5m"] < got["30m"]


def test_backtest_api_a_cold_atr_skips_every_signal_and_says_why(client):
    s, r = post(client, tradfi={"exits": {"long": exit_(1, 1, takeUnit="atr", stopUnit="atr", atrTf="1d", atrPeriod="14"), "short": exit_(2, 1)}})
    assert s == 200
    assert [t for t in r["trades"] if t["side"] == "long"] == []                                           # лонги пропущены, шорты (в %) работают
    assert any("ATR недоступен" in text for text in r["skipped_reasons"])
    assert any(t["side"] == "short" for t in r["trades"])


def test_backtest_api_an_atr_signal_is_skipped_on_a_flat_market_without_range(tmp_path, monkeypatch):
    c = make_client(tmp_path, monkeypatch)
    path = c.app.state.settings.tradfi_db
    path.unlink()
    make_wiggle_db(path, wiggle=0.0)                                                                       # ровные минуты: размаха нет, ATR = 0 до самых скачков цены
    s, r = post(c, tradfi={"exits": atr_exits()})
    assert s == 200 and r["trades"][0]["signal_ts"] != (S0 + 120 * 60) * 1000          # первый лонг (минута 120): до него все минуты ровные, ATR равен нулю — пропущен
    assert r["skipped_reasons"].get("ATR недоступен (не прогрет или равен нулю)") == 1
    assert [t["atr"] for t in r["trades"] if t["side"] == "long"] and all(t["atr"] > 0 for t in r["trades"] if t["side"] == "long")      # а у поздних есть — цена к тому времени уже двигалась


def test_backtest_api_rejects_broken_atr_fields(client):
    for bad in ({"stopUnit": "usd"}, {"stopUnit": "atr", "atrTf": "2h"}, {"takeUnit": "atr", "atrPeriod": "0"}, {"takeUnit": "atr", "atrPeriod": "x"}):
        s, r = post(client, tradfi={"exits": {"long": exit_(1, 1, **bad), "short": exit_(2, 1)}})
        assert s == 422 and ("ATR" in r["detail"] or "процентах" in r["detail"]), (bad, r)


def test_backtest_api_the_date_range_keeps_the_atr_warm_up(client):
    """Диапазон дат с 02:00 (минута 60 данных): без прогрева по всей истории ATR(5m, 14) не набрал бы 70 минут до сигнала на минуте 119 — а он берётся из полной серии."""
    from datetime import datetime, timezone
    day = datetime.fromtimestamp(S0 + 3600, timezone.utc).strftime("%Y-%m-%d")
    s, full = post(client, tradfi={"exits": atr_exits()})
    s2, cut = post(client, date_from=day, tradfi={"exits": atr_exits()})
    assert s == s2 == 200 and full["trades"] and cut["trades"]
    assert cut["trades"][0]["atr"] == pytest.approx(full["trades"][0]["atr"])


def test_backtest_api_a_stop_in_atr_beyond_the_liquidation_is_warned_about(client):
    exits = {"long": exit_(1, 100, takeUnit="atr", stopUnit="atr", atrTf="5m", atrPeriod="14"), "short": exit_(2, 1)}
    s, r = post(client, tradfi={"exits": exits})
    assert s == 200 and any("в ATR" in w and "ликвидаци" in w for w in r["warnings"])
    assert not any("в ATR" in w for w in post(client, tradfi={"exits": atr_exits()})[1]["warnings"])        # обычный ATR-стоп ближе ликвидации — предупреждения нет


# ---------- Telegram-сигналы и автоторговля ----------
class Wiggly(World):
    wiggle = 0.001


def test_the_signal_text_shows_the_atr_and_the_levels_resolved_to_prices(tmp_path, monkeypatch):
    world = Wiggly(tmp_path, monkeypatch)
    sub_id = world.subscribe(tradfi={"exits": atr_exits()})
    world.notifier.run_once()
    welcome = world.api.texts[0]
    assert "ATR" in welcome and "5m" in welcome and "5 ATR" in welcome                          # приветствие объясняет единицы настроек
    world.api.sent.clear()
    world.feed(130, 4)
    world.notifier.run_once()
    entry, result = world.api.sent
    assert "📍 <b>Вход:</b> <code>100.00</code>" in entry["text"]
    assert "📐 ATR 5m·14 = <code>0.2" in entry["text"] and ": стоп 5 ATR, тейки 5 ATR" in entry["text"]
    assert "101.00" in entry["text"] and "99.00" in entry["text"]                               # уровни в ценах: ATR 0,2 × 5 = 1 % от 100
    assert result["text"].startswith("✅ <b>ТЕЙК · ЛОНГ xyz:GOLD</b>")
    state = world.state(sub_id)
    assert (state["closed"], state["wins"]) == (1, 1)


def test_the_telegram_signal_without_atr_has_no_atr_line(tmp_path, monkeypatch):
    world = Wiggly(tmp_path, monkeypatch)
    world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.feed(130, 4)
    world.notifier.run_once()
    assert all("📐" not in text and "ATR" not in text for text in world.api.texts)


def test_the_position_keeps_the_resolved_percent_and_the_signal_is_the_same_as_the_backtest(tmp_path, monkeypatch):
    world = Wiggly(tmp_path, monkeypatch)
    world.closes[125:] = [100.5] * (len(world.closes) - 125)                                    # цена не доходит до тейка (101) и стопа (99): позиция остаётся открытой
    sub_id = world.subscribe(tradfi={"exits": atr_exits()})
    world.notifier.run_once()
    world.feed(130, 4)
    world.notifier.run_once()
    (pos,) = world.state(sub_id)["positions"]
    assert pos["entry"] == pytest.approx(100.0) and pos["stop_pct"] == pytest.approx(1.0) and [t["pct"] for t in pos["takes"]] == pytest.approx([1.0])      # в позиции — уже проценты


def test_a_cold_atr_sends_no_signal_instead_of_a_wrong_percent(tmp_path, monkeypatch):
    world = Wiggly(tmp_path, monkeypatch)
    cold = {"long": exit_(5, 5, takeUnit="atr", stopUnit="atr", atrTf="1d", atrPeriod="14"), "short": exit_(2, 1)}
    sub_id = world.subscribe(tradfi={"exits": cold})
    world.notifier.run_once()
    world.api.sent.clear()
    world.feed(130, 4)
    world.notifier.run_once()
    assert world.api.sent == [] and world.state(sub_id)["positions"] == []                      # лонг в ATR не открыт: данных для ATR нет; тихого пересчёта в % нет


def test_autotrade_setup_accepts_atr_configs(tmp_path, monkeypatch):
    world = Wiggly(tmp_path, monkeypatch)
    setup = world.notifier.setup_of(params(tradfi={"exits": atr_exits()}))
    assert setup[0] == "gold"
    exits = setup[2]["trade"]["exits"]
    assert exits["long"]["stopUnit"] == "atr" and exits["long"]["atrTf"] == "5m" and exits["short"].get("stopUnit", "pct") == "pct"
