"""Режим TradFi: фоновое обновление базы (свечи, минутный стакан, получасовые строки, пропуски, L4) на поддельном 0xArchive без сети."""
import os
import sqlite3

import pytest

from app.tradfi import bookmath as B
from app.tradfi import sync as S
from app.tradfi.schema import SCHEMA
from app.tradfi.store import TradfiStore
from fake_oxarchive import Fake, price
from tradfi_fixture import T0, add_candles, add_instrument, connect

DEPTHS = [1.5, 3, 5, 8]
START = T0 + 6 * 3600                  # граница получаса: понедельник 06:00 UTC
NAME = "gold"


class Harness:
    """База с историей до момента until и поддельный сервис: время задаётся в тесте (fake.now), синхронизатор берёт его оттуда же."""

    def __init__(self, tmp_path, until, fake_lag=0.0, half=True, l4_until=None, key="k"):
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.path = tmp_path / "marketdata.db"
        self.fake = Fake(now=until, lag=fake_lag)
        self.key = key
        con = connect(self.path)
        add_instrument(con, NAME, "xyz:GOLD", 25)
        n = int((until - START) // 60)
        add_candles(con, NAME, "1m", START, n, 60, closes=[price(START + 60 * i + 30) for i in range(n)])
        rows = [B.minute_row(self.fake.book_item(t), t, DEPTHS) for t in self.fake.snapshots(START - 1, until)]
        for row in rows:
            S.put_row(con, NAME, "1m", row)
        if half:
            latest = rows[-1]["snapshot_ts"]
            for end, window in B.windows(rows):
                if end < latest:
                    S.put_row(con, NAME, "30m_avg", B.average(end, window))
            for row in B.snapshot_rows(rows):
                S.put_row(con, NAME, "30m", row)
        if l4_until:
            l4 = [B.l4_row(m, self.fake.l4_data(m)) for m in range(START + 60, l4_until + 1, 60)]
            for row in l4:
                S.put_row(con, NAME, "l4_1m", row)
            for end, window in B.windows(l4):
                if end <= l4[-1]["ts"]:
                    S.put_row(con, NAME, "l4_30m_avg", B.average(end, window))
        con.commit()
        con.close()
        self.sync = self.make(l4=l4_until is not None)

    def make(self, l4=False, **kw):
        return S.TradfiSync(self.path, (lambda: self.key) if self.key else (lambda: None), [NAME], l4=l4, client=self.fake.client(), hl_client=self.fake.client(),
                            clock=lambda: self.fake.now, sleep=lambda s: None, **kw)

    def tick(self, now=None):
        if now is not None:
            self.fake.now = now
        self.sync.run_once()
        return self.sync.state[NAME]

    def q(self, sql, *args):
        con = sqlite3.connect(str(self.path))
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()


def norm(row):
    """Строка с числами в одном виде (в базе REAL, у bookmath целые флаги): для точного сравнения всех полей."""
    return {**row, "depths": [tuple(None if x is None else float(x) for x in d) for d in row["depths"]]}


def rows_of(h, kind, **kw):
    con = sqlite3.connect(str(h.path))
    try:
        return S.book_rows(con, NAME, kind, **kw)
    finally:
        con.close()


def test_candles_new_closed_ones_are_appended_and_the_last_one_is_revised(tmp_path):
    until = START + 3600
    h = Harness(tmp_path, until)
    h.q("SELECT 1")
    con = sqlite3.connect(str(h.path))
    con.execute("UPDATE candles SET close = 1.0 WHERE instrument = ? AND open_ts = ?", (NAME, until - 60))      # последняя свеча записана «сырой»
    con.commit()
    con.close()
    st = h.tick(until + 240)
    assert st["candles_error"] is None
    opens = [r[0] for r in h.q("SELECT open_ts FROM candles WHERE instrument = ? AND interval = '1m' ORDER BY open_ts", NAME)]
    assert opens[-1] == until + 60 and opens[-1] + 60 <= until + 240 - S.CANDLE_SETTLE and len(opens) == 60 + 2          # свеча, закрывшаяся позже now − 90 с, ещё не пишется
    assert all(b - a == 60 for a, b in zip(opens, opens[1:]))
    last_old = h.q("SELECT open, high, low, close, volume, trades FROM candles WHERE instrument = ? AND open_ts = ?", NAME, until - 60)[0]
    assert last_old[3] == pytest.approx(price(until - 60 + 30)) and last_old[4:] == (1.5, 4)                           # пересчитанная последняя свеча заменена
    assert h.q("SELECT value FROM meta WHERE name = ?", f"rev:{NAME}") == [("1",)]
    assert [c[0] for c in h.fake.calls].count("candles") >= 1 and not [c for c in h.fake.calls if c[0] == "hl"]


def test_candles_fall_back_to_hyperliquid_when_0xarchive_fails_and_say_so_when_the_break_is_too_long(tmp_path):
    until = START + 3600
    h = Harness(tmp_path, until)
    h.fake.status["candles"] = 500
    st = h.tick(until + 400)
    assert st["candles_error"] is None and [c[0] for c in h.fake.calls].count("hl") == 1
    assert h.q("SELECT MAX(open_ts) FROM candles WHERE instrument = ? AND interval = '1m'", NAME) == [(until + 60 * 4,)]     # 400 − 90 = 310 с: до свечи, закрывшейся к 310-й секунде
    h2 = Harness(tmp_path / "far", until)
    h2.fake.status["candles"] = 500
    st = h2.tick(until + 6000 * 60)
    assert st["candles_error"] and "перерыв длиннее" in st["candles_error"]


def test_minute_book_rows_are_appended_exactly_as_tradfi_smart_builds_them_and_readers_are_notified(tmp_path):
    until = START + 3600
    h = Harness(tmp_path, until)
    store = TradfiStore(h.path)
    v0, s0 = store.version(NAME), store.stamp(NAME)
    st = h.tick(until + 300)
    assert st["depth_error"] is None and st["added"] == 5
    mine = rows_of(h, "1m", after=until)
    want = [B.minute_row(h.fake.book_item(t), t, DEPTHS) for t in h.fake.snapshots(until, until + 300)]
    assert len(mine) == len(want) == 5 and [r["snapshot_ts"] for r in mine] == [r["snapshot_ts"] for r in want]
    for a, b in zip(mine, want):
        assert norm(a) == norm(b)
    assert store.stamp(NAME) != s0 and len(store.minutes(NAME)) == 60 + 3                                                # свечи дошли вместе со стаканом
    assert store.version(NAME) != v0                                                                                     # из минутных строк собралась новая получасовка — вот теперь стратегии пересчитываются
    h.tick()
    assert len(rows_of(h, "1m", after=until)) == 5                                                                       # повторный проход ничего не задваивает


def test_paging_continues_on_the_next_tick_without_a_pause(tmp_path, monkeypatch):
    until = START + 3600
    h = Harness(tmp_path, until)
    monkeypatch.setattr(S, "PAGES_PER_STEP", 1)
    monkeypatch.setattr("app.tradfi.oxarchive.HISTORY_PAGE", 30)
    st = h.tick(until + 3600)
    assert st["catching_up"] is True and h.sync._more is True and st["added"] == 30
    for _ in range(5):
        st = h.tick()
        if not st["catching_up"]:
            break
    assert st["catching_up"] is False and len(rows_of(h, "1m", after=until)) == len(list(h.fake.snapshots(until, until + 3600)))


def test_half_hour_rows_are_appended_only_to_the_kinds_the_database_has(tmp_path):
    until = START + 3600 + 600
    h = Harness(tmp_path, until)
    con = sqlite3.connect(str(h.path))
    for row in con.execute("SELECT id FROM book WHERE kind = '30m'").fetchall():                                           # в этой базе снимков 30m нет
        con.execute("DELETE FROM book_depth WHERE book_id = ?", row)
        con.execute("DELETE FROM book WHERE id = ?", row)
    con.commit()
    con.close()
    before = h.q("SELECT COUNT(*) FROM book WHERE kind = '30m_avg'")[0][0]
    h.tick(until + 2400)
    ends = [r[0] for r in h.q("SELECT ts FROM book WHERE instrument = ? AND kind = '30m_avg' ORDER BY ts", NAME)]
    assert ends[-1] == START + 3 * 1800 and len(ends) == before + 1 and all(b - a == 1800 for a, b in zip(ends, ends[1:]))
    assert h.q("SELECT COUNT(*) FROM book WHERE kind = '30m'") == [(0,)]
    minutes = rows_of(h, "1m", after=START + 2 * 1800, until=START + 3 * 1800)
    avg = rows_of(h, "30m_avg", after=START + 2 * 1800)[0]
    assert norm(avg) == norm(B.average(START + 3 * 1800, minutes)) and len(minutes) >= 29


def test_snapshot_rows_30m_get_no_depth_coverage(tmp_path):
    until = START + 1800 + 600
    h = Harness(tmp_path, until)
    h.tick(until + 3000)
    snaps = rows_of(h, "30m", after=until)
    assert snaps and all(d[4] is None for r in snaps for d in r["depths"]) and all(r["gap_sec"] <= B.MAX_GAP for r in snaps)
    averages = rows_of(h, "30m_avg", after=until)
    assert averages and all(d[4] is not None for r in averages for d in r["depths"])


def test_gaps_inside_the_history_are_refilled_and_the_half_hour_rows_around_them_rebuilt(tmp_path):
    until = START + 2 * 1800 + 900
    h = Harness(tmp_path, until)
    hole = (START + 1800 + 600, START + 1800 + 1000)
    con = sqlite3.connect(str(h.path))                                                                                    # в базе дыра, а получасовое среднее посчитано по неполным минутам
    for book_id, snap in con.execute("SELECT id, snapshot_ts FROM book WHERE kind = '1m'").fetchall():
        if hole[0] < snap < hole[1]:
            con.execute("DELETE FROM book_depth WHERE book_id = ?", (book_id,))
            con.execute("DELETE FROM book WHERE id = ?", (book_id,))
    window = S.book_rows(con, NAME, "1m", after=START + 1800, until=START + 2 * 1800)
    S.put_row(con, NAME, "30m_avg", B.average(START + 2 * 1800, window), replace=True)
    con.commit()
    con.close()
    wrong = rows_of(h, "30m_avg", after=START + 1800, until=START + 2 * 1800)[0]
    h.tick(until + 120)                                                                                                    # хвост докачан; пропуски проверяются тем же или следующим проходом
    for _ in range(6):
        if h.sync._repair_done.get(NAME):
            break
        h.tick()
    assert h.sync._repair_done[NAME] and h.sync.state[NAME]["repairing"] is False
    filled = h.q("SELECT COUNT(*) FROM book WHERE kind = '1m' AND snapshot_ts > ? AND snapshot_ts < ?", hole[0], hole[1])[0][0]
    assert filled >= 5
    right = rows_of(h, "30m_avg", after=START + 1800, until=START + 2 * 1800)[0]
    full = rows_of(h, "1m", after=START + 1800, until=START + 2 * 1800)
    assert right != wrong and norm(right) == norm(B.average(START + 2 * 1800, full)) and len(full) == 30
    assert h.q("SELECT value FROM meta WHERE name = ?", f"rev_past:{NAME}") == [("1",)]


def test_a_gap_the_service_has_no_data_for_is_remembered_and_not_asked_again(tmp_path):
    until = START + 2 * 86400
    h = Harness(tmp_path, until, half=False)
    start_gap = START + 3600 * 5
    h.fake.holes = [(start_gap, start_gap + 900)]
    con = sqlite3.connect(str(h.path))                                                                                    # те же снимки, что в базе, но сервис их уже не хранит
    for book_id, snap in con.execute("SELECT id, snapshot_ts FROM book WHERE kind = '1m'").fetchall():
        if start_gap <= snap <= start_gap + 900:
            con.execute("DELETE FROM book_depth WHERE book_id = ?", (book_id,))
            con.execute("DELETE FROM book WHERE id = ?", (book_id,))
    con.commit()
    con.close()
    for _ in range(8):
        h.tick()
        if h.sync._repair_done.get(NAME):
            break
    assert len(h.q("SELECT * FROM gaps WHERE instrument = ?", NAME)) == 1
    asked = len([c for c in h.fake.calls if c[0] == "history"])
    h2 = h.make()                                                                                                         # перезапуск: пропуск уже известен как пустой
    h2.run_once()
    h2.run_once()
    assert h2._repair_done[NAME] and len([c for c in h.fake.calls if c[0] == "history"]) - asked <= 2


def test_without_a_key_candles_still_come_from_hyperliquid_and_the_book_waits(tmp_path):
    until = START + 3600
    h = Harness(tmp_path, until, key=None)
    st = h.tick(until + 300)
    assert st["depth_error"] == S.NO_KEY and st["candles_error"] is None
    assert [c[0] for c in h.fake.calls] == ["hl"] and h.q("SELECT MAX(open_ts) FROM candles WHERE instrument = ? AND interval = '1m'", NAME)[0][0] == until + 2 * 60


def test_a_rejected_key_pauses_the_book_and_reports_why(tmp_path):
    until = START + 3600
    h = Harness(tmp_path, until)
    h.fake.status["history"], h.fake.error_code["history"] = 402, "insufficient_credits"
    st = h.tick(until + 300)
    assert "insufficient_credits" in st["depth_error"] and h.sync._pause > h.fake.now
    calls = len(h.fake.calls)
    h.tick(until + 330)
    assert [c for c in h.fake.calls[calls:] if c[0] == "history"] == []                                                    # пока пауза, запросов нет


def test_only_one_process_updates_the_database(tmp_path):
    h = Harness(tmp_path, START + 3600)
    first, second = h.make(), h.make()
    first.start()
    second.start()
    try:
        assert first.enabled and not second.enabled and "другой процесс" in second.disabled_reason
    finally:
        first.stop()


def test_a_database_replaced_by_rsync_is_picked_up_on_the_next_pass(tmp_path):
    until = START + 3600
    h = Harness(tmp_path, until)
    h.tick(until + 120)
    other = Harness(tmp_path / "new", until)                                                                               # «новая выгрузка с компьютера»: данных до until
    os.replace(other.path, h.path)
    st = h.tick(until + 400)
    assert st["depth_error"] is None and st["added"] >= 5
    assert h.q("SELECT COUNT(*) FROM book WHERE kind = '1m' AND snapshot_ts > ?", until)[0][0] == len(list(h.fake.snapshots(until, until + 400)))


# ---------- L4 ----------
def test_l4_starts_from_the_next_half_hour_when_the_database_has_none_and_never_backfills(tmp_path):
    until = START + 600
    h = Harness(tmp_path, until)
    h.sync = h.make(l4=True)
    h.tick(until + 300)
    assert not [c for c in h.fake.calls if c[0] == "l4"] and h.sync._l4_cursor[NAME] == START + 1800                        # граница получаса ещё впереди
    h.tick(START + 1800 + 210)                                                                                              # now − 90 с = START + 1920: доступны минуты 1860 и 1920
    asked = sorted(int(c[1]["timestamp"]) // 1000 for c in h.fake.calls if c[0] == "l4")
    assert asked == [START + 1800 + 60, START + 1800 + 120] and h.q("SELECT COUNT(*) FROM book WHERE kind = 'l4_1m'") == [(2,)]
    assert h.q("SELECT COUNT(*) FROM book WHERE kind = 'l4_30m_avg'") == [(0,)]
    h.tick(START + 3600 + 100)                                                                                              # окно закончилось: минуты START+1860 … START+3600
    avg = rows_of(h, "l4_30m_avg")
    assert [r["ts"] for r in avg] == [START + 3600] and avg[0]["depths"][0][0] == 1.5 and len(avg[0]["depths"]) == 6
    minutes = rows_of(h, "l4_1m", after=START + 1800)
    assert len(minutes) == 30 and norm(avg[0]) == norm(B.average(START + 3600, minutes)) and minutes[0]["orders"] == 520


def test_l4_continues_after_the_last_minute_in_the_database(tmp_path):
    until = START + 1200
    h = Harness(tmp_path, until, l4_until=START + 1200)
    h.tick(START + 1200 + 400)
    asked = sorted(int(c[1]["timestamp"]) // 1000 for c in h.fake.calls if c[0] == "l4")
    assert asked == [START + 1200 + 60 * k for k in range(1, 6)]                                                            # now − 90 с = START + 1510 → минуты до START + 1500
    assert h.sync.state[NAME]["l4_error"] is None


def test_l4_waits_for_fresh_empty_minutes_and_skips_old_ones_and_follows_the_service_checkpoint(tmp_path):
    until = START + 1200
    h = Harness(tmp_path, until, l4_until=START + 1200)
    h.fake.l4_empty = {START + 1260}
    h.tick(START + 1200 + 300)                                                                                              # минута 1260 пока «нет данных»: ждём, дальше не идём
    assert h.q("SELECT MAX(ts) FROM book WHERE kind = 'l4_1m'") == [(START + 1200,)]
    h.tick(START + 1260 + S.L4_PATIENCE + 100)                                                                              # прошло терпение, а следующие минуты скачались — минута пропущена
    assert h.q("SELECT COUNT(*) FROM book WHERE kind = 'l4_1m' AND ts = ?", START + 1260) == [(0,)]
    assert h.q("SELECT COUNT(*) FROM book WHERE kind = 'l4_1m' AND ts = ?", START + 1320) == [(1,)]
    h2 = Harness(tmp_path / "cp", until, l4_until=START + 1200)
    h2.fake.l4_checkpoint = 400                                                                                             # сервис отстаёт: контрольная точка на 400 с раньше минуты
    h2.tick(START + 1200 + 200)
    assert h2.q("SELECT MAX(ts) FROM book WHERE kind = 'l4_1m'") == [(START + 1200,)]
    h2.tick(START + 1260 + S.L4_PATIENCE + 10)
    assert h2.q("SELECT MAX(ts) FROM book WHERE kind = 'l4_1m'")[0][0] == START + 1260                                     # минута 1260 уже старше терпения и берётся, 1320 — ещё нет


def test_l4_stops_on_a_rejected_key(tmp_path):
    until = START + 1200
    h = Harness(tmp_path, until, l4_until=START + 1200)
    h.fake.status["l4"] = 401
    st = h.tick(START + 1200 + 300)
    assert "401" in st["l4_error"] and h.sync._pause > h.fake.now


def test_status_snapshot_describes_the_sync(tmp_path):
    h = Harness(tmp_path, START + 3600)
    h.tick(START + 3900)
    snap = h.sync.snapshot(NAME)
    assert snap["enabled"] is True and snap["running"] is False and snap["last_tick"] == h.fake.now and snap["candles_error"] is None
    assert snap["credits"] == "1000" and NAME in h.sync.snapshot()["instruments"]
    off = S.TradfiSync(tmp_path / "x.db", None, enabled=False, disabled_reason="выключено (TRADFI_SYNC=false)")
    off.start()
    assert off.snapshot()["enabled"] is False and off.snapshot()["reason"] == "выключено (TRADFI_SYNC=false)"
    assert off.trigger() is False
    assert "meta" in SCHEMA
