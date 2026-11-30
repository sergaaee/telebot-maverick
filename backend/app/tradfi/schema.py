"""Таблицы базы marketdata.db. Те же, что создаёт download/to_sqlite.py в проекте tradfi_smart (SCHEMA_VERSION = 1);
здесь они нужны тестам и записи (sync.py) и не должны расходиться с тем скриптом.

Время — секунды Unix UTC, значения — как в CSV tradfi_smart (отношения и суммы с двумя знаками, ничего не пересчитывается).
    candles      свечи по интервалам (1m, 5m, 15m, 30m, 1h, 4h, 1d)
    book         снимок стакана: kind = 1m | 30m | 30m_avg | l4_1m | l4_30m_avg
    book_depth   значения снимка по глубинам (% от цены)
    instruments  справочник инструментов (монета, плечо, комиссия, глубины)
    gaps         пропуски, по которым у сервиса данных нет
    meta         версия схемы и служебные отметки (изменения данных — rev:<инструмент>, rev_past:<инструмент>)
"""
SCHEMA_VERSION = "1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS instruments (
    name TEXT PRIMARY KEY, coin TEXT NOT NULL, max_leverage REAL, fee REAL,
    launch TEXT, candles_since TEXT, book_since TEXT, depths TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sources (
    instrument TEXT NOT NULL, kind TEXT NOT NULL, file TEXT NOT NULL, n_rows INTEGER NOT NULL,
    skipped INTEGER NOT NULL, duplicates INTEGER NOT NULL, first_ts INTEGER, last_ts INTEGER,
    size INTEGER, mtime INTEGER, imported INTEGER NOT NULL, PRIMARY KEY (instrument, kind)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS candles (
    instrument TEXT NOT NULL, interval TEXT NOT NULL, open_ts INTEGER NOT NULL, close_ts INTEGER NOT NULL,
    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume REAL, trades INTEGER,
    PRIMARY KEY (instrument, interval, open_ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS book (
    id INTEGER PRIMARY KEY, instrument TEXT NOT NULL, kind TEXT NOT NULL, ts INTEGER NOT NULL,
    snapshot_ts REAL NOT NULL, gap_sec REAL, mid REAL, complete REAL, crossed REAL, orders REAL,
    reach_bid_pct REAL, reach_ask_pct REAL, UNIQUE (instrument, kind, ts, snapshot_ts));
CREATE TABLE IF NOT EXISTS book_depth (
    book_id INTEGER NOT NULL, depth REAL NOT NULL, bids_usd REAL, asks_usd REAL, ratio REAL, covered REAL,
    PRIMARY KEY (book_id, depth)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS gaps (
    instrument TEXT NOT NULL, from_ts REAL NOT NULL, to_ts REAL NOT NULL,
    PRIMARY KEY (instrument, from_ts, to_ts)) WITHOUT ROWID;
"""

# источник стакана в интерфейсе и в наборах tradfi_smart -> kind в таблице book
BOOK_KINDS = {"snapshot": "30m", "average": "30m_avg", "l4": "l4_30m_avg"}
# минутные таблицы, из которых собираются получасовые
MINUTE_KINDS = {"30m": "1m", "30m_avg": "1m", "l4_30m_avg": "l4_1m"}
CANDLE_INTERVALS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}


SYMBOL_PREFIX = "tradfi:"   # символ режима в интерфейсе и в /api/candles: «tradfi:gold»


def symbol_of(name):
    return SYMBOL_PREFIX + name


def instrument_of(symbol):
    """«tradfi:gold» -> «gold»; None, если это не символ режима TradFi."""
    return symbol[len(SYMBOL_PREFIX):] if isinstance(symbol, str) and symbol.startswith(SYMBOL_PREFIX) else None
