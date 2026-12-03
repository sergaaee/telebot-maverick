"""Режим TradFi: чтение базы marketdata.db (инструменты, свечи, стакан с флагами надёжности, EMA-флаги тренда, окно графика)."""
import os
import sqlite3
from datetime import datetime, timezone

import pytest

import app.tradfi.store as store_mod
from app.tradfi.schema import instrument_of, symbol_of
from app.tradfi.store import TradfiStore, depth_label, ema
from tradfi_fixture import DAY, T0, add_book, add_candles, add_instrument, bump, connect


@pytest.fixture(autouse=True)
def no_info_cache(monkeypatch):
    monkeypatch.setattr(store_mod, "INFO_TTL", 0)


def naive_ema(closes, period):
    """EMA независимо от store.ema: SMA первых period значений, дальше сглаживание 2 / (period + 1)."""
    if len(closes) < period:
        return None
    value = sum(closes[:period]) / period
    for c in closes[period:]:
        value = c * 2 / (period + 1) + value * (1 - 2 / (period + 1))
    return value


def test_unavailable_without_database_or_with_a_junk_file(tmp_path):
    assert not TradfiStore(tmp_path / "none.db").available()
    (tmp_path / "junk.db").write_bytes("это не база".encode())
    s = TradfiStore(tmp_path / "junk.db")
    assert not s.available() and s.instruments() == []
    empty = connect(tmp_path / "empty.db")
    empty.execute("DELETE FROM meta")
    empty.commit()
    assert not TradfiStore(tmp_path / "empty.db").available()                          # таблицы есть, а отметки версии схемы нет


def test_instruments_sources_and_readiness(tmp_path):
    con = connect(tmp_path / "m.db")
    add_instrument(con, "gold")
    add_instrument(con, "sp500", "xyz:SP500", 50, depths=[0.1, 0.25, 1.5])
    add_candles(con, "gold", "1m", T0, 10, 60)
    add_candles(con, "gold", "1d", T0, 3, DAY)
    add_book(con, "gold", "30m_avg", [{"ts": T0 + 1800, "ratios": [1, 1, 1, 1]}])
    add_book(con, "gold", "30m", [{"ts": T0 + 1800, "ratios": [1, 1, 1, 1], "covered": None}])
    add_book(con, "gold", "1m", [{"ts": T0 + 60, "ratios": [1, 1, 1, 1]}])               # минутный стакан источником расчёта не считается
    add_candles(con, "sp500", "1m", T0, 5, 60)                                           # у SP500 нет стакана
    con.commit()
    s = TradfiStore(tmp_path / "m.db")
    assert s.available()
    by_id = {i["id"]: i for i in s.instruments()}
    gold, sp = by_id["gold"], by_id["sp500"]
    assert gold["coin"] == "xyz:GOLD" and gold["max_leverage"] == 25 and gold["depths"] == ["1.5", "3", "5", "8"]
    assert gold["sources"] == ["snapshot", "average"] and gold["intervals"] == ["1m", "1d"] and gold["ready"] is True
    assert sp["depths"] == ["0.1", "0.25", "1.5"] and sp["sources"] == [] and sp["ready"] is False
    assert s.default_source("gold") == "snapshot"
    with pytest.raises(KeyError, match="Неизвестный инструмент"):
        s.info("nope")
    assert (depth_label(3.0), depth_label(1.5), depth_label(0.25)) == ("3", "1.5", "0.25")
    assert instrument_of(symbol_of("gold")) == "gold" and instrument_of("BTC/USDT:USDT") is None


def test_minute_candles_extend_from_the_tail_and_pick_up_a_revised_last_candle(tmp_path):
    con = connect(tmp_path / "m.db")
    add_instrument(con)
    add_candles(con, "gold", "1m", T0, 100, 60, drift=0.001)
    con.commit()
    s = TradfiStore(tmp_path / "m.db")
    first = s.minutes("gold")
    assert len(first) == 100 and first.start[0] == T0 and first.end[0] == T0 + 60 and s.minutes("gold") is first      # без изменений тот же объект
    add_candles(con, "gold", "1m", T0 + 100 * 60, 20, 60, price=first.c[-1], drift=0.001)
    con.execute("UPDATE candles SET close = 999.0 WHERE instrument = 'gold' AND interval = '1m' AND open_ts = ?", (T0 + 99 * 60,))    # последняя свеча пересчитана
    bump(con, "gold")
    con.commit()
    second = s.minutes("gold")
    assert second is not first and len(second) == 120 and second.c[99] == 999.0 and len(first) == 100 and first.c[99] != 999.0       # старый объект не меняется
    assert list(second.start) == sorted(second.start) and len(set(second.start)) == 120


def test_book_keeps_only_usable_snapshots_and_flags_reliability_for_averaged_rows(tmp_path):
    con = connect(tmp_path / "m.db")
    add_instrument(con)
    add_candles(con, "gold", "1m", T0, 10, 60)
    base = T0 + 1800
    rows = [{"ts": base, "ratios": [1.0, 1.1, 1.2, 1.3]},
            {"ts": base + 1800, "ratios": [1.0, 1.1, 1.2, 1.3], "depths": {1.5: (1, 1, 1.0, 1), 3: (1, 1, 1.1, 1), 5: (1, 1, 1.2, 0.9667), 8: (1, 1, 1.3, 1)}},
            {"ts": base + 3600, "ratios": [1.0, 1.1, 1.2, 1.3], "crossed": 1},               # пересечённый стакан: верить нельзя ни на одной глубине
            {"ts": base + 5400, "ratios": [1, 1, 1, 1], "gap": 130},                         # снимок дальше 120 с от своего момента — не используется
            {"ts": base + 7200, "ratios": [1, 1, 1, 1], "gap": 120},                         # ровно 120 с — используется
            {"ts": base + 9000, "ratios": [1, 1, 1, 1], "crossed": None},                    # строка-заготовка без данных
            {"ts": base + 10800, "ratios": [1, 1, 1, 1], "gap": None}]                       # gap_sec пуст — используется
    add_book(con, "gold", "30m_avg", rows)
    con.commit()
    snaps, meta = TradfiStore(tmp_path / "m.db").book("gold", "average")
    assert [s.time for s in snaps] == [base, base + 1800, base + 3600, base + 7200, base + 10800]
    assert snaps[0].ratios == [1.0, 1.1, 1.2, 1.3] and snaps[0].ok == [True] * 4
    assert snaps[1].ok == [True, True, False, True]                                          # глубина покрыта не во всех минутах окна
    assert snaps[2].ok == [False] * 4
    assert meta["frames"] == ["1h", "4h", "1d", "1w", "1M"] and meta["periods"] == [10, 20, 50, 100, 200]
    assert all(len(s.trend) == 25 for s in snaps)                                            # 5 таймфреймов × 5 периодов


def test_book_reliability_of_half_hour_snapshots_without_coverage_data(tmp_path):
    con = connect(tmp_path / "m.db")
    add_instrument(con)
    add_candles(con, "gold", "1m", T0, 5, 60)
    full = {1.5: (10, 10, 1.0, None), 3: (20, 20, 1.0, None), 5: (30, 30, 1.0, None), 8: (40, 40, 1.0, None)}
    cut = {1.5: (10, 10, 1.0, None), 3: (20, 20, 1.0, None), 5: (20, 20, 1.0, None), 8: (30, 30, 1.0, None)}     # на 3 % объём такой же, как на 5 %
    base = T0 + 1800
    add_book(con, "gold", "30m", [{"ts": base, "complete": 1, "depths": full}, {"ts": base + 1800, "complete": 0, "depths": cut},
                                   {"ts": base + 3600, "complete": 0, "depths": full}, {"ts": base + 5400, "complete": 1, "crossed": 1, "depths": full}])
    con.commit()
    snaps, _ = TradfiStore(tmp_path / "m.db").book("gold", "snapshot")
    assert snaps[0].ok == [True] * 4                                                         # стакан полный
    assert snaps[1].ok == [True, False, True, False]                                         # неполный: граница 3 % не доказана, самая глубокая неизвестна всегда
    assert snaps[2].ok == [True, True, True, False]
    assert snaps[3].ok == [False] * 4


def test_book_is_extended_from_the_tail_and_unknown_sources_are_refused(tmp_path):
    con = connect(tmp_path / "m.db")
    add_instrument(con)
    add_candles(con, "gold", "1m", T0, 5, 60)
    add_book(con, "gold", "30m_avg", [{"ts": T0 + 1800 * (i + 1), "ratios": [1 + i / 10] * 4} for i in range(6)])
    con.commit()
    s = TradfiStore(tmp_path / "m.db")
    before, _ = s.book("gold", "average")
    add_book(con, "gold", "30m_avg", [{"ts": T0 + 1800 * 7, "ratios": [2.0] * 4}, {"ts": T0 + 1800 * 8, "ratios": [2.1] * 4}])
    con.commit()
    after, _ = s.book("gold", "average")
    assert len(before) == 6 and len(after) == 8 and after[0] is before[0] and after[2] is before[2]   # давние объекты не пересоздаются
    assert after[-1].ratios == [2.1] * 4 and all(a.time < b.time for a, b in zip(after, after[1:]))
    with pytest.raises(FileNotFoundError, match="нет стакана"):
        s.book("gold", "l4")
    with pytest.raises(KeyError):
        s.book("gold", "что-то")


def test_trend_flags_use_only_closed_candles_and_match_an_independent_ema(tmp_path):
    con = connect(tmp_path / "m.db")
    add_instrument(con)
    start = T0 - 260 * DAY
    daily = [100 + i for i in range(260)]
    add_candles(con, "gold", "1d", start, 260, DAY, closes=daily)
    s0 = start + 260 * DAY                                                                    # дальше две суток минутных свечей, цена растёт
    minute_closes = [360 + i * 0.01 for i in range(2880)]
    add_candles(con, "gold", "1m", s0, 2880, 60, closes=minute_closes)
    add_book(con, "gold", "30m_avg", [{"ts": s0 + DAY + 3600, "ratios": [1] * 4}, {"ts": s0 + 2 * DAY, "ratios": [1] * 4}])
    con.commit()
    s = TradfiStore(tmp_path / "m.db")
    snaps, meta = s.book("gold", "average")
    flags = {frame: snaps[1].trend[i * 5:(i + 1) * 5] for i, frame in enumerate(["1h", "4h", "1d", "1w", "1M"])}
    # сутки: 260 суточных свечей + две «собранные» из минутных (закрытие суток — последняя минута)
    closes_1d = daily + [minute_closes[1439], minute_closes[2879]]
    ends, lines = s._trend["gold"].frames["1d"]
    assert len(ends) == 262 and ends[-1] == s0 + 2 * DAY and ends[0] == start + DAY
    for period, line in zip([10, 20, 50, 100, 200], lines):
        assert line[-1] == pytest.approx(naive_ema(closes_1d, period)) and line[-1] == pytest.approx(ema(closes_1d, period)[-1])
    assert flags["1d"] == [1, 1, 1, 1, 1]                                                     # цена 388.79 выше всех EMA растущего ряда
    # часы и 4 часа — только из минутных свечей, их 48 и 12: EMA 50/100/200 (часы) и 20+ (4 часа) посчитать нельзя -> 0
    assert flags["1h"] == [1, 1, 0, 0, 0] and flags["4h"] == [1, 0, 0, 0, 0]
    assert meta["available"]["1h"]["candles"] == 48 and meta["available"]["4h"]["candles"] == 12
    assert meta["available"]["1d"]["from"][0] == start + 10 * DAY and meta["available"]["1d"]["from"][4] == start + 200 * DAY
    assert meta["available"]["4h"]["from"][1] is None
    # недели (с понедельника) и месяцы собираются из суточных свечей: последний закрытый месяц и неделя
    month_ends = [e for e in s._trend["gold"].frames["1M"][0]]
    assert all(datetime.fromtimestamp(e, timezone.utc).day == 1 and datetime.fromtimestamp(e, timezone.utc).hour == 0 for e in month_ends)
    week_ends = s._trend["gold"].frames["1w"][0]
    assert all(datetime.fromtimestamp(e, timezone.utc).weekday() == 0 for e in week_ends) and all(b - a == 7 * DAY for a, b in zip(week_ends, week_ends[1:]))
    # без заглядывания вперёд: в середине последних суток EMA берётся по суткам, закрытым ДО этого момента
    mid = s0 + DAY + 12 * 3600
    flags_mid, _ = s.trend_for("gold", [mid])
    price = minute_closes[(mid - s0) // 60 - 1]
    closes_before = daily + [minute_closes[1439]]
    expected = [(price > naive_ema(closes_before, p)) - (price < naive_ema(closes_before, p)) if len(closes_before) >= p else 0 for p in [10, 20, 50, 100, 200]]
    assert flags_mid[0][10:15] == expected


def test_trend_is_zero_when_there_is_no_fresh_minute_price(tmp_path):
    con = connect(tmp_path / "m.db")
    add_instrument(con)
    add_candles(con, "gold", "1d", T0 - 30 * DAY, 30, DAY, closes=[100 + i for i in range(30)])
    add_candles(con, "gold", "1m", T0, 10, 60, price=200.0)
    con.commit()
    flags, _ = TradfiStore(tmp_path / "m.db").trend_for("gold", [T0 + 10 * 60 + 301, T0 + 10 * 60 + 300])
    assert flags[0][10:15] == [0] * 5 and flags[1][10:15] != [0] * 5                          # свеча старше 300 с — цены нет; ровно 300 с — есть


def test_chart_window_matches_a_straightforward_aggregation(tmp_path):
    con = connect(tmp_path / "m.db")
    add_instrument(con)
    add_candles(con, "gold", "1m", T0, 600, 60, drift=0.0005, wiggle=0.0002)
    con.commit()
    s = TradfiStore(tmp_path / "m.db")
    m = s.minutes("gold")
    tf, bars, truncated = s.window("gold", None, None, 3000)
    assert tf == 60 and len(bars) == 600 and not truncated and bars[0] == [T0, m.o[0], m.h[0], m.l[0], m.c[0]]
    tf, bars, _ = s.window("gold", None, None, 3000, 300)
    assert tf == 300 and len(bars) == 120
    chunk = range(5, 10)
    assert bars[1] == [T0 + 300, m.o[5], max(m.h[i] for i in chunk), min(m.l[i] for i in chunk), m.c[9]]
    tf, bars, truncated = s.window("gold", None, None, 100, 60)                              # окно шире, чем влезает: остаётся последняя часть
    assert truncated and len(bars) <= 101 and bars[-1][0] == T0 + 599 * 60
    tf, bars, _ = s.window("gold", (T0 + 100 * 60) * 1000, (T0 + 199 * 60) * 1000, 3000)
    assert len(bars) == 100 and bars[0][0] == T0 + 100 * 60
    tf, _, _ = s.window("gold", None, None, 5)                                                # баров мало — таймфрейм подбирается крупнее
    assert tf >= 7200
    empty = connect(tmp_path / "e.db")
    add_instrument(empty)
    empty.commit()
    with pytest.raises(FileNotFoundError):
        TradfiStore(tmp_path / "e.db").window("gold", None, None, 100)


def test_version_changes_with_data_and_a_replaced_database_file_is_noticed(tmp_path):
    path = tmp_path / "m.db"
    con = connect(path, created="a")
    add_instrument(con)
    add_candles(con, "gold", "1m", T0, 10, 60)
    add_book(con, "gold", "30m_avg", [{"ts": T0 + 1800, "ratios": [1] * 4}])
    con.commit()
    s = TradfiStore(path)
    v1, st1 = s.version("gold"), s.stamp("gold")
    add_candles(con, "gold", "1m", T0 + 600, 1, 60)                        # новая минутная свеча: данные изменились (stamp), но пересчитывать стратегии рано (version)
    con.commit()
    assert s.stamp("gold") != st1 and s.version("gold") == v1
    bump(con, "gold")
    con.commit()
    assert s.version("gold") == v1 and len(s.minutes("gold")) == 11
    add_book(con, "gold", "30m", [{"ts": T0 + 1800, "ratios": [1] * 4}])      # получасовой снимок любого вида — новая версия
    con.commit()
    v2 = s.version("gold")
    assert v2 != v1
    add_book(con, "gold", "30m_avg", [{"ts": T0 + 3600, "ratios": [1] * 4}])
    con.commit()
    v3 = s.version("gold")
    assert v3 != v2
    bump(con, "gold", past=True)                                            # прошлое пересобрано (пропуски, пересчитанные получасовки) — тоже новая версия
    con.commit()
    assert s.version("gold") != v3
    # файл заменили целиком (rsync новой выгрузки): другая отметка created_utc — кеши сбрасываются, хотя rev не изменился
    new = connect(tmp_path / "new.db", created="b")
    add_instrument(new)
    add_candles(new, "gold", "1m", T0, 3, 60)
    new.commit()
    new.close()
    con.close()
    os.replace(tmp_path / "new.db", path)
    assert len(s.minutes("gold")) == 3
    status = s.status("gold")
    assert status["candles_until"] == T0 + 180 and status["book_until"] == {}


def test_a_missing_database_is_not_created_by_reading_and_a_broken_file_is_reported(tmp_path):
    path = tmp_path / "none.db"
    s = TradfiStore(path)
    with pytest.raises(FileNotFoundError, match="не найден"):
        s.minutes("gold")
    with pytest.raises(FileNotFoundError):
        s.status("gold")
    assert not path.exists() and s.instruments() == []                                       # sqlite3.connect создал бы пустой файл
    (tmp_path / "empty.db").write_bytes(b"")
    with pytest.raises(FileNotFoundError, match="не похож на базу TradFi"):
        TradfiStore(tmp_path / "empty.db").minutes("gold")


def test_chart_window_of_an_unknown_instrument_is_a_key_error(tmp_path):
    con = connect(tmp_path / "m.db")
    add_instrument(con, "gold")
    add_candles(con, "gold", "1m", T0, 10, 60)
    con.commit()
    with pytest.raises(KeyError, match="Неизвестный инструмент"):
        TradfiStore(tmp_path / "m.db").window("nope", None, None, 100)


def test_problem_tells_why_the_database_is_not_connected(tmp_path):
    assert "не найден" in TradfiStore(tmp_path / "none.db").problem() and str(tmp_path / "none.db") in TradfiStore(tmp_path / "none.db").problem()
    assert "папка" in TradfiStore(tmp_path).problem()
    (tmp_path / "junk.db").write_bytes("это не база".encode())
    assert "не похож на базу TradFi" in TradfiStore(tmp_path / "junk.db").problem()
    con = connect(tmp_path / "ok.db")
    add_instrument(con, "gold")
    con.commit()
    assert TradfiStore(tmp_path / "ok.db").problem() is None
    con.execute("DELETE FROM meta WHERE name = 'schema_version'")
    con.commit()
    assert "версии схемы" in TradfiStore(tmp_path / "ok.db").problem()


def test_a_file_that_cannot_be_written_is_still_read_and_one_that_cannot_be_opened_is_explained(tmp_path, monkeypatch):
    con = connect(tmp_path / "m.db")
    add_instrument(con, "gold")
    add_candles(con, "gold", "1m", T0, 5, 60)
    con.commit()
    con.close()
    real = sqlite3.connect
    modes = []

    def deny_write(target, *a, **kw):               # как в Docker, когда файл скопирован от root: на запись под пользователем app он не открывается
        modes.append(target.rsplit("mode=", 1)[1])
        if target.endswith("mode=rw"):
            raise sqlite3.OperationalError("unable to open database file")
        return real(target, *a, **kw)

    monkeypatch.setattr(sqlite3, "connect", deny_write)
    s = TradfiStore(tmp_path / "m.db")
    assert s.available() and s.problem() is None and len(s.minutes("gold")) == 5 and modes[:2] == ["rw", "ro"]

    def deny_all(target, *a, **kw):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(sqlite3, "connect", deny_all)
    reason = TradfiStore(tmp_path / "m.db").problem()
    assert "нет прав на чтение" in reason and "chown app:app" in reason and not TradfiStore(tmp_path / "m.db").available()
