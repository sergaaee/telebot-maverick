"""Стоп и тейки в ATR вместо % (sl_unit / tp_unit, atr_tf, atr_period): расстояние = число × ATR закрытых свечей таймфрейма на открытие свечи входа."""
import pytest

from app import runcache, service
from app.config import load_settings
from app.core import backtest
from app.core.atr import build_atr
from app.core.backtest import ATR_COLD, normalize_tps, run_events
from app.schemas import BacktestParams

M, H = 60_000, 3_600_000
T0 = 1_700_000_000_000 // H * H
LV = normalize_tps([(1.0, 50), (3.0, 50)])               # в режиме ATR это 1 ATR и 3 ATR


def minute(o=100.0, h=100.5, l=99.5, c=100.0):
    return (o, h, l, c)


def candles(*rows):
    return [(T0 + i * M, *r) for i, r in enumerate(rows)]


def flat(n, rng=0.5):
    """n минут около 100 с размахом 2·rng: пятиминутки с TR = 2·rng, то есть ATR(5m) = 2·rng."""
    return [minute(100, 100 + rng, 100 - rng, 100) for _ in range(n)]


def at_5m(cs, period=2):
    return build_atr(cs, "5m", period)


def run(cs, signal_min, levels=LV, sl=2.0, sl_atr=True, tp_atr=True, d=1, **kw):
    atr = {"at": at_5m(cs), "sl": sl_atr, "tp": tp_atr}
    return run_events([(T0 + signal_min * M, d)], cs, levels, sl, fee=0.0, slip=0.0, atr=atr, **kw)


def test_stop_and_takes_are_numbers_of_atr_from_the_entry_price():
    cs = candles(*flat(20), minute(100, 100.5, 99.5, 100), minute(100, 101.2, 100, 101), minute(101, 103.5, 100.9, 103))      # ATR(5m) = 1
    t = run(cs, 20)[0]
    assert t["atr"] == pytest.approx(1.0) and t["entry"] == pytest.approx(100.0)
    assert t["sl"] == pytest.approx(98.0) and t["tps"] == pytest.approx([101.0, 103.0]) and t["tp"] == pytest.approx(103.0)
    assert t["reason"] == "TP" and t["tp_hits"] == 2 and [f["price"] for f in t["fills"]] == pytest.approx([101.0, 103.0])


def test_short_is_mirrored():
    cs = candles(*flat(20), minute(100, 100.5, 99.5, 100), minute(100, 100.1, 98.8, 99), minute(99, 99.1, 96.5, 97))
    t = run(cs, 20, d=-1)[0]
    assert t["sl"] == pytest.approx(102.0) and t["tps"] == pytest.approx([99.0, 97.0]) and t["reason"] == "TP"


def test_only_the_stop_in_atr_takes_stay_in_percent():
    cs = candles(*flat(20, 0.25), minute(100, 100.25, 99.75, 100), minute(100, 100.1, 98.9, 99))                                 # ATR = 0.5
    t = run(cs, 20, sl=2.0, tp_atr=False)[0]                                                                                    # тейки 1 % и 3 %
    assert t["atr"] == pytest.approx(0.5) and t["sl"] == pytest.approx(99.0) and t["tps"] == pytest.approx([101.0, 103.0])
    assert t["reason"] == "SL" and t["exit"] == pytest.approx(99.0)


def test_only_the_takes_in_atr_the_stop_stays_in_percent():
    cs = candles(*flat(20, 0.25), minute(100, 100.25, 99.75, 100), minute(100, 100.6, 100, 100.5))                               # ATR = 0.5
    t = run(cs, 20, sl=2.0, sl_atr=False)[0]                                                                                    # стоп 2 %, тейки 0.5 и 1.5
    assert t["sl"] == pytest.approx(98.0) and t["tps"] == pytest.approx([100.5, 101.5]) and t["tp_hits"] == 1


def test_each_entry_uses_the_atr_of_its_own_moment():
    calm, wild = flat(20, 0.25), flat(20, 1.5)                                                                                   # ATR 0.5, потом 3
    cs = candles(*calm, *wild, minute(), minute(), minute())
    at = at_5m(cs)
    assert at(T0 + 20 * M) == pytest.approx(0.5) and at(T0 + 40 * M) > 2.0
    trades = run_events([(T0 + 20 * M, 1), (T0 + 40 * M, -1)], cs, LV, 1.0, fee=0.0, slip=0.0, atr={"at": at, "sl": True, "tp": True})
    first, second = trades
    assert first["atr"] == pytest.approx(0.5)
    assert second["atr"] > 2.0 and abs(second["sl"] - second["entry"]) == pytest.approx(second["atr"])       # на буйном рынке стоп дальше при тех же «1 ATR»
    assert abs(second["sl"] - second["entry"]) > 4 * abs(first["sl"] - first["entry"])


def test_atr_is_taken_from_closed_bars_only_the_forming_bar_is_ignored():
    quiet = flat(20)
    spike = [minute(100, 130, 70, 100)]                                                                                         # огромная минута в начале ещё не закрытой пятиминутки
    cs = candles(*quiet, *spike, minute(), minute())
    t = run(cs, 21)[0]                                                                                                          # вход на 21-й минуте: пятиминутка 20–24 ещё идёт
    assert t["atr"] == pytest.approx(1.0)
    cs2 = candles(*quiet, *spike, *flat(4), minute(), minute())
    t2 = run(cs2, 25)[0]                                                                                                        # пятиминутка закрылась — её размах учтён
    assert t2["atr"] > 5


def test_signals_before_atr_is_warm_are_skipped_with_a_reason():
    cs = candles(*flat(30))
    skipped = []
    trades = run_events([(T0 + 5 * M, 1), (T0 + 10 * M, 1)], cs, LV, 2.0, fee=0.0, slip=0.0, skipped=skipped,
                        atr={"at": at_5m(cs), "sl": True, "tp": True})                                                           # к 5-й минуте закрыта одна пятиминутка, к 10-й две
    assert [(s[0], s[2]) for s in skipped] == [(T0 + 5 * M, ATR_COLD)]
    assert len(trades) == 1 and trades[0]["entry_ts"] == T0 + 10 * M


def test_percent_mode_is_exactly_the_old_behaviour():
    cs = candles(*flat(20), minute(100, 100.5, 99.5, 100), minute(100, 101.2, 99.4, 101), minute(101, 103.5, 100.9, 103))
    for_pct = lambda **kw: run_events([(T0 + 20 * M, 1)], cs, normalize_tps([(1.0, 50), (3.0, 50)]), 2.0, fee=0.0004, slip=0.0001, **kw)
    plain = for_pct()
    both_pct = for_pct(atr={"at": at_5m(cs), "sl": False, "tp": False})
    assert [(t["entry"], t["sl"], t["tps"], t["exit"], t["reason"], t["pnl_pct"]) for t in both_pct] == [(t["entry"], t["sl"], t["tps"], t["exit"], t["reason"], t["pnl_pct"]) for t in plain]


def test_breakeven_after_the_first_take_and_move_work_with_atr_levels():
    cs = candles(*flat(20), minute(100, 100.5, 99.5, 100), minute(100, 101.2, 100.1, 101), minute(101, 101.1, 99.9, 100), minute(100, 100, 96, 96))
    t = run(cs, 20, be_after_tp1=True)[0]                                  # TP1 = +1 ATR = 101 исполнен, стоп в безубытке 100 вместо 98
    assert t["reason"] == "BE" and t["exit"] == pytest.approx(100.0) and t["tp_hits"] == 1
    off = run(cs, 20)[0]
    assert off["reason"] == "SL" and off["exit"] == pytest.approx(98.0)


def test_averaged_pyramid_keeps_the_atr_of_the_first_leg_and_measures_from_the_average_entry():
    cs = candles(*flat(20), minute(100, 100.5, 99.5, 100), *[minute(100, 100.5, 99.5, 100)] * 9, minute(96, 96.5, 95.5, 96), minute(96, 96.2, 95.9, 96))
    atr = {"at": at_5m(cs), "sl": True, "tp": True}
    pyr = {"max": 1, "gap_h": 0, "avg": True, "w0": 100.0, "w": 100.0}
    t = run_events([(T0 + 20 * M, 1), (T0 + 30 * M, 1)], cs, LV, 2.0, fee=0.0, slip=0.0, pyramid=pyr, atr=atr)[0]
    a = t["entry"]
    assert t["adds_n"] == 1 and t["atr"] == pytest.approx(1.0)
    assert t["sl"] == pytest.approx(a - 2.0) and t["tps"] == pytest.approx([a + 1.0, a + 3.0])        # расстояния — числа ATR от средней цены входа


def test_limit_entry_takes_the_atr_of_the_fill_moment():
    quiet, wild = flat(20, 0.25), flat(20, 1.5)
    cs = candles(*quiet, *wild, minute(100, 100.5, 99.5, 100), minute(100, 100.5, 94, 95), minute(95, 95.5, 94.5, 95))
    atr = {"at": at_5m(cs), "sl": True, "tp": True}
    t = run_events([(T0 + 20 * M, 1)], cs, LV, 1.0, fee=0.0, slip=0.0, atr=atr, entry_limit={"pct": 5.0, "dir": "pullback", "ttl_h": 4})[0]
    assert t["entry_ts"] == T0 + 41 * M and t["entry"] == pytest.approx(95.0)
    assert t["atr"] == atr["at"](T0 + 41 * M) and t["atr"] > 2                                       # ATR на свече исполнения, а не на свече сигнала (0.5)


def test_cache_key_is_unchanged_while_everything_is_in_percent_and_changes_with_atr_settings():
    base = {"sl_pct": 2.0, "tps": [{"pct": 1.0, "share": 100.0}], "sl_unit": "pct", "tp_unit": "pct", "atr_tf": "15m", "atr_period": 14}
    old = {k: v for k, v in base.items() if k not in ("sl_unit", "tp_unit", "atr_tf", "atr_period")}
    assert runcache.make_key(base, "s", None, "X") == runcache.make_key(old, "s", None, "X")
    assert runcache.make_key({**base, "atr_tf": "1h"}, "s", None, "X") == runcache.make_key(base, "s", None, "X")      # ATR не используется: таймфрейм ни на что не влияет
    atr = {**base, "sl_unit": "atr"}
    assert runcache.make_key(atr, "s", None, "X") != runcache.make_key(base, "s", None, "X")
    assert len({runcache.make_key({**atr, k: v}, "s", None, "X") for k, v in (("atr_tf", "15m"), ("atr_tf", "1h"), ("atr_period", 7), ("tp_unit", "atr"))}) == 4
