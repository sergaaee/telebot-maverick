"""Чтение базы режима TradFi (marketdata.db): инструменты, свечи, стакан, флаги тренда и окно свечей для графика.

Правила разбора те же, что в дашборде tradfi_smart (dashboard/server.py), чтобы наборы настроек давали те же числа:
  * снимок стакана идёт в расчёт, только если в нём есть crossed и он не дальше MAX_GAP секунд от своего момента;
  * глубине верим по-разному: у минутных и средних строк (есть covered) — если глубина покрыта во всех минутах и стакан не пересечён,
    у получасовых снимков (covered нет) — по признаку complete и тому, что объём на глубине не равен объёму на следующей;
  * фильтр тренда: для каждого снимка знак «цена минус EMA» по последней закрытой свече каждого таймфрейма, без заглядывания вперёд.

База дописывается другим потоком (sync.py), а при переносе файла (rsync) может быть заменена целиком: читатель открывает её на каждый запрос,
а кеши сбрасываются по отметкам meta (rev:<инструмент> — изменились последние данные, rev_past:<инструмент> — изменились данные в прошлом).
"""
import json
from array import array
import sqlite3
import threading
import time
from bisect import bisect_left, bisect_right
from datetime import datetime, timezone
from pathlib import Path

from ..core.atr import build_atr_columns
from ..data import TIMEFRAMES
from ..timing import timings
from .schema import BOOK_KINDS, CANDLE_INTERVALS

MAX_GAP = 120            # сек: снимок, отстоящий от своего момента дальше, не используется
MAX_ENTRY_LAG = 300      # сек: на столько минутная свеча может отстоять от момента снимка
TREND_PERIODS = [10, 20, 50, 100, 200]
TREND_FRAMES = ["1h", "4h", "1d", "1w", "1M"]
FRAME_SECONDS = {"1h": 3600, "4h": 14400, "1d": 86400, "1w": 7 * 86400, "1M": 31 * 86400}
INFO_TTL = 5.0              # сек: справочник инструментов не перечитывается чаще


def depth_label(value):
    """Глубина, % -> подпись, как в наборах: 1.5 -> «1.5», 3.0 -> «3»."""
    value = float(value)
    return str(int(value)) if value.is_integer() else repr(value)


def ema(closes, period):
    """Первое значение — SMA первых period цен, дальше alpha = 2 / (period + 1) (как в дашборде индексов)."""
    out = [None] * len(closes)
    if len(closes) < period:
        return out
    alpha = 2 / (period + 1)
    out[period - 1] = sum(closes[:period]) / period
    for i in range(period, len(closes)):
        out[i] = closes[i] * alpha + out[i - 1] * (1 - alpha)
    return out


def reliability(values, complete, crossed):
    """Можно ли верить отношению на каждой глубине. values — [(bids, asks, ratio, covered) или None] по глубинам инструмента.
    У строк с covered (минутные, средние, L4) верим, если глубина покрыта во всех минутах и стакан не пересечён; у получасовых снимков (covered нет) —
    по признаку complete и тому, что объём на глубине не равен объёму на следующей (граница тогда точно покрыта; про самую глубокую это неизвестно)."""
    averaged = bool(values) and values[0] is not None and values[0][3] is not None
    ok = []
    for i, v in enumerate(values):
        if v is None:
            ok.append(False)
        elif averaged:
            ok.append(crossed == 0 and v[3] == 1)
        else:
            good = crossed != 1
            if good and complete == 0:
                nxt = values[i + 1] if i + 1 < len(values) else None
                good = nxt is not None and v[0] != nxt[0] and v[1] != nxt[1]
            ok.append(good)
    return ok


class DbUnavailable(FileNotFoundError):
    """База TradFi недоступна: нет файла, нет прав или это не та база. Текст — причина по-русски."""


class Snapshot:
    """Снимок стакана: время (сек), отношения bids/asks по глубинам инструмента, можно ли им верить, знаки тренда."""
    __slots__ = ("time", "ratios", "ok", "trend")

    def __init__(self, time_, ratios, ok):
        self.time, self.ratios, self.ok, self.trend = time_, ratios, ok, None


def _ints(seq):
    """Колонка времён в int64 (в 4 раза компактнее списка Python)."""
    try:
        return array("q", seq)
    except TypeError:
        return array("q", [int(x) for x in seq])


def _floats(seq):
    """Колонка цен в float64."""
    return array("d", seq)


class Minutes:
    """Минутные свечи колонками (секунды Unix): start — открытие, end — закрытие. Колонки — массивы array (int64 и float64), а не списки Python: год минут одного инструмента
    занимает десятки мегабайт вместо сотен, а срезы, bisect, len и индексы работают так же. После создания не меняется: обновление строит новый объект."""
    __slots__ = ("start", "end", "o", "h", "l", "c", "_ms", "_atr", "parent")

    def __init__(self, start=None, end=None, o=None, h=None, l=None, c=None, parent=None):
        self.start, self.end = _ints(start if start is not None else ()), _ints(end if end is not None else ())
        self.o, self.h, self.l, self.c = (_floats(x if x is not None else ()) for x in (o, h, l, c))
        self._ms = None
        self._atr = {}
        self.parent = parent                 # у среза (диапазон дат, хвост позиции) — вся история, из которой он вырезан: ATR считается по ней, чтобы был прогрев

    def atr(self, tf, period):
        """-> функция at(секунды Unix): ATR (в цене) по последней закрытой свече таймфрейма tf на этот момент или None, если свечей меньше периода. Считается один раз на (tf, period)."""
        src = self.parent or self
        key = (tf, period)
        fn = src._atr.get(key)
        if fn is None:
            fn = src._atr[key] = build_atr_columns(src.start, src.h, src.l, src.c, tf, period)
        return fn

    def __len__(self):
        return len(self.start)

    def ms(self):
        """Времена открытия в мс (для окна графика); считаются один раз."""
        if self._ms is None:
            self._ms = array("q", (t * 1000 for t in self.start))
        return self._ms


class TrendBase:
    """Закрытия и EMA по таймфреймам; закрытия хранятся по концу свечи таймфрейма и дополняются только с хвоста."""

    def __init__(self):
        self.closes = {frame: {} for frame in TREND_FRAMES}   # конец свечи таймфрейма -> ((закрытие свечи источника, крупность источника), цена)
        self.seen = {}                                        # (таймфрейм, интервал) -> последнее виденное открытие
        self.latest = {frame: 0 for frame in TREND_FRAMES}    # самое позднее закрытие среди свечей, ушедших в таймфрейм
        self.frames = {}                                      # таймфрейм -> (концы, [EMA по периодам])
        self.stamp = None                                     # отметка данных, по которым посчитано: не менялась — пересчитывать нечего


def _bucket_sql(frame):
    """Выражение SQL: конец свечи таймфрейма, в которую попадает открытие open_ts."""
    if frame == "1M":
        return "CAST(strftime('%s', open_ts, 'unixepoch', 'start of month', '+1 month') AS INTEGER)"
    if frame == "1w":   # неделя с понедельника, а 1 января 1970 был четверг
        return "((((open_ts / 86400 + 3) / 7 + 1) * 7 - 3) * 86400)"
    step = FRAME_SECONDS[frame]
    return f"((open_ts / {step} + 1) * {step})"


class TradfiStore:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._info = (0.0, None)
        self._minutes = {}      # инструмент -> (стамп, Minutes)
        self._book = {}         # (инструмент, источник) -> (стамп прошлого, [Snapshot])
        self._trend = {}        # инструмент -> TrendBase
        self._past = {}         # инструмент -> последняя виденная отметка rev_past

    # ---------- соединение и справочник ----------
    def _connect(self, mode):
        return sqlite3.connect(f"{self.path.resolve().as_uri()}?mode={mode}", uri=True, timeout=30, check_same_thread=False)

    def _con(self):
        """Соединение только для чтения (если файл не пускает на запись — открывается «только чтение», читать базу это не мешает; писать будет только автообновление).
        Файла нет, нет прав или в файле нет таблиц режима — DbUnavailable (это FileNotFoundError) с причиной по-русски (её показывает problem())."""
        if not self.path.exists():
            raise DbUnavailable(f"файл {self.path} не найден")
        if self.path.is_dir():
            raise DbUnavailable(f"{self.path} — папка, а не файл базы")
        last = None
        for mode in ("rw", "ro"):
            try:
                con = self._connect(mode)
            except sqlite3.Error as e:
                last = e
                continue
            try:
                con.execute("PRAGMA query_only = ON")
                con.execute("SELECT 1 FROM meta LIMIT 1")
                return con
            except sqlite3.Error as e:
                con.close()
                last = e
                if "unable to open" not in str(e):        # открылась, но это не та база (или файл повреждён): повторять «только чтение» незачем
                    break
        if last is not None and "unable to open" in str(last):
            raise DbUnavailable(f"нет прав на чтение файла {self.path} (под этим пользователем он не открывается; в Docker файл должен принадлежать пользователю app: "
                                f"docker compose exec -u root backend chown app:app {self.path})")
        raise DbUnavailable(f"файл {self.path} не похож на базу TradFi (marketdata.db из tradfi_smart): {last}")

    def problem(self):
        """Почему режим выключен — текст по-русски; None, если база открывается и в ней есть таблицы режима."""
        try:
            with self._con() as con:
                if con.execute("SELECT value FROM meta WHERE name = 'schema_version'").fetchone() is None:
                    return f"в файле {self.path} нет отметки версии схемы (это не база marketdata.db или она собрана старой версией to_sqlite.py)"
        except DbUnavailable as e:
            return str(e)
        except sqlite3.Error as e:
            return f"файл {self.path} не читается: {e}"
        return None

    def available(self):
        """Есть ли база с таблицами режима. Без неё режим выключен."""
        try:
            with self._con() as con:
                return con.execute("SELECT value FROM meta WHERE name = 'schema_version'").fetchone() is not None
        except (FileNotFoundError, sqlite3.Error):
            return False

    def _meta(self, con, name):
        row = con.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
        return row[0] if row else None

    def instruments(self):
        """[{id, coin, max_leverage, fee, depths, sources, intervals, ready, first_ts, last_ts}] по имени инструмента."""
        with self._lock:
            at, cached = self._info
            if cached is not None and time.time() - at < INFO_TTL:
                return cached
        found = []
        try:
            with self._con() as con:
                for name, coin, leverage, fee, launch, candles_since, book_since, depths in con.execute(
                        "SELECT name, coin, max_leverage, fee, launch, candles_since, book_since, depths FROM instruments ORDER BY name").fetchall():
                    kinds = {kind for kind in set(BOOK_KINDS.values()) | {"1m"}
                             if con.execute("SELECT 1 FROM book WHERE instrument = ? AND kind = ? LIMIT 1", (name, kind)).fetchone()}
                    intervals = [i for i in CANDLE_INTERVALS
                                 if con.execute("SELECT 1 FROM candles WHERE instrument = ? AND interval = ? LIMIT 1", (name, i)).fetchone()]
                    first, last = con.execute("SELECT MIN(open_ts), MAX(open_ts) FROM candles WHERE instrument = ? AND interval = '1m'", (name,)).fetchone()
                    sources = [source for source, kind in BOOK_KINDS.items() if kind in kinds]
                    found.append({"id": name, "coin": coin, "max_leverage": leverage, "fee": fee, "launch": launch, "candles_since": candles_since,
                                  "book_since": book_since, "depths": [depth_label(d) for d in json.loads(depths)], "sources": sources,
                                  "intervals": intervals, "ready": bool(sources and "1m" in intervals), "first_ts": first, "last_ts": last})
        except (FileNotFoundError, sqlite3.Error):
            found = []
        with self._lock:
            self._info = (time.time(), found)
        return found

    def info(self, name):
        items = self.instruments()
        for item in items:
            if item["id"] == name:
                return item
        if not items and not self.available():
            raise DbUnavailable(f"файл {self.path} не найден")
        raise KeyError(f"Неизвестный инструмент '{name}'. Доступны: {', '.join(i['id'] for i in self.instruments()) or 'нет данных'}")

    def default_source(self, name):
        sources = self.info(name)["sources"]
        return "snapshot" if "snapshot" in sources else "average" if "average" in sources else (sources[0] if sources else None)

    # ---------- отметки изменений ----------
    def version(self, name):
        """Строка, которая меняется, когда в базе появились НОВЫЕ ПОЛУЧАСОВЫЕ данные стакана (снимок, среднее за 30 минут, L4) или пересобрано прошлое / заменён файл базы: по ней страница
        и страницы мониторинга и портфеля решают, пора ли пересчитывать стратегии. Минутные свечи и минутный стакан на неё не влияют — вход по перекосу возможен только на новой
        получасовке, поэтому раз в минуту ничего пересчитывать не нужно (позиции по сигналам досчитываются отдельно, по свечам, это дёшево)."""
        with timings.measure("tradfi.version"), self._con() as con:                   # если база занята записью обновления, чтение ждёт — по этому названию видно
            past = f"{self._meta(con, f'rev_past:{name}') or '0'}.{self._meta(con, 'created_utc') or ''}"
            books = [con.execute("SELECT ts FROM book WHERE instrument = ? AND kind = ? ORDER BY ts DESC LIMIT 1", (name, kind)).fetchone()
                     for kind in BOOK_KINDS.values()]
        return "-".join([past, *[str(b[0]) if b else "0" for b in books]])

    def stamp(self, name):
        """Отметка ЛЮБОГО изменения данных инструмента, в том числе новых минутных свечей (version — только получасовые данные и пересборка прошлого)."""
        with self._con() as con:
            rev = self._meta(con, f"rev:{name}") or "0"
            last = con.execute("SELECT MAX(open_ts) FROM candles WHERE instrument = ? AND interval = '1m'", (name,)).fetchone()[0]
        return f"{rev}-{last}-{self.version(name)}"

    def _drop_if_past_changed(self, con, name):
        """Данные в прошлом изменились (пересобраны получасовые строки, заменён файл базы): кеши инструмента сбрасываются."""
        # rev_past — данные в прошлом пересобрал sync.py; created_utc — файл базы целиком заменён (например, rsync при работающем сервере)
        past = f"{self._meta(con, f'rev_past:{name}') or '0'}|{self._meta(con, 'created_utc') or ''}"
        with self._lock:
            if self._past.get(name, past) != past:
                self._minutes.pop(name, None)
                self._trend.pop(name, None)
                for key in [k for k in self._book if k[0] == name]:
                    del self._book[key]
            self._past[name] = past
        return past

    # ---------- свечи ----------
    def minutes(self, name):
        """Минутные свечи инструмента (неизменяемый объект; при новых данных возвращается новый)."""
        with self._con() as con:
            self._drop_if_past_changed(con, name)
            stamp = (self._meta(con, f"rev:{name}"), con.execute("SELECT MAX(open_ts) FROM candles WHERE instrument = ? AND interval = '1m'", (name,)).fetchone()[0])
            with self._lock:
                cached = self._minutes.get(name)
            if cached and cached[0] == stamp:
                return cached[1]
            old = cached[1] if cached else None
            keep = max(0, len(old) - 3) if old else 0          # последние свечи могли быть пересчитаны: перечитываются
            since = old.start[keep] if old and len(old) else 0
            cursor = con.execute("SELECT open_ts, close_ts, open, high, low, close FROM candles WHERE instrument = ? AND interval = '1m' AND open_ts >= ? ORDER BY open_ts",
                                 (name, since))
            new = Minutes(old.start[:keep], old.end[:keep], old.o[:keep], old.h[:keep], old.l[:keep], old.c[:keep]) if old else Minutes()
            while True:                                         # порциями: все полмиллиона строк разом (кортежи Python) на пике занимали бы сотни мегабайт
                rows = cursor.fetchmany(20_000)
                if not rows:
                    break
                for opened, closed, o, h, l, c in rows:
                    new.start.append(opened)
                    new.end.append(closed)
                    new.o.append(o)
                    new.h.append(h)
                    new.l.append(l)
                    new.c.append(c)
        with self._lock:
            self._minutes[name] = (stamp, new)
        return new

    def native_tf(self, name):
        return 60

    def window(self, name, start_ms, end_ms, max_bars, tf=None):
        """Свечи графика в [start_ms, end_ms] — как DataStore.window: без tf таймфрейм подбирается так, чтобы баров было не больше max_bars;
        с tf (сек) свечи агрегируются до него. Возвращает (tf, [[время сек, o, h, l, c]], обрезано ли)."""
        self.info(name)                                             # неизвестный инструмент — KeyError (в API 422)
        m = self.minutes(name)
        if not len(m):
            raise FileNotFoundError(f"В базе нет минутных свечей {name}")
        ts, native = m.ms(), self.native_tf(name)
        lo = bisect_left(ts, start_ms) if start_ms is not None else 0
        hi = bisect_right(ts, end_ms) if end_ms is not None else len(ts)
        span_s = max(((ts[hi - 1] - ts[lo]) / 1000) if hi > lo else 0, 1)
        truncated = False
        if tf is None:
            tf = next((t for t in TIMEFRAMES if t >= native and span_s / t <= max_bars), TIMEFRAMES[-1])
        else:
            tf = max(int(tf), native)
            if span_s / tf > max_bars:
                truncated = True
                lo = max(lo, bisect_left(ts, ts[hi - 1] - max_bars * tf * 1000)) if hi > lo else lo
        if tf == native:
            return tf, [[m.start[i], m.o[i], m.h[i], m.l[i], m.c[i]] for i in range(lo, hi)], truncated
        bars, cur = [], None
        for i in range(lo, hi):
            b = m.start[i] // tf * tf
            if cur is None or cur[0] != b:
                if cur:
                    bars.append(cur)
                cur = [b, m.o[i], m.h[i], m.l[i], m.c[i]]
            else:
                if m.h[i] > cur[2]:
                    cur[2] = m.h[i]
                if m.l[i] < cur[3]:
                    cur[3] = m.l[i]
                cur[4] = m.c[i]
        if cur:
            bars.append(cur)
        return tf, bars, truncated

    # ---------- тренд ----------
    def _trend_base(self, con, name):
        with self._lock:
            base = self._trend.get(name)
            if base is None:
                base = self._trend[name] = TrendBase()
        stamp = (self._meta(con, f"rev:{name}"), con.execute("SELECT MAX(open_ts) FROM candles WHERE instrument = ? AND interval = '1m'", (name,)).fetchone()[0])
        if base.stamp == stamp:                                # свечи не менялись с прошлого раза: 80 запросов и пересчёт EMA не нужны
            return base
        for frame in TREND_FRAMES:
            frame_s, bucket = FRAME_SECONDS[frame], _bucket_sql(frame)
            for rank, (interval, step) in enumerate(CANDLE_INTERVALS.items()):
                if step > frame_s:
                    continue
                seen = base.seen.get((frame, interval))
                since = 0 if seen is None else seen - 2 * frame_s     # хвост перечитывается с запасом: последняя свеча могла быть исправлена
                # ровно один MAX: тогда SQLite берёт close из той же строки, что и максимальное close_ts
                rows = con.execute(f"SELECT {bucket} AS bucket, MAX(close_ts), close FROM candles WHERE instrument = ? AND interval = ? AND open_ts >= ? GROUP BY bucket",
                                   (name, interval, since)).fetchall()
                last_open = con.execute("SELECT MAX(open_ts) FROM candles WHERE instrument = ? AND interval = ?", (name, interval)).fetchone()[0]
                for end, closed, close in rows:
                    order = (closed, rank)       # самая поздняя цена; при равенстве — из крупной свечи биржи
                    best = base.closes[frame].get(end)
                    if best is None or order >= best[0]:
                        base.closes[frame][end] = (order, close)
                    base.latest[frame] = max(base.latest[frame], closed)
                if last_open is not None:
                    base.seen[(frame, interval)] = last_open
            series = [(end, best[1]) for end, best in sorted(base.closes[frame].items()) if end <= base.latest[frame]]
            ends = [end for end, _ in series]
            closes = [close for _, close in series]
            base.frames[frame] = (ends, [ema(closes, period) for period in TREND_PERIODS])
        base.stamp = stamp
        return base

    def trend_for(self, name, moments):
        """Для каждого момента: по TREND_FRAMES × TREND_PERIODS знак «цена минус EMA» (0 — нет данных), кадры по порядку, внутри — периоды.
        EMA берётся по последней свече таймфрейма, закрытой к моменту; цена — закрытие минутной свечи входа. Возвращает (флаги, описание)."""
        m = self.minutes(name)
        with self._con() as con:
            base = self._trend_base(con, name)
        flags = [[] for _ in moments]
        available = {}
        for frame, (ends, lines) in base.frames.items():
            available[frame] = {"candles": len(ends), "from": [ends[p - 1] if len(ends) >= p else None for p in TREND_PERIODS]}
            for row, moment in zip(flags, moments):
                i = bisect_right(m.end, moment) - 1
                price = m.c[i] if i >= 0 and moment - m.end[i] <= MAX_ENTRY_LAG else None
                j = bisect_right(ends, moment) - 1
                for line in lines:
                    value = line[j] if j >= 0 else None
                    row.append(0 if price is None or value is None else (price > value) - (price < value))
        return flags, {"periods": TREND_PERIODS, "frames": TREND_FRAMES, "available": available}

    # ---------- стакан ----------
    def _load_book(self, con, name, kind, depths, since):
        """Снимки kind начиная с времени since (сек) по возрастанию."""
        rows = con.execute(
            "SELECT b.id, b.ts, b.gap_sec, b.complete, b.crossed, d.depth, d.bids_usd, d.asks_usd, d.ratio, d.covered "
            "FROM book b JOIN book_depth d ON d.book_id = b.id WHERE b.instrument = ? AND b.kind = ? AND b.ts >= ? ORDER BY b.ts, b.snapshot_ts, d.depth",
            (name, kind, since))
        out, current, group = [], None, {}

        def finish():
            if current is None:
                return
            _id, ts, gap, complete, crossed = current
            if crossed is None or (gap is not None and abs(gap) > MAX_GAP):     # строка-заготовка или снимок слишком далёк от своего момента
                return
            values = [group.get(d) for d in depths]
            ratios = [v[2] if v else None for v in values]
            ok = reliability(values, complete, crossed)
            out.append(Snapshot(ts, ratios, ok))

        for book_id, ts, gap, complete, crossed, depth, bids, asks, ratio, covered in rows:
            if current is None or current[0] != book_id:
                finish()
                current, group = (book_id, ts, gap, complete, crossed), {}
            group[depth] = (bids, asks, ratio, covered)
        finish()
        return out

    def book(self, name, source):
        """Снимки стакана источника (snapshot | average | l4) с отметками тренда: ([Snapshot], описание тренда). Дополняется с хвоста."""
        if source not in BOOK_KINDS:
            raise KeyError(f"Неизвестный источник стакана '{source}'. Доступны: {', '.join(BOOK_KINDS)}")
        kind = BOOK_KINDS[source]
        info = self.info(name)
        if source not in info["sources"]:
            raise FileNotFoundError(f"В базе нет стакана «{source}» для {name}")
        with self._con() as con:
            past = self._drop_if_past_changed(con, name)
            key = (name, source)
            with self._lock:
                cached = self._book.get(key)
            # ничего не менялось (отметка записи, последняя минутная свеча и последняя получасовка прежние) — тот же список, без запросов к стакану и пересчёта тренда
            stamp = (self._meta(con, f"rev:{name}"), con.execute("SELECT MAX(open_ts) FROM candles WHERE instrument = ? AND interval = '1m'", (name,)).fetchone()[0],
                     con.execute("SELECT ts FROM book WHERE instrument = ? AND kind = ? ORDER BY ts DESC LIMIT 1", (name, kind)).fetchone())
            if cached and cached[0] == past and cached[2] == stamp:
                return cached[1], cached[3]
            depths = [float(d) for d in json.loads(self._depths_json(name))]
            old = cached[1] if cached and cached[0] == past else None
            keep = max(0, len(old) - 3) if old else 0
            since = old[keep].time if old else 0
            fresh = self._load_book(con, name, kind, depths, since)
        merged = (old[:keep] if old else []) + fresh
        flags, meta = self.trend_for(name, [s.time for s in merged[keep:]])
        for snapshot, row in zip(merged[keep:], flags):
            snapshot.trend = row
        with self._lock:
            self._book[key] = (past, merged, stamp, meta)
        return merged, meta

    def _depths_json(self, name):
        with self._con() as con:
            row = con.execute("SELECT depths FROM instruments WHERE name = ?", (name,)).fetchone()
        if not row:
            raise KeyError(f"Неизвестный инструмент '{name}'")
        return row[0]

    # ---------- состояние ----------
    def status(self, name):
        """Когда закончились свечи и стакан инструмента (для строки состояния на странице)."""
        with self._con() as con:
            row = con.execute("SELECT close_ts FROM candles WHERE instrument = ? AND interval = '1m' ORDER BY open_ts DESC LIMIT 1", (name,)).fetchone()      # по индексу, а не перебором всех свечей
            last_candle = row[0] if row else None
            books = {}
            for source, kind in BOOK_KINDS.items():
                row = con.execute("SELECT ts FROM book WHERE instrument = ? AND kind = ? ORDER BY ts DESC LIMIT 1", (name, kind)).fetchone()
                if row:
                    books[source] = row[0]
            raw = con.execute("SELECT snapshot_ts FROM book WHERE instrument = ? AND kind = '1m' ORDER BY ts DESC, snapshot_ts DESC LIMIT 1", (name,)).fetchone()
        return {"candles_until": last_candle, "book_until": books, "minute_snapshot": raw[0] if raw else None, "version": self.version(name),
                "now": int(datetime.now(timezone.utc).timestamp())}
