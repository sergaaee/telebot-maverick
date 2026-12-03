"""Фоновое обновление базы режима TradFi: раз в минуту дописывает в marketdata.db свечи, стакан и получасовые строки (порт dashboard/live.py и live_l4.py из tradfi_smart).

  * свечи — минутные: сначала 0xArchive, при отказе публичный API Hyperliquid; в базу попадают только закрытые и уже «устоявшиеся» свечи;
  * стакан — история 0xArchive после последнего записанного снимка (до PAGES_PER_STEP страниц за проход, остальное — следующим проходом без паузы);
  * получасовые строки — снимки (30m) и средние (30m_avg) из минутных, как это делает tradfi_smart; появляются, когда получен снимок позже их времени;
  * пропуски внутри минутной истории докачиваются один раз после запуска (за последние REPAIR_DAYS суток), затронутые получасовые строки пересчитываются;
  * L4 (полный стакан) — по запросу на минуту: дописывается после последней записанной минуты, а если L4 в базе ещё нет — только с ближайшей границы получаса
    после запуска сервера (историю не докачиваем).

Базу пишет один процесс: замок рядом с ней. Читатели (store.py) узнают об изменениях по меткам meta: rev:<инструмент> — дописан хвост, rev_past:<инструмент> —
изменилось прошлое (пересобраны получасовые строки). Соединение открывается на каждый проход, поэтому база, заменённая целиком (rsync), подхватывается сама.
"""
import fcntl
import json
import sqlite3
import threading
import time
from pathlib import Path

import httpx

from ..timing import timings
from . import bookmath as B
from .oxarchive import HL_MAX, Archive, Stop, hyperliquid_candles

SECOND = 35                 # на какой секунде минуты обновляться: свеча уже закрыта, свежий снимок обычно уже виден
CANDLE_SETTLE = 90          # сек: свеча 0xArchive доводится до окончательной значительно позже закрытия, раньше этого срока в базу не пишется
PAGES_PER_STEP = 20         # страниц истории стакана за проход
HOLE = 70                   # сек: снимки идут чуть реже раза в минуту; пропуск — минута без снимка при разрыве длиннее
SETTLED = 86400             # сек: если по пропуску старше суток сервис ничего не отдал, больше его не спрашиваем
REQUESTS_PER_STEP = 20      # запросов по пропускам за проход
RETRY_AFTER_STOP = 600      # сек: после отказа по ключу или кредитам
L4_DELAY = 90               # сек после начала минуты, раньше которых L4 не запрашивается: через 25 с и позже ответ уже не меняется
L4_PATIENCE = 600           # сек: столько ждут минуту, по которой сервис отвечает «нет данных» или отстаёт сам
L4_CHECKPOINT_LAG = 300     # сек: контрольные точки сервиса идут раз в пару минут; старше — значит, он отстаёт
L4_BATCH = 40               # минут L4 за проход
L4_ATTEMPTS = 6             # после стольких ошибок минута пропускается, если следующие за ней при этом скачиваются
L4_CATCHUP = 72 * 3600      # сек: перерыв в L4 длиннее не докачивается (история L4 тяжёлая: ~2 кредита на минуту)
NO_KEY = "нет ключа: впишите OXARCHIVE_API_KEY в backend/.env и перезапустите сервер"


# ---------- работа с базой ----------
def open_db(path):
    con = sqlite3.connect(str(path), timeout=60, check_same_thread=False)
    con.execute("PRAGMA busy_timeout = 60000")
    return con


def bump(con, name, past=False):
    """Метка изменения для читателей: past — изменилось и прошлое, не только хвост."""
    key = f"rev_past:{name}" if past else f"rev:{name}"
    row = con.execute("SELECT value FROM meta WHERE name = ?", (key,)).fetchone()
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(int(row[0]) + 1 if row else 1)))


def put_row(con, name, kind, row, replace=False):
    """Строка стакана -> book и book_depth. replace — заменить строку с тем же временем (пересборка получасовок). True, если что-то записано."""
    if replace:
        old = [r[0] for r in con.execute("SELECT id FROM book WHERE instrument = ? AND kind = ? AND ts = ?", (name, kind, row["ts"]))]
        for book_id in old:
            con.execute("DELETE FROM book_depth WHERE book_id = ?", (book_id,))
            con.execute("DELETE FROM book WHERE id = ?", (book_id,))
    cursor = con.execute("INSERT OR IGNORE INTO book (instrument, kind, ts, snapshot_ts, gap_sec, mid, complete, crossed, orders, reach_bid_pct, reach_ask_pct) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (name, kind, row["ts"], row["snapshot_ts"], row["gap_sec"], row["mid"], row["complete"], row["crossed"], row["orders"], row["reach_bid_pct"], row["reach_ask_pct"]))
    if not cursor.rowcount:
        return False
    con.executemany("INSERT INTO book_depth VALUES (?,?,?,?,?,?)", [(cursor.lastrowid, *d) for d in row["depths"]])
    return True


def book_rows(con, name, kind, after=None, until=None):
    """Строки стакана вида kind со временем в (after, until] по порядку снимков: тот же вид, что у bookmath."""
    where, args = "instrument = ? AND kind = ? AND crossed IS NOT NULL", [name, kind]
    if after is not None:
        where += " AND ts > ?"
        args.append(after)
    if until is not None:
        where += " AND ts <= ?"
        args.append(until)
    rows = {}
    for book_id, ts, snap, gap, mid, complete, crossed, orders, reach_bid, reach_ask in con.execute(
            f"SELECT id, ts, snapshot_ts, gap_sec, mid, complete, crossed, orders, reach_bid_pct, reach_ask_pct FROM book WHERE {where} ORDER BY snapshot_ts, ts", args):
        rows[book_id] = {"ts": ts, "snapshot_ts": snap, "gap_sec": gap, "mid": mid, "complete": complete, "crossed": crossed, "orders": orders,
                         "reach_bid_pct": reach_bid, "reach_ask_pct": reach_ask, "depths": []}
    if rows:
        for book_id, depth, bids, asks, ratio, covered in con.execute(
                f"SELECT book_id, depth, bids_usd, asks_usd, ratio, covered FROM book_depth WHERE book_id IN (SELECT id FROM book WHERE {where}) ORDER BY book_id, depth", args):
            rows[book_id]["depths"].append((depth, bids, asks, ratio, covered))
    return list(rows.values())


def last_time(con, name, kind, column="ts"):
    return con.execute(f"SELECT MAX({column}) FROM book WHERE instrument = ? AND kind = ? AND crossed IS NOT NULL", (name, kind)).fetchone()[0]


def find_gaps(con, name, since_snapshot=0):
    """Пропуски минутной истории: пары (снимок до, снимок после), между которыми есть минута без снимка и прошло больше HOLE секунд. Пропуски, про которые
    известно, что данных нет (таблица gaps), не возвращаются."""
    known = {(a, b) for a, b in con.execute("SELECT from_ts, to_ts FROM gaps WHERE instrument = ?", (name,))}
    gaps, previous = [], None
    for ts, snap in con.execute("SELECT ts, snapshot_ts FROM book WHERE instrument = ? AND kind = '1m' AND snapshot_ts >= ? ORDER BY snapshot_ts", (name, since_snapshot)):
        if previous and snap - previous[1] > HOLE and ts - previous[0] >= 120 and (previous[1], snap) not in known:
            gaps.append((previous[1], snap))
        previous = (ts, snap)
    return gaps


class TradfiSync:
    """Обновление базы TradFi в фоновом потоке. key_fn — ключ 0xArchive (или None); instruments — какие инструменты обновлять (пусто — все из базы)."""

    def __init__(self, path, key_fn, instruments=(), enabled=True, l4=True, repair_days=30.0, disabled_reason=None, client=None, hl_client=None,
                 clock=time.time, sleep=time.sleep, on_change=None):
        self.path = Path(path)
        self._key_fn = key_fn
        self.only = [x.lower() for x in instruments]
        self.enabled, self.l4_enabled, self.repair_days = enabled, l4, repair_days
        self.disabled_reason = None if enabled else disabled_reason
        self._client, self._hl_client, self.clock, self._sleep, self.on_change = client, hl_client, clock, sleep, on_change
        self.state = {}                 # инструмент -> состояние для страницы
        self.running = False
        self.last_tick = None
        self._pause = 0                 # до какого времени не трогаем 0xArchive после отказа по ключу/кредитам
        self._more = False
        self._repair_done = {}          # инструмент -> завершена ли докачка пропусков после запуска
        self._tried = {}                # инструмент -> пропуски, которые уже пробовали в этом запуске
        self._touched = {}              # инструмент -> концы получасовых окон, в которые докачка пропусков добавила минуты
        self._l4_cursor, self._l4_attempts, self._l4_empty = {}, {}, {}
        self._stop, self._wake, self._thread, self._lock = threading.Event(), threading.Event(), None, None
        self._archive = None
        self._archive_key = None

    # ---------- запуск ----------
    def start(self):
        if not self.enabled or self._thread:
            return
        try:                            # базу пишет один процесс: иначе строки задвоились бы
            self._lock = open(self.path.parent / ".tradfi_sync.lock", "w")
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            self.enabled, self.disabled_reason = False, f"базу уже обновляет другой процесс или нет доступа к папке ({e.strerror or e})"
            return
        self._thread = threading.Thread(target=self._loop, name="tradfi-sync", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def trigger(self):
        if not self.enabled or self.running:
            return False
        self._wake.set()
        return True

    def _loop(self):
        while not self._stop.is_set():
            self.run_once()
            now = self.clock()
            self._wake.wait(1 if self._more else (SECOND - now) % 60 or 60)
            self._wake.clear()

    def snapshot(self, name=None):
        """Состояние для страницы: общее или по инструменту (last_error — первая ошибка любой из частей обновления)."""
        common = {"enabled": self.enabled, "reason": self.disabled_reason, "running": self.running, "last_tick": self.last_tick,
                  "credits": self._archive.credits if self._archive else None, "l4": self.l4_enabled}
        if name is not None:
            st = self.state.get(name, {})
            errors = [st.get(k) for k in ("error", "candles_error", "depth_error", "half_error", "repair_error", "l4_error")]
            return {**common, **st, "last_error": next((e for e in errors if e), None)}
        return {**common, "instruments": self.state}

    # ---------- проход ----------
    def archive(self):
        key = self._key_fn() if self._key_fn else None
        if not key:
            self._archive = None
            return None
        if self._archive is None or key != self._archive_key:
            self._archive, self._archive_key = Archive(key, self._client, self._sleep), key
        return self._archive

    def names(self, con):
        found = [row[0] for row in con.execute("SELECT name FROM instruments ORDER BY name")]
        return [n for n in found if not self.only or n.lower() in self.only]

    def run_once(self):
        """Один проход по всем инструментам: свечи, минутный стакан, получасовые строки, L4, пропуски. Ошибка одной части не мешает другим."""
        if not self.path.is_file():
            return
        self.running = True
        self._more = False
        try:
            try:
                con = open_db(self.path)
                names = self.names(con)
            except sqlite3.Error as e:
                self.state["_error"] = {"error": f"база не открылась: {e}"}
                return
            self.state.pop("_error", None)
            try:
                for name in names:
                    try:
                        with timings.measure("tradfi.sync", instrument=name):
                            self.update_instrument(con, name)
                    except Exception as e:                       # сбой одного инструмента не должен останавливать остальные и поток
                        self.state.setdefault(name, {})["error"] = f"{type(e).__name__}: {e}"[:300]
            finally:
                con.close()
        finally:
            self.running = False
            self.last_tick = self.clock()

    def update_instrument(self, con, name):
        st = self.state.setdefault(name, {})
        for key, value in {"candles_error": None, "depth_error": None, "half_error": None, "repair_error": None, "l4_error": None, "error": None,
                           "catching_up": False, "repairing": not self._repair_done.get(name), "gaps_left": None, "updated": None, "added": 0}.items():
            st.setdefault(key, value)
        st["error"] = None
        coin, depths = con.execute("SELECT coin, depths FROM instruments WHERE name = ?", (name,)).fetchone()
        depths = [float(d) for d in json.loads(depths)]
        tail = past = False
        key_archive = self.archive()

        def guard(label, field, action, *args):
            try:
                result = action(*args)
                st[field] = None
                return result
            except Stop as e:
                self._pause = self.clock() + RETRY_AFTER_STOP
                st[field] = f"{label}: {e}"[:300]
            except (Exception, SystemExit) as e:             # SystemExit — так сообщают об отказе функции выгрузки
                st[field] = f"{label}: {type(e).__name__}: {e}"[:300]
            return False

        tail |= bool(guard("свечи", "candles_error", self.update_candles, con, name, coin, key_archive))
        depth_ok = key_archive is not None and self.clock() >= self._pause
        if depth_ok:
            tail |= bool(guard("стакан", "depth_error", self.update_depth, con, name, coin, depths, key_archive, st))
        else:
            st["depth_error"] = NO_KEY if key_archive is None else st.get("depth_error")
        tail |= bool(guard("получасовые строки", "half_error", self.update_half_hours, con, name))
        if depth_ok and not st["depth_error"] and not st["catching_up"] and not self._repair_done.get(name):
            past |= bool(guard("пропуски", "repair_error", self.repair, con, name, coin, depths, key_archive, st))
        if self.l4_enabled and key_archive is not None and self.clock() >= self._pause:
            tail |= bool(guard("L4", "l4_error", self.update_l4, con, name, coin, key_archive))
        if tail or past:
            with con:
                bump(con, name)
                if past:
                    bump(con, name, past=True)
            if self.on_change:
                self.on_change(name, past)
        st["updated"] = self.clock()

    # ---------- свечи ----------
    def update_candles(self, con, name, coin, archive):
        """Дописывает закрытые минутные свечи после последней в базе (и пересчитанную последнюю). True — что-то изменилось."""
        row = con.execute("SELECT open_ts, open, high, low, close FROM candles WHERE instrument = ? AND interval = '1m' ORDER BY open_ts DESC LIMIT 1", (name,)).fetchone()
        if row is None:
            return False                              # свечей инструмента в базе нет: с нуля не качаем
        last = row[0]
        now = self.clock()
        found, problem = [], None
        if archive is not None and self.clock() >= self._pause:
            try:
                found = archive.candles(coin, last, now)
            except (Stop, RuntimeError, httpx.HTTPError) as e:
                problem = e
        if not found:
            if (now - last) / 60 >= HL_MAX - 5:
                raise RuntimeError("перерыв длиннее, чем отдаёт Hyperliquid" + (f" ({problem})" if problem else ": нужен ключ 0xArchive"))
            found = hyperliquid_candles(coin, last, now, self._hl_client)
        closed = {c["open_ts"]: c for c in found if c["close_ts"] <= now - CANDLE_SETTLE and c["open_ts"] >= last}
        new = [c for t, c in sorted(closed.items()) if t > last]
        revised = closed.get(last)
        if revised and tuple(revised[k] for k in ("open", "high", "low", "close")) == tuple(row[1:]):
            revised = None
        batch = ([revised] if revised else []) + new
        if batch:
            with con:
                con.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?,?)",
                                [(name, "1m", c["open_ts"], c["close_ts"], c["open"], c["high"], c["low"], c["close"], c["volume"], c["trades"]) for c in batch])
        return bool(batch)

    # ---------- минутный стакан ----------
    def update_depth(self, con, name, coin, depths, archive, st):
        last = con.execute("SELECT MAX(snapshot_ts) FROM book WHERE instrument = ? AND kind = '1m'", (name,)).fetchone()[0]
        now = self.clock()
        after = last if last is not None else now - 3600
        st["catching_up"] = False
        added = 0
        for number, (items, final) in enumerate(archive.history_pages(coin, after, now), 1):
            rows = []
            for item in items:
                taken = B.moment(item["timestamp"])
                if after < taken < now:
                    row = B.minute_row(item, taken, depths)
                    if row:
                        rows.append(row)
            if rows:
                with con:
                    added += sum(put_row(con, name, "1m", row) for row in sorted(rows, key=lambda r: r["snapshot_ts"]))
            if number == PAGES_PER_STEP and not final:
                st["catching_up"] = self._more = True
                break
        st["added"] += added
        return bool(added)

    # ---------- получасовые строки ----------
    def update_half_hours(self, con, name):
        """Дописывает получасовые строки после последней имеющейся (только в те виды, что в базе есть)."""
        changed = False
        for kind in ("30m", "30m_avg"):
            done = last_time(con, name, kind)
            if done is None:
                continue
            minutes = book_rows(con, name, "1m", after=done - B.MAX_GAP)           # снимок строки может быть чуть раньше начала получаса: берём с запасом
            if not minutes:
                continue
            if kind == "30m":
                rows = list(B.snapshot_rows(minutes, done))
            else:
                latest = minutes[-1]["snapshot_ts"]
                rows = [B.average(end, window) for end, window in B.windows([r for r in minutes if r["ts"] > done]) if end < latest]
            if rows:
                with con:
                    changed |= any([put_row(con, name, kind, row) for row in rows])
        return changed

    def rebuild_windows(self, con, name, ends):
        """Пересчитывает получасовые строки с концами ends по минутным (после докачки пропусков): отличающиеся заменяются. True — прошлое изменилось."""
        changed = False
        for end in sorted(ends):
            minutes = book_rows(con, name, "1m", after=end - B.HALF - B.MAX_GAP, until=end + 600)
            latest = minutes[-1]["snapshot_ts"] if minutes else 0
            window = [r for r in minutes if end - B.HALF < r["ts"] <= end]
            fresh = {}
            if window and end < latest and last_time(con, name, "30m_avg") is not None:
                fresh["30m_avg"] = B.average(end, window)
            if last_time(con, name, "30m") is not None:
                made = [r for r in B.snapshot_rows(minutes) if r["ts"] == end]
                if made:
                    fresh["30m"] = made[-1]
            for kind, row in fresh.items():
                old = book_rows(con, name, kind, after=end - 1, until=end)
                if not old or old[0] != row:
                    with con:
                        put_row(con, name, kind, row, replace=True)
                    changed = True
        return changed

    # ---------- пропуски ----------
    def repair(self, con, name, coin, depths, archive, st):
        """Очередная порция пропусков минутной истории (за последние repair_days суток); когда они кончились — пересчёт получасовых строк. True — прошлое изменилось."""
        since = self.clock() - self.repair_days * 86400
        tried = self._tried.setdefault(name, set())
        gaps = [g for g in find_gaps(con, name, since) if g not in tried]
        st["gaps_left"] = len(gaps)
        mine = self._touched.setdefault(name, set())
        if gaps:
            asked = 0
            for gap in reversed(gaps):                   # сначала свежие
                if asked >= REQUESTS_PER_STEP:
                    break
                found, complete = [], True
                for items, final in archive.history_pages(coin, *gap):
                    asked += 1
                    for item in items:
                        taken = B.moment(item["timestamp"])
                        if gap[0] < taken < gap[1]:
                            row = B.minute_row(item, taken, depths)
                            if row:
                                found.append(row)
                    if asked >= REQUESTS_PER_STEP and not final:
                        complete = False                 # длинный пропуск: остаток найдётся в следующем проходе
                        break
                if found:
                    with con:
                        for row in sorted(found, key=lambda r: r["snapshot_ts"]):
                            if put_row(con, name, "1m", row):
                                mine.add(-(-row["ts"] // B.HALF) * B.HALF)
                                st["added"] += 1
                if complete:
                    tried.add(gap)
                    if not found and self.clock() - gap[1] > SETTLED:
                        with con:
                            con.execute("INSERT OR IGNORE INTO gaps VALUES (?,?,?)", (name, gap[0], gap[1]))
            st["gaps_left"] = max(0, len(gaps) - sum(1 for g in gaps if g in tried))
            self._more = True
            return False
        changed = self.rebuild_windows(con, name, mine) if mine else False
        mine.clear()
        self._repair_done[name] = True
        st["repairing"], st["gaps_left"] = False, 0
        return changed

    # ---------- L4 ----------
    def update_l4(self, con, name, coin, archive):
        """Дописывает минуты L4 и получасовые средние. True — что-то записано."""
        now = self.clock()
        last = last_time(con, name, "l4_1m")
        if last is None:
            if name not in self._l4_cursor:               # L4 в базе нет: историю не докачиваем, пишем с ближайшей границы получаса после запуска
                self._l4_cursor[name] = -(-int(now) // B.HALF) * B.HALF
            cursor = self._l4_cursor[name]
        else:
            cursor = max(self._l4_cursor.get(name, 0), int(last), int(now - L4_CATCHUP) // 60 * 60)
        until = int(now - L4_DELAY) // 60 * 60
        batch = list(range(cursor + 60, until + 1, 60))[:L4_BATCH]
        rows, error = [], None
        if batch:
            results = {m: archive.l4(coin, m) for m in batch}
            for result in results.values():
                if result["kind"] == "fatal":
                    raise Stop(result["message"])
                if result["kind"] == "rate":
                    self._pause = max(self._pause, self.clock() + (result["wait"] or 5))
            good = [m for m, r in results.items() if r["kind"] == "ok"]
            for minute in batch:
                result = results[minute]
                verdict = self._l4_verdict(result, bool(good) and good[-1] > minute, now)
                if verdict == "wait":
                    error = result["message"] if result["kind"] in ("server", "network", "bad") else None
                    break
                if verdict == "take" and result["row"]:
                    rows.append(result["row"])
                cursor = minute
            self._l4_cursor[name] = cursor
        changed = False
        if rows:
            with con:
                changed = any([put_row(con, name, "l4_1m", row) for row in rows])
        changed |= self.update_l4_averages(con, name)
        self._more = self._more or (len(batch) == L4_BATCH and cursor == batch[-1])
        if error:
            raise RuntimeError(error)
        return changed

    def _l4_verdict(self, result, later, now):
        """take — строку можно записать, wait — спросить позже, skip — пропустить (останется пропуском). later — скачалась ли какая-нибудь минута после этой."""
        kind, minute = result["kind"], result["minute"]
        age = now - minute
        if kind == "ok":
            behind = result["checkpoint"] is not None and minute - result["checkpoint"] > L4_CHECKPOINT_LAG
            return "wait" if behind and age < L4_PATIENCE else "take"
        if kind == "empty":                               # по свежей минуте «нет данных» может значить «ещё нет»
            return "skip" if age >= L4_PATIENCE and (later or age >= 6 * L4_PATIENCE) else "wait"
        if kind in ("server", "bad", "network"):
            self._l4_attempts[minute] = self._l4_attempts.get(minute, 0) + 1
            if self._l4_attempts[minute] >= L4_ATTEMPTS and later:
                return "skip"
        return "wait"

    def update_l4_averages(self, con, name):
        done = last_time(con, name, "l4_30m_avg")
        minutes = book_rows(con, name, "l4_1m", after=done)
        if not minutes:
            return False
        latest = minutes[-1]["ts"]
        # минута L4 — стакан на её начало, поэтому получасовка готова, как только записана её последняя минута
        rows = [B.average(end, window) for end, window in B.windows(minutes) if end <= latest]
        if not rows:
            return False
        with con:
            return any([put_row(con, name, "l4_30m_avg", row) for row in rows])
