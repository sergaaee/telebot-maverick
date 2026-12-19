import random

import pytest

from app.core.atr import Atr, build_atr, build_atr_columns

M, H = 60_000, 3_600_000
T0 = 1_700_000_000_000 // H * H


def minutes(n, seed=1, start=T0, price=100.0):
    """Случайное блуждание минутками: (ts, open, high, low, close)."""
    rnd, out, c = random.Random(seed), [], price
    for i in range(n):
        o = c
        c = o + rnd.uniform(-0.3, 0.3)
        out.append((start + i * M, o, max(o, c) + rnd.uniform(0, 0.2), min(o, c) - rnd.uniform(0, 0.2), c))
    return out


def reference(candles, step, period):
    """Независимый расчёт «в лоб»: свечи таймфрейма и ATR по Уайлдеру -> [(конец свечи, ATR)]."""
    bars = {}
    for t, _o, h, l, c in candles:
        b = t // step * step
        if b in bars:
            bars[b][0], bars[b][1], bars[b][2] = max(bars[b][0], h), min(bars[b][1], l), c
        else:
            bars[b] = [h, l, c]
    trs, out, prev_close, atr = [], [], None, None
    for b in sorted(bars):
        h, l, c = bars[b]
        tr = h - l if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))
        trs.append(tr)
        if len(trs) == period:
            atr = sum(trs) / period
        elif len(trs) > period:
            atr = (atr * (period - 1) + tr) / period
        out.append((b + step, atr if len(trs) >= period else None))
        prev_close = c
    return out


def test_wilder_atr_by_hand():
    # три свечи по часу: диапазоны 2, 4 (с гэпом вверх: high − прошлое закрытие = 5), 2
    bars = [(T0, 10, 11, 9, 10), (T0 + H, 13, 15, 11, 14), (T0 + 2 * H, 14, 15, 13, 14), (T0 + 3 * H, 14, 14, 14, 14)]
    at = build_atr(bars, "1h", 2)
    assert at(T0 + H) is None                                     # одна закрытая свеча — меньше периода
    assert at(T0 + 2 * H) == pytest.approx((2 + 5) / 2)           # TR1 = 2, TR2 = max(4, |15−10|, |11−10|) = 5
    assert at(T0 + 3 * H) == pytest.approx((3.5 * 1 + 2) / 2)     # TR3 = max(2, |15−14|, |13−14|) = 2 -> (3.5·(2−1) + 2) / 2


def test_matches_independent_reference_on_every_timeframe():
    candles = minutes(60 * 40)
    for tf, step in (("1m", M), ("5m", 5 * M), ("15m", 15 * M), ("30m", 30 * M), ("1h", H), ("4h", 4 * H)):
        for period in (1, 5, 14):
            at, ref = build_atr(candles, tf, period), reference(candles, step, period)
            for end, value in ref:
                got = at(end)
                assert (got is None) == (value is None), (tf, period, end)
                if value is not None:
                    assert got == pytest.approx(value, rel=1e-12), (tf, period, end)


def test_uses_only_closed_bars_no_lookahead():
    flat = [(T0 + i * M, 100, 100.5, 99.5, 100) for i in range(60 * 30)]
    spike = flat[:-1] + [(flat[-1][0], 100, 160, 40, 100)]        # последняя минута 30-го часа — огромный диапазон
    at = build_atr(spike, "1h", 14)
    inside = T0 + 30 * H - M                                      # свеча 30-го часа ещё не закрылась: скачок не виден
    assert at(inside) == pytest.approx(build_atr(flat, "1h", 14)(inside))
    assert at(inside) == pytest.approx(1.0)
    assert at(T0 + 30 * H) > 1.0                                  # закрылась — виден


def test_warm_up_needs_period_closed_bars():
    candles = minutes(60 * 20)
    at = build_atr(candles, "1h", 14)
    assert at(T0 + 13 * H) is None and at(T0 + 14 * H) is not None
    assert at(T0 - H) is None                                     # до начала данных


def test_incremental_state_equals_full_recalculation():
    candles = minutes(60 * 26 + 17)                               # конец данных посреди часа: последняя свеча неполная
    for tf in ("15m", "1h"):
        for cut in (60 * 5 + 3, 60 * 14, 60 * 20 + 41, len(candles) - 1):
            state = {}
            build_atr(candles[:cut], tf, 14, state=state)
            snapshot_series = state["series"]
            before = (list(snapshot_series.starts), list(snapshot_series.atr))
            inc = build_atr(candles, tf, 14, state=state)
            full = build_atr(candles, tf, 14)
            for t in range(T0, T0 + 28 * H, 7 * M):
                a, b = inc(t), full(t)
                assert (a is None) == (b is None) and (a is None or a == pytest.approx(b, rel=1e-12)), (tf, cut, t)
            assert (snapshot_series.starts, snapshot_series.atr) == before     # прошлый снимок (он может лежать в кеше расчётов) не испорчен


def test_state_of_another_timeframe_or_period_is_ignored():
    candles = minutes(60 * 30)
    state = {}
    build_atr(candles, "1h", 14, state=state)
    other = build_atr(candles, "1h", 7, state=state)
    assert other(T0 + 29 * H) == pytest.approx(build_atr(candles, "1h", 7)(T0 + 29 * H))
    assert state["period"] == 7


def test_columns_variant_is_the_same_in_seconds():
    candles = minutes(60 * 30)
    at_ms = build_atr(candles, "30m", 14)
    sec = build_atr_columns([c[0] // 1000 for c in candles], [c[2] for c in candles], [c[3] for c in candles], [c[4] for c in candles], "30m", 14)
    for t in range(T0, T0 + 30 * H, 11 * M):
        a, b = at_ms(t), sec(t // 1000)
        assert (a is None) == (b is None) and (a is None or a == pytest.approx(b))


def test_gaps_in_minutes_do_not_break_bars():
    candles = [c for i, c in enumerate(minutes(60 * 30)) if i % 7 != 3]       # часть минуток пропала
    at = build_atr(candles, "1h", 14)
    assert at(T0 + 29 * H) == pytest.approx(dict(reference(candles, H, 14))[T0 + 29 * H])


def test_single_bar_object_api():
    s = Atr(10, 2)
    for t, h, l, c in ((0, 5, 1, 3), (4, 6, 2, 5), (10, 7, 4, 6), (20, 9, 5, 8)):
        s.add(t, h, l, c)
    s.done()
    assert s.starts == [0, 10, 20] and s.high == [6, 7, 9] and s.low == [1, 4, 5] and s.close == [5, 6, 8]
    assert s.at(9) is None and s.at(30) == pytest.approx(4.0)       # TR: 5, 3, 4 -> ATR(2) = 4, 4
    assert s.at(20) == pytest.approx(4.0)                           # свеча 10..19 закрылась: ATR = (5 + 3) / 2


def test_a_flat_market_has_no_atr():
    flat = [(T0 + i * M, 100.0, 100.0, 100.0, 100.0) for i in range(60 * 3)]      # ни одного движения: ATR равен нулю, расстояний не отложить
    at = build_atr(flat, "15m", 14)
    assert at(T0 + 3 * H) is None
    moving = flat + [(T0 + 3 * H + i * M, 100.0, 100.5, 99.5, 100.0) for i in range(30)]
    # у 12 свечей 15 минут ATR 0 (TR = 0); две первые «живые» свечи (10:00-10:15 и 10:15-10:30) дают TR = 1,0 и 1,0:
    # ATR(2) на первой = (0 + 1) / 2 = 0,5 (последние два TR — 0 и 1), на второй = (0,5 * 1 + 1) / 2 = 0,75
    at = build_atr(moving, "15m", 2)
    assert at(T0 + 3 * H + 15 * M) == pytest.approx(0.5) and at(T0 + 3 * H + 30 * M) == pytest.approx(0.75)
