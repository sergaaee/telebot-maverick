"""Загрузка и кеширование данных в памяти: отчёты (сигналы) и свечи."""
import json
import os
import threading
import time
from bisect import bisect_left, bisect_right

from .core import backtest
from .core.entries import attach_liq, load_signals

from .config import Settings
from .tradfi.schema import instrument_of

# интервалы для автоматического выбора таймфрейма графика, секунды
UI_TIMEFRAMES = [60, 300, 900, 1800, 3600, 14400, 86400]   # что предлагает переключатель в интерфейсе
TIMEFRAMES = [60, 300, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400, 259200, 604800]


def _mtime(p):
    try:
        return os.path.getmtime(p)
    except OSError:
        return None


SIG = 64                        # сколько байт перед концом разобранной части кеша свечей запоминается, чтобы убедиться, что файл только дописан


def _stat_key(p):
    """Отметка файла кеша: время изменения (нс) и размер — дописанный файл меняет её даже в ту же секунду."""
    try:
        st = os.stat(p)
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def _edges(p, end):
    """(первые SIG байт файла, SIG байт перед позицией end): по ним видно, что разобранная часть кеша с тех пор не менялась."""
    with open(p, "rb") as f:
        head = f.read(SIG)
        f.seek(max(0, end - SIG))
        return head, f.read(min(SIG, end))


class DataStore:
    def __init__(self, s: Settings):
        self.s = s
        self._lock = threading.Lock()
        self._raw = {}                  # id источника -> (mtime, [отчёты])
        self._sig = {}                  # (источник, источник ликвидаций) -> (ключ, данные)
        self._latest = {}               # id источника -> (mtime, последний отчёт)
        self._coins = {}                # id источника -> (mtime, {время отчёта: [(монета, Coin Index)]})
        self._candles = {}              # символ -> (mtime, свечи, времена)
        self._stamp = None              # (когда, отметка данных) — см. stamp()
        self._extra = self._load_extra()  # активы, добавленные из интерфейса
        self._tradfi = None             # база режима TradFi (marketdata.db), создаётся при первом обращении
        self._platform = None           # индикаторы режима PLATFORM (platform.db), так же

    @property
    def tradfi(self):
        """Хранилище режима TradFi: свечи и стакан из TRADFI_DB. Файла нет — режим выключен (tradfi.available() == False)."""
        from .tradfi.store import TradfiStore          # здесь, а не наверху: store.py сам берёт таймфреймы отсюда
        with self._lock:
            if self._tradfi is None:
                self._tradfi = TradfiStore(self.s.tradfi_db)
            return self._tradfi

    @property
    def platform(self):
        """Загруженные индикаторы режима PLATFORM (platform_store.py). Ничего не загружали — datasets() пуст."""
        from .platform_store import PlatformStore
        with self._lock:
            if self._platform is None:
                self._platform = PlatformStore(self.s.platform_db, self.s.platform_csv)
            return self._platform

    # ---------- отчёты ----------
    def source(self, source_id):
        src = self.s.sources.get(source_id)
        if src is None:
            raise KeyError(f"Неизвестный источник '{source_id}'. Доступны: {', '.join(self.s.sources)}")
        return src

    def _raw_signals(self, source_id):
        src = self.source(source_id)
        m = _mtime(src.file)
        if m is None:
            raise FileNotFoundError(f"Нет файла с историей источника «{src.label}»: {src.file}")
        with self._lock:
            cached = self._raw.get(source_id)
            if cached and cached[0] == m:
                return cached[1]
        data = load_signals(str(src.file))
        with self._lock:
            self._raw[source_id] = (m, data)
        return data

    def signals(self, source_id=None, liq_source_id=None):
        """Отчёты источника; ликвидации берутся из него самого или (liq_source_id) из другого источника.
        Возвращает (отчёты, сколько отчётов получили ликвидации из другого источника | None)."""
        source_id = source_id or self.s.default_source
        liq_id = liq_source_id if liq_source_id and liq_source_id != source_id else None
        sigs = self._raw_signals(source_id)
        if liq_id is None:
            return sigs, None
        key = (id(sigs), id(self._raw_signals(liq_id)))
        with self._lock:
            cached = self._sig.get((source_id, liq_id))
            if cached and cached[0] == key:
                return cached[1]
        merged = attach_liq(sigs, self._raw_signals(liq_id), self.s.liq_max_age_h)
        with self._lock:
            self._sig[(source_id, liq_id)] = (key, merged)
        return merged

    def coin_rows(self, source_id=None):
        """Режим Coin Index: {время отчёта (мс): [(монета, значение)]} — ВСЕ строки блока Top Coin каждого отчёта источника (монета в нормальном виде: 'TIA-USD' -> 'TIA', '1000PEPE' -> 'PEPE').
        Берётся из текста отчётов; отчёты без Deep Local / Scalp пропускаются так же, как при загрузке сигналов, поэтому времена совпадают. Кеш — по времени изменения файла."""
        import csv

        from .core.entries import _ts
        from .core.signal_parser import parse_top_coins
        from .core.topcoins import coin_key

        source_id = source_id or self.s.default_source
        src = self.source(source_id)
        m = _mtime(src.file)
        if m is None:
            raise FileNotFoundError(f"Нет файла с историей источника «{src.label}»: {src.file}")
        with self._lock:
            c = self._coins.get(source_id)
            if c and c[0] == m:
                return c[1]
        out = {}
        with open(src.file, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if not r["deep_local"] or not r["deep_scalp"]:
                    continue
                rows = parse_top_coins(r.get("text") or "")
                if rows:
                    out[_ts(r["date_utc"])] = [(coin_key(x["coin"]), x["value"]) for x in rows]
        with self._lock:
            self._coins[source_id] = (m, out)
        return out

    def latest(self, source_id):
        """Последний отчёт источника с метриками: время, DG/DL/DS, топ-коин и ликвидации (None, если отчётов нет)."""
        import csv

        from .core.signal_parser import parse_liquidation, parse_top_coin

        src = self.source(source_id)
        m = _mtime(src.file)
        if m is None:
            raise FileNotFoundError(f"Нет файла с историей источника «{src.label}»: {src.file}")
        with self._lock:
            c = self._latest.get(source_id)
            if c and c[0] == m:
                return c[1]
        last = None
        with open(src.file, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if r.get("deep_local") and r.get("deep_scalp"):
                    last = r
        out = None
        if last:
            text = last.get("text") or ""
            top = parse_top_coin(text)
            liq = parse_liquidation(text)

            def num(v):
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None

            from datetime import datetime
            out = {"ts": int(datetime.fromisoformat(last["date_utc"]).timestamp() * 1000), "dg": num(last.get("deep_global")),
                   "dl": num(last["deep_local"]), "ds": num(last["deep_scalp"]),
                   "top_coin": top["coin"] if top else None, "top_value": top["value"] if top else None,
                   "liq_long_k": num(last.get("liq_long_k")) if last.get("liq_long_k") not in (None, "") else (liq["long"] if liq else None),
                   "liq_short_k": num(last.get("liq_short_k")) if last.get("liq_short_k") not in (None, "") else (liq["short"] if liq else None)}
        with self._lock:
            self._latest[source_id] = (m, out)
        return out

    def first_signal_ts(self):
        """Самый ранний отчёт среди всех доступных источников и загруженных индикаторов PLATFORM — с него качаем свечи."""
        firsts = []
        first = self.platform.first_ts()
        if first is not None:
            firsts.append(first)
        for sid in self.s.sources:
            try:
                firsts.append(self._raw_signals(sid)[0][0])
            except FileNotFoundError:
                pass
        if not firsts:
            raise FileNotFoundError("Нет ни одного файла истории")
        return min(firsts)

    # ---------- свечи ----------
    # ---------- список активов: SYMBOLS из .env + добавленные из интерфейса ----------
    def _load_extra(self):
        try:
            with open(self.s.assets_file, encoding="utf-8") as f:
                data = json.load(f).get("symbols", [])
            return [x for x in data if isinstance(x, str) and x and x not in self.s.symbols]
        except (OSError, ValueError, AttributeError):
            return []

    def _save_extra(self):
        path = self.s.assets_file
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"symbols": self._extra}, f, ensure_ascii=False)
        os.replace(tmp, path)

    def symbols(self):
        return list(self.s.symbols) + [x for x in self._extra if x not in self.s.symbols]

    def user_symbols(self):
        return list(self._extra)

    def add_symbol(self, symbol):
        """True, если актив новый и добавлен."""
        with self._lock:
            if symbol in self.s.symbols or symbol in self._extra:
                return False
            self._extra.append(symbol)
            self._save_extra()
            return True

    def remove_symbol(self, symbol):
        """Убирает добавленный из интерфейса актив из списка (файл со свечами остаётся). True, если был."""
        with self._lock:
            if symbol not in self._extra:
                return False
            self._extra.remove(symbol)
            self._candles.pop(symbol, None)
            self._save_extra()
            return True

    def has_candles(self, symbol):
        return os.path.exists(backtest.cache_path(self.s.exchange, symbol, self.s.candle_tf, str(self.s.cache_dir)))

    def _symbol(self, symbol):
        """Актив из списка или любая монета, свечи которой уже скачаны (топ-коины не добавляются в список активов)."""
        symbol = symbol or self.s.symbol
        if symbol not in self.symbols() and not self.has_candles(symbol):
            raise KeyError(f"Неизвестный актив '{symbol}'. Доступны: {', '.join(self.symbols())}")
        return symbol

    def cached_symbols(self):
        """Символы, для которых в кеше есть файл свечей (на случай, когда список рынков биржи недоступен)."""
        prefix, suffix = f"{self.s.exchange}_", f"_{self.s.candle_tf}.csv"
        out = set()
        try:
            names = os.listdir(self.s.cache_dir)
        except OSError:
            return out
        for n in names:
            if n.startswith(prefix) and n.endswith(suffix):
                core = n[len(prefix):-len(suffix)]            # BTCUSDT_USDT
                base, _, settle = core.rpartition("_")
                for q in ("USDT", "USDC"):
                    if base.endswith(q) and settle == q:
                        out.add(f"{base[:-len(q)]}/{q}:{q}")
        return out

    def coin_covered(self, symbol):
        """Скачанные интервалы свечей монеты [(начало, конец)], мс."""
        path = backtest.cache_path(self.s.exchange, symbol, self.s.candle_tf, str(self.s.cache_dir))
        tf_ms = backtest.tf_to_ms(self.s.candle_tf)
        return backtest.covered_intervals(path, tf_ms)

    def coin_candles(self, symbol):
        return self.candles(symbol)

    def candle_path(self, symbol=None):
        return backtest.cache_path(self.s.exchange, self._symbol(symbol), self.s.candle_tf, str(self.s.cache_dir))

    def _load(self, symbol):
        """(отметка файла, свечи, времена, состояние разбора). Кеш свечей на миллион строк разбирается секунды и занимает сотни МБ, а дописывается он раз в несколько минут:
        если файл только вырос (начало и конец разобранной части те же), читаются лишь новые строки, а не весь файл заново."""
        symbol = self._symbol(symbol)
        path = self.candle_path(symbol)
        key = _stat_key(path)
        with self._lock:
            c = self._candles.get(symbol)
            if c and c[0] == key and key is not None:
                return c
        if key is None:
            raise FileNotFoundError(f"Нет кеша свечей для {symbol}: {path}")
        entry = self._extend(c, path, key) if c else None
        if entry is None:
            data, end = backtest.read_cache_from(path)
            entry = (key, data, [x[0] for x in data], {"end": end, "edges": _edges(path, end)})
        with self._lock:
            self._candles[symbol] = entry
        return entry

    @staticmethod
    def _extend(prev, path, key):
        """Прежние свечи + только дописанные строки; None — файл изменился не только в конце (тогда он читается заново целиком)."""
        st = prev[3] if len(prev) > 3 else None
        if not st:
            return None
        try:
            if os.path.getsize(path) < st["end"] or _edges(path, st["end"]) != st["edges"]:
                return None
            rows, end = backtest.read_cache_from(path, st["end"])
            if not rows:
                return (key, prev[1], prev[2], {**st, "end": end})
            return (key, [*prev[1], *rows], [*prev[2], *[r[0] for r in rows]], {"end": end, "edges": _edges(path, end)})
        except (OSError, ValueError):
            return None

    def stamp(self):
        """Отметка данных, от которых зависит расчёт стратегии: файлы отчётов всех источников и файлы свечей в кеше (актив и топ-коины). Пока она не изменилась,
        готовый расчёт можно не повторять (monitor.cached_result). Читается из каталога без разбора файлов; результат помнится на секунду-другую."""
        now = time.monotonic()
        with self._lock:
            hit = self._stamp
            if hit and now - hit[0] < 2.0:
                return hit[1]
        files = []
        try:
            with os.scandir(self.s.cache_dir) as it:
                for e in it:
                    if e.name.endswith((".csv", ".windows", ".meta.json")):
                        st = e.stat()
                        files.append((e.name, st.st_mtime_ns, st.st_size))
        except OSError:
            pass
        value = (tuple((k, _mtime(v.file)) for k, v in self.s.sources.items()), tuple(sorted(files)))
        with self._lock:
            self._stamp = (now, value)
        return value

    def candles(self, symbol=None):
        return self._load(symbol)[1]

    def candle_ts(self, symbol=None):
        return self._load(symbol)[2]

    def reload_candles(self, symbol=None):
        """Кеш свечи заменён целиком (загрузка с нуля, окна топ-коинов): прочитать заново."""
        with self._lock:
            self._candles.pop(self._symbol(symbol), None)

    def refresh_candles(self, symbol=None):
        """Хвост кеша докачан: ничего не сбрасываем — при следующем обращении _load сам подтянет только новые строки (или перечитает файл, если он изменился не только в конце)."""

    # ---------- окно для графика ----------
    def native_tf(self, symbol=None):
        ts = self.candle_ts(symbol)
        return (ts[1] - ts[0]) // 1000 if len(ts) > 1 else 60

    def timeframes(self, symbol=None):
        """Таймфреймы (сек), которые можно выбрать в интерфейсе: не меньше родного."""
        native = self.native_tf(symbol)
        return [t for t in UI_TIMEFRAMES if t >= native]

    def window(self, start_ms, end_ms, max_bars, tf=None, symbol=None):
        """Свечи в [start_ms, end_ms]. Без tf таймфрейм подбирается автоматически (баров не больше max_bars);
        с tf (сек) свечи агрегируются до него, а при превышении max_bars остаётся последняя часть окна.
        Возвращает (tf, bars, truncated). Символ вида «tradfi:gold» берётся из базы режима TradFi."""
        instrument = instrument_of(symbol)
        if instrument:
            return self.tradfi.window(instrument, start_ms, end_ms, max_bars, tf)
        candles = self.candles(symbol)
        ts = self.candle_ts(symbol)
        native = self.native_tf(symbol)
        lo = bisect_left(ts, start_ms) if start_ms is not None else 0
        hi = bisect_right(ts, end_ms) if end_ms is not None else len(ts)
        span_s = max(((ts[hi - 1] - ts[lo]) / 1000) if hi > lo else 0, 1)
        truncated = False
        if tf is None:
            tf = next((t for t in TIMEFRAMES if t >= native and span_s / t <= max_bars), TIMEFRAMES[-1])
        else:
            tf = max(int(tf), native)
            if span_s / tf > max_bars:          # окно слишком широкое для этого ТФ — оставляем последние max_bars баров
                truncated = True
                lo = max(lo, bisect_left(ts, ts[hi - 1] - max_bars * tf * 1000)) if hi > lo else lo
        if tf == native:
            bars = [[c[0] // 1000, c[1], c[2], c[3], c[4]] for c in candles[lo:hi]]
            return tf, bars, truncated
        step = tf * 1000
        bars, cur = [], None
        for i in range(lo, hi):
            t, o, h, l, c = candles[i]
            b = t // step * step
            if cur is None or cur[0] != b:
                if cur:
                    bars.append(cur)
                cur = [b, o, h, l, c]
            else:
                if h > cur[2]:
                    cur[2] = h
                if l < cur[3]:
                    cur[3] = l
                cur[4] = c
        if cur:
            bars.append(cur)
        for b in bars:
            b[0] //= 1000
        return tf, bars, truncated

    def info(self):
        out = {"sources": []}
        for src in self.s.sources.values():
            row = {"id": src.id, "label": src.label, "file": str(src.file), "exists": src.file.exists(), "count": 0,
                   "first_ts": None, "last_ts": None, "has_liq": False}
            try:
                sigs = self._raw_signals(src.id)
                row.update(count=len(sigs), first_ts=sigs[0][0] if sigs else None, last_ts=sigs[-1][0] if sigs else None,
                           has_liq=any(x[3] is not None for x in sigs))
            except FileNotFoundError:
                pass
            out["sources"].append(row)
        out["assets"] = []
        for sym in self.symbols():
            row = {"symbol": sym, "user": sym in self._extra, "count": 0, "first_ts": None, "last_ts": None, "tf": self.s.candle_tf,
                   "file": self.candle_path(sym), "error": None}
            try:
                c = self.candles(sym)
                row.update(count=len(c), first_ts=c[0][0], last_ts=c[-1][0])
            except FileNotFoundError as e:
                row["error"] = str(e)
            out["assets"].append(row)
        return out
