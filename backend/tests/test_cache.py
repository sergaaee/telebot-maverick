import os, sys, time
import ccxt
from app.core import backtest

M = 60_000


class Fake:
    calls = []

    def __init__(self, *_):
        pass

    def parse_timeframe(self, tf):
        return 60

    def fetch_ohlcv(self, symbol, tf, since=None, limit=1000):
        Fake.calls.append(since)
        now = int(time.time() * 1000) // M * M
        out, t = [], -(-since // M) * M
        while t <= now and len(out) < limit:   # последняя свеча (t == now) ещё формируется
            out.append([t, 1, 2, 0.5, 1.5, 10])
            t += M
        return out


def test_second_run_downloads_only_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(ccxt, "binanceusdm", Fake, raising=False)
    monkeypatch.setattr(backtest.time, "sleep", lambda s: None)
    since = (int(time.time() * 1000) // M - 3000) * M
    c1 = backtest.fetch_candles("binanceusdm", "BTC/USDT:USDT", "1m", since, cache_dir=str(tmp_path))
    first_calls = len(Fake.calls)
    assert first_calls >= 3
    Fake.calls.clear()
    c2 = backtest.fetch_candles("binanceusdm", "BTC/USDT:USDT", "1m", since, cache_dir=str(tmp_path))
    assert len(Fake.calls) <= 2 and len(c2) >= len(c1) - 1       # докачан только хвост
    now = int(time.time() * 1000) // M * M
    assert all(c[0] < now for c in c2)                            # незавершённая свеча в кеш не попадает


def test_binance_alias_shares_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(ccxt, "binanceusdm", Fake, raising=False)
    monkeypatch.setattr(ccxt, "binance", Fake, raising=False)
    monkeypatch.setattr(backtest.time, "sleep", lambda s: None)
    since = (int(time.time() * 1000) // M - 2000) * M
    backtest.fetch_candles("binance", "BTC/USDT:USDT", "1m", since, cache_dir=str(tmp_path))
    Fake.calls.clear()
    backtest.fetch_candles("binanceusdm", "BTC/USDT:USDT", "1m", since, cache_dir=str(tmp_path))
    assert len(Fake.calls) <= 2


def test_asset_listed_after_signals_start_is_not_redownloaded_every_time(tmp_path, monkeypatch):
    """Актив появился на бирже позже первого отчёта: кеш начинается с даты листинга и это нормально — перекачивать всё не нужно."""
    now = int(time.time() * 1000) // M * M
    listing = now - 3000 * M

    class Late(Fake):
        def fetch_ohlcv(self, symbol, tf, since=None, limit=1000):
            return super().fetch_ohlcv(symbol, tf, since=max(since, listing), limit=limit)

    monkeypatch.setattr(ccxt, "binanceusdm", Late, raising=False)
    monkeypatch.setattr(backtest.time, "sleep", lambda s: None)
    since = now - 10_000 * M                                      # история сигналов начинается намного раньше листинга
    progress = []
    c1 = backtest.fetch_candles("binanceusdm", "NEW/USDT:USDT", "1m", since, cache_dir=str(tmp_path), progress=lambda n, ts: progress.append(n))
    assert c1[0][0] == listing and progress and progress[-1] == len(c1)
    Fake.calls.clear()
    c2 = backtest.fetch_candles("binanceusdm", "NEW/USDT:USDT", "1m", since, cache_dir=str(tmp_path))
    assert len(Fake.calls) <= 2 and c2[0][0] == listing and len(c2) >= len(c1) - 1       # докачан только хвост, а не вся история


def test_fetch_window_downloads_only_missing_parts(tmp_path, monkeypatch):
    monkeypatch.setattr(ccxt, "binanceusdm", Fake, raising=False)
    monkeypatch.setattr(backtest.time, "sleep", lambda s: None)
    base = (int(time.time() * 1000) // M - 20000) * M
    sym, path = "TIA/USDT:USDT", None
    n1 = backtest.fetch_window("binanceusdm", sym, "1m", base, base + 1999 * M, cache_dir=str(tmp_path))
    assert n1 == 2000 and len(Fake.calls) >= 2
    path = backtest.cache_path("binanceusdm", sym, "1m", str(tmp_path))
    assert backtest.covered_intervals(path, M) == [(base, base + 1999 * M)]
    Fake.calls.clear()
    assert backtest.fetch_window("binanceusdm", sym, "1m", base + 100 * M, base + 900 * M, cache_dir=str(tmp_path)) == 0     # уже есть
    assert Fake.calls == []
    # второе окно с разрывом: докачивается только оно, карта окон хранит два интервала, свечи между ними не выдумываются
    far = base + 10000 * M
    assert backtest.fetch_window("binanceusdm", sym, "1m", far, far + 499 * M, cache_dir=str(tmp_path)) == 500
    assert backtest.covered_intervals(path, M) == [(base, base + 1999 * M), (far, far + 499 * M)]
    assert backtest.missing_intervals(backtest.covered_intervals(path, M), base, far + 499 * M, M) == [(base + 2000 * M, far - M)]
    # пересекающееся окно: качается только недостающий хвост
    Fake.calls.clear()
    assert backtest.fetch_window("binanceusdm", sym, "1m", base + 1500 * M, base + 2499 * M, cache_dir=str(tmp_path)) == 500
    assert backtest.covered_intervals(path, M)[0] == (base, base + 2499 * M)
    # будущее окно обрезается по последней завершённой свече
    now = int(time.time() * 1000)
    got = backtest.fetch_window("binanceusdm", sym, "1m", now - 5 * M, now + 3 * 86_400_000, cache_dir=str(tmp_path))
    assert 3 <= got <= 6
    assert max(c[0] for c in backtest.read_cache(path)) <= backtest.last_closed_start(M)
    # склейка соседних интервалов
    assert backtest.merge_intervals([(0, 5 * M), (6 * M, 9 * M), (20 * M, 30 * M)], M) == [(0, 9 * M), (20 * M, 30 * M)]


# ---------- докачка хвоста дописыванием и инкрементальная загрузка (кеш на миллион свечей не читается и не пишется целиком) ----------
def _fill(path, n, t0):
    import csv
    with open(path, "w", newline="") as f:
        csv.writer(f).writerows((t0 + i * M, 1, 2, 0.5, 1.5) for i in range(n))


def test_read_cache_skips_a_torn_last_line_and_reports_where_it_stopped(tmp_path):
    p = str(tmp_path / "c.csv")
    open(p, "wb").write(b"60000,1,2,0.5,1.5\r\n120000,1,2,0.5,1.5\r\n180000,1,2,0.5,1")             # последняя строка оборвана посреди числа
    rows, end = backtest.read_cache_from(p)
    assert [r[0] for r in rows] == [60000, 120000] and end == len(b"60000,1,2,0.5,1.5\r\n120000,1,2,0.5,1.5\r\n")
    assert backtest.read_cache(p) == rows
    assert backtest.read_cache_from(p, end)[0] == []                                                  # хвост ещё не дописан — нового нет
    assert backtest.cache_tail(p)["last"] == 120000 and backtest.cache_tail(str(tmp_path / "nope.csv")) is None


def test_tail_update_appends_to_the_file_without_reading_or_rewriting_it(tmp_path, monkeypatch):
    monkeypatch.setattr(ccxt, "binanceusdm", Fake, raising=False)
    monkeypatch.setattr(backtest.time, "sleep", lambda s: None)
    now = int(time.time() * 1000) // M * M
    path = backtest.cache_path("binanceusdm", "BTC/USDT:USDT", "1m", str(tmp_path))
    _fill(path, 3000, now - 3010 * M)                                                                 # кеш кончается за 10 минут до «сейчас»
    before = open(path, "rb").read()
    inode = os.stat(path).st_ino
    reads = []
    real = backtest.read_cache
    monkeypatch.setattr(backtest, "read_cache", lambda p: reads.append(p) or real(p))
    Fake.calls.clear()
    assert backtest.fetch_candles("binanceusdm", "BTC/USDT:USDT", "1m", now - 3010 * M, cache_dir=str(tmp_path), result=False) is None
    assert reads == [] and os.stat(path).st_ino == inode and len(Fake.calls) <= 2                    # целиком файл не читали и не пересоздавали
    after = open(path, "rb").read()
    assert after.startswith(before[: before.rindex(b"\n", 0, len(before) - 1) + 1])                    # всё, кроме перекачанной последней строки, байт в байт то же
    rows = real(path)
    stamps = [r[0] for r in rows]
    assert stamps == sorted(set(stamps)) and stamps[-1] == now - M and stamps[0] == now - 3010 * M and len(stamps) == 3010   # без дублей и дыр, незавершённой свечи нет
    Fake.calls.clear()
    backtest.fetch_candles("binanceusdm", "BTC/USDT:USDT", "1m", now - 3010 * M, cache_dir=str(tmp_path), result=False)
    assert len(real(path)) == 3010 or real(path)[-1][0] <= now                                       # повторная докачка ничего не ломает


def test_tail_update_repairs_a_torn_last_line_and_redownloads_a_cache_that_starts_too_late(tmp_path, monkeypatch):
    monkeypatch.setattr(ccxt, "binanceusdm", Fake, raising=False)
    monkeypatch.setattr(backtest.time, "sleep", lambda s: None)
    now = int(time.time() * 1000) // M * M
    path = backtest.cache_path("binanceusdm", "ETH/USDT:USDT", "1m", str(tmp_path))
    _fill(path, 50, now - 60 * M)
    with open(path, "ab") as f:
        f.write(b"999999999999,1,2")                                                                  # оборванная запись: процесс упал посреди дозаписи
    backtest.fetch_candles("binanceusdm", "ETH/USDT:USDT", "1m", now - 60 * M, cache_dir=str(tmp_path), result=False)
    stamps = [r[0] for r in backtest.read_cache(path)]
    assert 999999999999 not in stamps and stamps == list(range(now - 60 * M, now, M))
    late = backtest.cache_path("binanceusdm", "SOL/USDT:USDT", "1m", str(tmp_path))
    _fill(late, 5, now - 20 * M)                                                                      # кеш начинается позже, чем нужно: качаем заново целиком
    backtest.fetch_candles("binanceusdm", "SOL/USDT:USDT", "1m", now - 3000 * M, cache_dir=str(tmp_path), result=False)
    assert backtest.read_cache(late)[0][0] <= now - 2990 * M


def test_store_loads_only_the_appended_rows_and_rereads_everything_when_the_file_was_changed_otherwise(tmp_path, monkeypatch):
    from app.config import load_settings
    from app.data import DataStore
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("EXCHANGE", "binanceusdm")
    st = DataStore(load_settings())
    sym = "BTC/USDT:USDT"
    path = st.candle_path(sym)
    t0 = 1_700_000_000_000
    _fill(path, 2000, t0)
    first = st.candles(sym)
    assert len(first) == 2000 and st.candle_ts(sym)[-1] == t0 + 1999 * M
    parsed = []
    real = backtest.read_cache_from
    monkeypatch.setattr(backtest, "read_cache_from", lambda p, off=0: parsed.append(off) or real(p, off))
    assert st.candles(sym) is first and parsed == []                                                  # файл не менялся — ничего не читаем
    backtest._append_rows(path, [(t0 + (2000 + i) * M, 1, 2, 0.5, 1.5) for i in range(5)])           # дописан хвост
    grown = st.candles(sym)
    assert len(grown) == 2005 and len(st.candle_ts(sym)) == 2005 and parsed and parsed[-1] > 0         # прочитаны только новые строки: чтение начато не с нуля
    assert grown[:2000] == first and grown[-1][0] == t0 + 2004 * M and len(first) == 2000             # прежний список не изменён (по нему могут считать другие потоки)
    backtest._append_rows(path, [(t0 + 2005 * M, 7, 8, 6, 7)], cut=os.path.getsize(path))              # дописан хвост ещё раз
    assert st.candles(sym)[-1] == (t0 + 2005 * M, 7.0, 8.0, 6.0, 7.0)
    parsed.clear()
    _fill(path, 2010, t0 - 10 * M)                                                                    # файл пересобран с другого начала: целиком, а не «дописанный»
    again = st.candles(sym)
    assert len(again) == 2010 and again[0][0] == t0 - 10 * M and parsed == [0]
    with open(path, "r+b") as f:
        f.seek(0)
        f.write(b"X")                                                                                 # изменено начало — тоже полное чтение
    parsed.clear()
    try:
        st.candles(sym)
    except ValueError:
        pass
    assert parsed == [0]
