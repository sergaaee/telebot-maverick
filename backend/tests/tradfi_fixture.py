"""Синтетическая база режима TradFi для тестов: той же схемы, что у marketdata.db (download/to_sqlite.py из tradfi_smart)."""
import json
import sqlite3
from datetime import datetime, timezone

from app.tradfi.schema import SCHEMA

DAY = 86400
T0 = int(datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc).timestamp())      # понедельник 00:00 UTC
DEPTHS = [1.5, 3, 5, 8]


def connect(path, created="test-1"):
    con = sqlite3.connect(str(path))
    con.executescript(SCHEMA)
    con.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', '1')")
    con.execute("INSERT OR REPLACE INTO meta VALUES ('created_utc', ?)", (created,))
    return con


def add_instrument(con, name="gold", coin="xyz:GOLD", leverage=25, fee=0.18, depths=None):
    con.execute("INSERT OR REPLACE INTO instruments VALUES (?,?,?,?,?,?,?,?)", (name, coin, leverage, fee, "2025-12-22", "2026-03-11", "2026-03-11", json.dumps(depths or DEPTHS)))


def add_candles(con, name, interval, start, count, step, price=100.0, drift=0.0, wiggle=0.0, closes=None):
    """count свечей интервала step секунд с времени start. closes — явные цены закрытия (иначе цена идёт на drift за свечу)."""
    price0, rows = price, []
    for i in range(count):
        o = price0 if i == 0 else rows[-1][5]
        c = closes[i] if closes else o * (1 + drift)
        rows.append((name, interval, start + i * step, start + (i + 1) * step, o, max(o, c) * (1 + wiggle), min(o, c) * (1 - wiggle), c, 1.0, 1))
    con.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    return rows


def add_book(con, name, kind, rows, depths=None):
    """rows: [{ts, snapshot_ts?, gap?, complete?, crossed?, depths: {глубина: (bids, asks, ratio, covered)} | ratios: [..]}]."""
    depths = depths or DEPTHS
    for row in rows:
        ts = row["ts"]
        cursor = con.execute("INSERT INTO book (instrument, kind, ts, snapshot_ts, gap_sec, mid, complete, crossed) VALUES (?,?,?,?,?,?,?,?)",
                             (name, kind, ts, row.get("snapshot_ts", ts - 20), row.get("gap", 20), row.get("mid", 100.0), row.get("complete", 1), row.get("crossed", 0)))
        values = row.get("depths") or {d: (1e6, 1e6 / r if r else 0, r, row.get("covered", 1)) for d, r in zip(depths, row["ratios"])}
        con.executemany("INSERT INTO book_depth VALUES (?,?,?,?,?,?)", [(cursor.lastrowid, d, *v) for d, v in values.items()])


def bump(con, name, past=False):
    key = f"rev_past:{name}" if past else f"rev:{name}"
    old = con.execute("SELECT value FROM meta WHERE name = ?", (key,)).fetchone()
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(int(old[0]) + 1 if old else 1)))
