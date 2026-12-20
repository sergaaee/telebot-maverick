"""Момент входа «по уровню / при пересечении вверх / вниз» (core/entries.py, параметр cross)."""
import pytest

from app.core.entries import entries

H = 3_600_000
LONG_UP = {1: ("scalp", "up")}
LONG_DOWN = {1: ("scalp", "down")}


def rows(scalps, locs=None, globs=None):
    """(ts, local, scalp, liq_long, liq_short, топ-коин, значение, global)"""
    return [(i * H, locs[i] if locs else 2.0, s, None, None, None, None, globs[i] if globs else None) for i, s in enumerate(scalps)]


def idx(ents):
    return [t // H for t, _ in ents]


def run(scalps, cross, confirm=1, locs=None, **kw):
    return idx(entries(rows(scalps, locs), 1.0, 2.0, confirm, cross=cross, **kw))


S = [1.5, 2.5, 2.6, 1.8, 2.2, 2.3]


def test_level_is_default():
    assert run(S, None) == [1, 2, 4, 5]
    assert run(S, {}) == [1, 2, 4, 5]
    assert run(S, {1: ("scalp", "level")}) == [1, 2, 4, 5]


def test_long_up_enters_once_per_series_on_cross():
    assert run(S, LONG_UP) == [1, 4]                               # вход на отчёте, где Scalp стал не ниже 2.0, а не на каждом


def test_long_down_enters_when_value_falls_below_threshold():
    assert run(S, LONG_DOWN) == [3]                                # серия 1-2 была выше порога, на отчёте 3 Scalp снова ниже 2.0
    assert run([2.5, 1.9, 2.5, 1.9], LONG_DOWN) == [1, 3]          # каждое новое падение под порог — новый вход


def test_confirm_series_before_cross():
    assert run(S, LONG_UP, confirm=2) == [2, 5]                    # вверх: на отчёте, где серия набрала 2 (начавшись с пересечения)
    assert run(S, LONG_DOWN, confirm=2) == [3]                     # вниз: серия 1-2 подтверждена, на 3-м пересечение
    assert run([2.5, 1.8, 2.5, 2.5, 1.9], LONG_DOWN, confirm=2) == [4]          # серия из одного отчёта (1) пересечение не даёт, из двух (2-3) — даёт
    assert run(S, LONG_DOWN, confirm=3) == []                      # длиннее серии нет


def test_other_thresholds_must_hold_at_entry_report():
    locs = [2.0, 2.0, 2.0, 0.5, 2.0, 2.0]                          # на отчёте 3 Local ниже порога 1.0
    assert run(S, LONG_DOWN, locs=locs) == []                      # метрика пересекла, но остальное не выполняется: входа нет
    locs = [2.0, 0.5, 2.0, 2.0, 2.0, 2.0]
    assert run(S, LONG_UP, locs=locs) == [4]                       # на отчёте 1 Scalp пересёк, но Local ниже порога; на 2 условия выполнены, а пересечения уже нет
    assert run(S, None, locs=locs) == [2, 4, 5]


def test_down_needs_confirmed_series_and_value_present():
    assert run([1.5, 1.8, 1.9], LONG_DOWN) == []                   # серии выше порога не было
    gl = rows([2.5, 2.5, 2.5], globs=[1.5, None, 1.5])
    assert entries(gl, 1.0, 2.0, 1, global_min=1.0, cross={1: ("global", "down")}) == []        # Global нет в отчёте — это не пересечение, а отсутствие значения
    gl = rows([2.5, 2.5, 2.5, 2.5], globs=[1.5, 1.6, 0.4, 0.3])
    assert idx(entries(gl, 1.0, 2.0, 1, global_min=1.0, cross={1: ("global", "down")})) == [2]


def test_metrics_local_and_global():
    r = rows([2.5] * 5, locs=[1.0, 2.0, 2.0, 0.5, 2.0])
    assert idx(entries(r, 1.5, 2.0, 1, cross={1: ("local", "up")})) == [1, 4]
    assert idx(entries(r, 1.5, 2.0, 1, cross={1: ("local", "down")})) == [3]
    r = rows([2.5] * 5, globs=[0.5, 1.5, 1.6, 0.4, 1.5])
    assert idx(entries(r, 1.0, 2.0, 1, global_min=1.2, cross={1: ("global", "up")})) == [1, 4]
    assert idx(entries(r, 1.0, 2.0, 1, global_min=1.2, cross={1: ("global", "down")})) == [3]


def test_short_direction_is_by_raw_value():
    r = [(i * H, 0.5, s) for i, s in enumerate([1.5, 0.8, 0.7, 1.4, 0.9, 0.6, 1.3])]
    kw = dict(local_min=9.0, scalp_min=9.0, confirm=1, short=(1.0, 1.0))
    base = idx(entries(r, kw["local_min"], kw["scalp_min"], 1, short=kw["short"]))
    assert base == [1, 2, 4, 5]                                    # уровень: Scalp ≤ 1.0
    down = idx(entries(r, 9.0, 9.0, 1, short=(1.0, 1.0), cross={-1: ("scalp", "down")}))
    assert down == [1, 4]                                          # «вниз»: значение стало ниже порога (вошли в зону шорта)
    up = idx(entries(r, 9.0, 9.0, 1, short=(1.0, 1.0), cross={-1: ("scalp", "up")}))
    assert up == [3, 6]                                            # «вверх»: значение стало выше порога (вышли из зоны) — вход по возврату
    assert idx(entries(r, 9.0, 9.0, 2, short=(1.0, 1.0), cross={-1: ("scalp", "up")})) == [3, 6]       # серии (1-2) и (4-5) по 2 отчёта подтверждены


def test_sides_independent():
    r = [(i * H, 1.0, s) for i, s in enumerate([2.5, 2.5, 1.5, 0.5, 0.5, 2.5])]
    got = entries(r, 0.5, 2.0, 1, short=(1.5, 1.0), cross={1: ("scalp", "down")})
    assert got == [(2 * H, 1), (3 * H, -1), (4 * H, -1)]           # лонг — по падению под порог, шорт — по уровню


def test_cross_without_threshold_is_error():
    with pytest.raises(ValueError):
        entries(rows([2.5, 2.5]), 1.0, 2.0, 1, cross={1: ("global", "up")})            # порога Global нет
    with pytest.raises(ValueError):
        entries(rows([2.5, 2.5]), 1.0, float("-inf"), 1, cross={1: ("scalp", "down")})  # порог Scalp отключён («только Local»)
    with pytest.raises(ValueError):
        entries(rows([2.5, 2.5]), 1.0, 2.0, 1, cross={1: ("scalp", "up")}, long_pred=lambda s: True)
    # шорт выключен — запись про него игнорируется
    assert entries(rows([2.5, 2.5]), 1.0, 2.0, 1, cross={-1: ("scalp", "up")}) == entries(rows([2.5, 2.5]), 1.0, 2.0, 1)


def test_ds_range_stays_in_rest_condition():
    # верхняя граница DS (лонг не открывается при Scalp > 3.0) остаётся «остальным условием»
    s = [1.5, 2.5, 3.5, 2.5]
    assert run(s, LONG_UP, ds_range=(3.0, None)) == [1]            # отчёт 2 выше границы: серия рвётся, на отчёте 3 Scalp уже был выше порога 2.0 — это не новое пересечение
    assert run([1.5, 2.5, 3.5, 1.5, 2.5], LONG_UP, ds_range=(3.0, None)) == [1, 4]
    assert run(s, LONG_DOWN, ds_range=(3.0, None)) == []


def test_gate_is_part_of_rest():
    gate = lambda s: s["ts"] != 3 * H
    assert run(S, LONG_DOWN, gate=gate) == []                      # на отчёте пересечения дополнительное условие не выполняется
    assert run(S, LONG_UP, gate=gate) == [1, 4]


def test_cool_filter_with_up_waits_for_first_passing_report_of_series():
    s = [1.5, 2.5, 2.8, 2.6, 2.7]
    cool = dict(metric="scalp", drop=0.1)
    assert run(s, LONG_UP, cool=cool) == [3]                       # с отчёта 2 Scalp падает: вход там, где откат от максимума серии >= 0.1, и один раз за серию
    pend = []
    entries(rows(s), 1.0, 2.0, 1, cool=cool, cross=LONG_UP, pending=pend)
    assert [t // H for t, d, w in pend] == [1, 2]                  # до отката вход «ждал» фильтр


def test_cool_filter_with_down_uses_series_plus_cross_report():
    s = [2.5, 2.8, 1.9]
    assert run(s, LONG_DOWN, cool=dict(metric="scalp", drop=0.5)) == [2]       # от максимума серии 2.8 до 1.9 откат 0.9
    assert run(s, LONG_DOWN, cool=dict(metric="scalp", drop=1.0)) == []
    assert run(s, LONG_DOWN, cool=dict(metric="scalp", declines=1)) == [2]


def test_liq_filter_applies_on_cross_report():
    r = [(0, 2.0, 2.5, 0.0, 0.0), (H, 2.0, 2.5, 100.0, 0.0), (2 * H, 2.0, 1.9, 5.0, 0.0), (3 * H, 2.0, 2.5, 100.0, 0.0), (4 * H, 2.0, 1.9, 90.0, 0.0)]
    liq = dict(hours=24, frac=0.25, pct=0)
    assert idx(entries(r, 1.0, 2.0, 1, liq=liq, cross=LONG_DOWN)) == [2]                      # на отчёте 2 ликвидации спали, на отчёте 4 — нет
    assert idx(entries(r, 1.0, 2.0, 1, cross=LONG_DOWN)) == [2, 4]


def test_incremental_state_equals_from_scratch():
    import random
    rnd = random.Random(7)
    sc = [round(rnd.uniform(1.0, 3.0), 2) for _ in range(300)]
    lc = [round(rnd.uniform(0.0, 2.5), 2) for _ in range(300)]
    for cross in ({1: ("scalp", "up")}, {1: ("scalp", "down")}, {1: ("local", "up"), -1: ("scalp", "up")}, {1: ("scalp", "down"), -1: ("local", "down")}, {-1: ("scalp", "up")}):
        for confirm in (1, 2, 3):
            for cool in (None, dict(metric="scalp", drop=0.2), dict(metric="local", declines=1)):
                r = rows(sc, lc)
                kw = dict(short=(1.2, 1.8), cross=cross, cool=cool)
                full = entries(r, 1.0, 2.0, confirm, **kw)
                state = {}
                for cut in (50, 120, 121, 200, 300):
                    got = entries(r[:cut], 1.0, 2.0, confirm, state=state, **kw)
                    assert got == entries(r[:cut], 1.0, 2.0, confirm, **kw)
                assert got == full


def test_pending_state_roundtrip_with_pending_list():
    r = rows([1.5, 2.5, 2.8, 2.6, 2.7, 1.5, 2.5, 2.9, 2.6])
    cool = dict(metric="scalp", drop=0.2)
    p1, p2, st = [], [], {}
    entries(r[:5], 1.0, 2.0, 1, cool=cool, cross=LONG_UP, state=st)
    got = entries(r, 1.0, 2.0, 1, cool=cool, cross=LONG_UP, state=st, pending=p1)
    assert got == entries(r, 1.0, 2.0, 1, cool=cool, cross=LONG_UP, pending=p2) and p1 == p2
