"""Режим входа PLATFORM: индикаторы «deep scalp» и «delta index» из файла, который кладут на сервер (только бэктест).

Файл — CSV с колонками exchange, symbol, timeframe, indicator, datetime, value (остальные, например цены свечи, не читаются: сделки считаются по свечам активов, как в обычном режиме).
datetime — ЗАКРЫТИЕ свечи индикатора, UTC: значение известно с этого момента, поэтому бэктест входит не раньше него (open первой минутной свечи от этого времени).
Индикаторы считаются по BTC и применяются к любому активу — как Deep Local / Scalp в обычном режиме.

Файл (PLATFORM_CSV, по умолчанию btc_indicators.csv рядом с базой пользователей, в Docker — /app/data) по сети не передаётся: появился или изменился — сервер читает его в SQLite
(PLATFORM_DB, по умолчанию platform.db там же). Прочитанное остаётся и после удаления файла; новый файл дополняет данные и заменяет совпавшие точки."""
import csv
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone

from .core.topcoins import coin_key

COLUMNS = ("exchange", "symbol", "timeframe", "indicator", "datetime", "value")
INDICATORS = {"deep scalp": "ds", "delta index": "di"}
TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d")     # в порядке возрастания: так они и показываются
_EXCHANGE = re.compile(r"^[a-z0-9_-]{1,30}$")
log = logging.getLogger("platform")

SCHEMA = """
CREATE TABLE IF NOT EXISTS points (exchange TEXT NOT NULL, tf TEXT NOT NULL, ts INTEGER NOT NULL, ds REAL, di REAL, PRIMARY KEY (exchange, tf, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


class PlatformDataError(ValueError):
    """Файл не подходит: текст показывается пользователю как есть."""


def _ts(text):
    t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return int(t.timestamp() * 1000)


def parse_csv(lines):
    """Строки CSV -> ({(биржа, ТФ, время мс): [ds|None, di|None]}, {причина: сколько строк пропущено}). Плохой файл — PlatformDataError."""
    reader = csv.reader(lines)
    try:
        header = next(reader, None)
        if not header:
            raise PlatformDataError("Файл пуст")
        at = {name.strip().lstrip("\ufeff").lower(): i for i, name in enumerate(header)}
        missing = [c for c in COLUMNS if c not in at]
        if missing:
            raise PlatformDataError(f"В файле нет колонок: {', '.join(missing)}. Нужны: {', '.join(COLUMNS)}")
        ex_i, sym_i, tf_i, ind_i, dt_i, val_i = (at[c] for c in COLUMNS)
        points, skipped, last = {}, Counter(), max(at[c] for c in COLUMNS)
        for row in reader:
            if not row:
                continue
            if len(row) <= last:
                skipped["неполная строка"] += 1
                continue
            if coin_key(row[sym_i].strip().upper()) != "BTC":
                skipped["не BTC"] += 1
                continue
            kind = INDICATORS.get(" ".join(row[ind_i].replace("_", " ").split()).lower())
            if kind is None:
                skipped["другой индикатор"] += 1
                continue
            tf, exchange = row[tf_i].strip().lower(), row[ex_i].strip().lower()
            if tf not in TIMEFRAMES or not _EXCHANGE.match(exchange):
                skipped["неизвестные биржа или таймфрейм"] += 1
                continue
            try:
                ts, value = _ts(row[dt_i]), float(row[val_i])
            except (ValueError, OverflowError):
                skipped["не разобраны дата или значение"] += 1
                continue
            if not math.isfinite(value):
                skipped["не разобраны дата или значение"] += 1
                continue
            p = points.get((exchange, tf, ts))
            if p is None:
                p = points[(exchange, tf, ts)] = [None, None]
            p[0 if kind == "ds" else 1] = value
    except (csv.Error, UnicodeDecodeError) as e:
        raise PlatformDataError(f"Это не CSV в UTF-8: {e}") from None
    if not points:
        why = ", ".join(f"{k}: {n}" for k, n in skipped.most_common()) or "в файле только заголовок"
        raise PlatformDataError(f"В файле нет ни одного значения deep scalp / delta index по BTC ({why})")
    return points, dict(skipped)


class PlatformStore:
    def __init__(self, path, csv_path=None):
        self.path = str(path)
        self.csv_path = str(csv_path) if csv_path else None
        self.error = None                # почему не прочитан лежащий сейчас файл
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._seen = None                # отметка файла (время изменения и размер), который уже разобрали или не смогли разобрать
        self._bad = False                # он не подошёл: не перечитываем, пока не изменится
        self._retry_at = 0.0             # база не записалась: не раньше этого времени пробуем снова
        self._rows = {}                  # (биржа, ТФ) -> (версия данных, строки)
        self._sets = None                # (версия данных, datasets()): сводка нужна в каждом расчёте, а проход по всем точкам не бесплатный

    def _conn(self, create=False):
        if create:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        c = sqlite3.connect(self.path, timeout=30)
        if create:
            c.executescript(SCHEMA)
        return closing(c)

    def _query(self, sql, args=()):
        """Чтение; файла нет, в нём ещё нет таблиц или он не читается — пусто: из-за режима PLATFORM остальной сайт падать не должен."""
        if not os.path.exists(self.path):
            return []
        try:
            with self._conn() as c:
                return c.execute(sql, args).fetchall()
        except sqlite3.Error as e:
            if "no such table" not in str(e):
                self.error = f"база {self.path} не читается: {e}"
                log.warning("PLATFORM: %s", self.error)
            return []

    def _done(self, mark):
        """Нужно ли что-то делать с файлом с такой отметкой. Базу удалили («начать заново») — читаем его снова."""
        return time.monotonic() < self._retry_at or (mark == self._seen and (self._bad or os.path.exists(self.path)))

    def sync(self):
        """Файл на сервере появился или изменился — читаем его в базу. Зовётся перед обращением к данным: пока файл тот же, это один stat()."""
        if not self.csv_path:
            return
        try:
            st = os.stat(self.csv_path)
        except OSError:
            self.error = None                                        # файла нет (не клали или убрали после загрузки) — работаем с тем, что уже в базе
            return
        mark = f"{st.st_mtime_ns}:{st.st_size}"
        if self._done(mark):
            return
        with self._sync_lock:
            if self._done(mark):
                return
            error, bad, seen = None, False, mark
            if dict(self._query("SELECT key, value FROM meta")).get("source") != mark:      # этот файл ещё не читали ни мы, ни другой процесс
                try:
                    with open(self.csv_path, encoding="utf-8-sig", newline="") as f:
                        res = self.import_csv(f, os.path.basename(self.csv_path), mark)
                    log.warning("PLATFORM: прочитан %s: точек %d, новых %d, пропущено строк %s", self.csv_path, res["points"], res["added"], res["skipped"] or 0)
                except (PlatformDataError, OSError) as e:
                    error, bad = f"{os.path.basename(self.csv_path)}: {e.strerror if isinstance(e, OSError) else e}", True
                    log.warning("PLATFORM: файл %s не прочитан: %s", self.csv_path, e)
                except sqlite3.Error as e:                          # нет места, прав или база испорчена — попробуем снова через минуту
                    error, seen = f"не записать базу {self.path}: {e}", None
                    self._retry_at = time.monotonic() + 60
                    log.warning("PLATFORM: %s", error)
            self.error, self._bad, self._seen = error, bad, seen

    def import_csv(self, lines, filename=None, source=None):
        """Разбирает файл и добавляет точки в базу одной транзакцией. -> {points, added, skipped, incomplete}. source — отметка файла, чтобы не читать его дважды."""
        points, skipped = parse_csv(lines)
        with self._lock, self._conn(create=True) as c:
            before = c.execute("SELECT COUNT(*) FROM points").fetchone()[0]
            with c:                                                          # транзакция: сбой посреди загрузки не оставляет половину файла
                c.executemany("INSERT INTO points(exchange, tf, ts, ds, di) VALUES (?,?,?,?,?) "
                              "ON CONFLICT(exchange, tf, ts) DO UPDATE SET ds=COALESCE(excluded.ds, ds), di=COALESCE(excluded.di, di)",
                              ((ex, tf, ts, v[0], v[1]) for (ex, tf, ts), v in sorted(points.items())))
                meta = {"version": str(time.time_ns()), "loaded_at": str(int(time.time() * 1000)), "filename": (filename or "")[:200],
                        "skipped": str(sum(skipped.values())), "source": source or ""}
                c.executemany("INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", list(meta.items()))
            added = c.execute("SELECT COUNT(*) FROM points").fetchone()[0] - before
            incomplete = c.execute("SELECT COUNT(*) FROM points WHERE ds IS NULL OR di IS NULL").fetchone()[0]
        return {"points": len(points), "added": added, "skipped": skipped, "incomplete": incomplete}

    def version(self):
        rows = self._query("SELECT value FROM meta WHERE key='version'")
        return rows[0][0] if rows else None

    def datasets(self):
        """Что загружено: [{exchange, tf, count, first_ts, last_ts}] — только точки, где есть оба индикатора."""
        self.sync()
        version = self.version()
        with self._lock:
            if self._sets and self._sets[0] == version:
                return [dict(d) for d in self._sets[1]]
        rows = self._query("SELECT exchange, tf, COUNT(*), MIN(ts), MAX(ts) FROM points WHERE ds IS NOT NULL AND di IS NOT NULL GROUP BY exchange, tf")
        order = {t: i for i, t in enumerate(TIMEFRAMES)}
        out = [{"exchange": e, "tf": t, "count": n, "first_ts": a, "last_ts": b} for e, t, n, a, b in sorted(rows, key=lambda r: (r[0], order.get(r[1], 99)))]
        with self._lock:
            self._sets = (version, out)
        return [dict(d) for d in out]

    def info(self):
        sets = self.datasets()                                               # сначала: читает новый файл, если он есть
        meta = dict(self._query("SELECT key, value FROM meta"))
        return {"datasets": sets, "loaded_at": int(meta["loaded_at"]) if meta.get("loaded_at") else None, "filename": meta.get("filename") or None,
                "skipped": int(meta.get("skipped") or 0), "path": self.csv_path, "error": self.error}

    def rows(self, exchange, tf):
        """Отчёты в том же виде, что у core.entries.load_signals, по возрастанию времени: (ts, local, scalp, liq_long, liq_short, топ-коин, значение, global).
        Delta Index стоит на месте Local, Deep Scalp — на месте Scalp: так режим считается тем же движком, что и обычный."""
        self.sync()
        version = self.version()
        with self._lock:
            cached = self._rows.get((exchange, tf))
            if cached and cached[0] == version:
                return cached[1]
        rows = [(ts, di, ds, None, None, None, None, None) for ts, ds, di in
                self._query("SELECT ts, ds, di FROM points WHERE exchange=? AND tf=? AND ds IS NOT NULL AND di IS NOT NULL ORDER BY ts", (exchange, tf))]
        with self._lock:
            self._rows[(exchange, tf)] = (version, rows)
        return rows

    def first_ts(self):
        self.sync()
        rows = self._query("SELECT MIN(ts) FROM points WHERE ds IS NOT NULL AND di IS NOT NULL")
        return rows[0][0] if rows else None
