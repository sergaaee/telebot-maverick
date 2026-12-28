"""Режим входа PLATFORM: индикаторы Deep Scalp и Delta Index из загруженного файла (только бэктест)."""
import csv
import io
import itertools
import os
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.botconfigs import ConfigError, validate
from app.config import load_settings
from app.core import backtest
from app.data import DataStore
from app.main import create_app
from app.monitor import cached_result
from app.platform_store import PlatformDataError, PlatformStore, parse_csv
from app.runcache import make_key
from app.schemas import BacktestParams
from app.service import ParamError, run_backtest
from test_api import H, M, T0

SYM = "BTC/USDT:USDT"
HALF = H // 2
_clock = itertools.count(1)
HEAD = ["exchange", "symbol", "open_price", "low_price", "high_price", "close_price", "timeframe", "indicator", "datetime", "value"]

# по получасовкам: (Delta Index, Deep Scalp). 3–5 — обе метрики лонга; 10 — только DI; 12 — только DS; 20–21 — обе метрики шорта; 30 — только DI шорта
BASE = (10.0, 1.0)
VALUES = {i: BASE for i in range(40)} | {3: (150.0, 1.8), 4: (160.0, 1.9), 5: (90.0, 1.7), 10: (200.0, 1.0), 12: (10.0, 2.0), 20: (-80.0, 0.6), 21: (-90.0, 0.5), 30: (-120.0, 1.0)}
RULE = dict(entry_mode="platform", platform_exchange="binance", platform_tf="30m", di_min=70, short_di_max=-30, scalp_min=1.5, short_scalp_max=0.7, confirm=1)


def _stamp(ts):
    return datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _csv(values=VALUES, exchange="binance", tf="30m", symbol="btc", extra=()):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(HEAD)
    for i, (di, ds) in sorted(values.items()):
        for name, v in (("deep scalp", ds), ("delta index", di)):
            w.writerow([exchange, symbol, 1, 1, 1, 1, tf, name, _stamp(T0 + i * HALF), v])
    w.writerows(extra)
    return out.getvalue()


def _history(path, values):
    """Отчёты Maverick с теми же числами: Delta Index — в Deep Local, Deep Scalp — в Deep Scalp."""
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["id", "date_utc", "deep_global", "deep_local", "deep_scalp", "liq_long_k", "liq_short_k", "text"])
        for n, (i, (di, ds)) in enumerate(sorted(values.items()), 1):
            w.writerow([n, datetime.fromtimestamp((T0 + i * HALF) / 1000, timezone.utc).isoformat(), 1.0, di, ds, 10.0, 20.0, ""])


def make_app(tmp_path, monkeypatch, hist_from=0, **env):
    _history(tmp_path / "bn.csv", {i: v for i, v in VALUES.items() if i >= hist_from})
    cache = tmp_path / "cache"
    cache.mkdir(exist_ok=True)
    price, rows = 100.0, []
    for i in range(3000):
        price *= 1.0004 if (i // 400) % 2 == 0 else 0.9996
        rows.append((T0 + i * M, price, price * 1.0002, price * 0.9998, price))
    with open(backtest.cache_path("binanceusdm", SYM, "1m", str(cache)), "w", newline="") as f:
        csv.writer(f).writerows(rows)
    for k, v in (dict(SOURCES="binance", SOURCE_DEFAULT="binance", SOURCE_BINANCE_LABEL="Binance Maverick", SOURCE_BINANCE_FILE=str(tmp_path / "bn.csv"), HISTORY_FILE="", LIQ_FILE="", LIQ_SOURCE="",
                      CACHE_DIR=str(cache), SYMBOLS=SYM, SYMBOL_DEFAULT=SYM, SYMBOL="", SIDE="both", ONLY="", CONFIRM="1", TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="",
                      STATE_FILE=str(tmp_path / "s.json"), ASSETS_FILE=str(tmp_path / "a.json"), COOL_DROP="", COOL_DECLINES="", LIQ_HOURS="", COOLDOWN_H="0", ORDER_SIZE="0.1", FEE="0", SLIPPAGE="0",
                      TOP_ENABLED="true", GLOBAL_MIN="", SHORT_GLOBAL_MAX="", ENTRY_MODE="", COIN_INDEX_MIN="", SOURCE2="", CANDLES_SYNC="false", PLATFORM_DB="", PLATFORM_CSV="", DI_MIN="", SHORT_DI_MAX="",
                      PLATFORM_EXCHANGE="", PLATFORM_TF="", TRADFI_DB=str(tmp_path / "no.db")) | env).items():
        monkeypatch.setenv(k, v)
    return create_app(load_settings())


@pytest.fixture()
def client(tmp_path, monkeypatch):
    c = TestClient(make_app(tmp_path, monkeypatch))
    c.dir = tmp_path
    return c


def put(folder, text=None):
    """Кладём файл «на сервер»: рядом с базой пользователей. Время изменения каждый раз своё, как у настоящих копирований."""
    path = folder / "btc_indicators.csv"
    path.write_text(_csv() if text is None else text, encoding="utf-8")
    os.utime(path, ns=(next(_clock) * 10 ** 9,) * 2)
    return path


def post(c, **kw):
    r = c.post("/api/backtest", json=kw)
    return r.status_code, r.json()


def idx(r):
    return [(round((x["ts"] - T0) / HALF), x["side"]) for x in r["signals"]]


def trades(r):
    return [(t["side"], t["signal_ts"], t["entry_ts"], t["exit_ts"], round(t["entry"], 9), round(t["pnl_usd"], 9), t["reason"]) for t in r["trades"]]


# ---------------- разбор файла и хранение ----------------
def test_parse_keeps_only_btc_indicators_and_reports_the_rest():
    ts = _stamp(T0)
    row = lambda sym, ind, when, value, tf="30m": ["binance", sym, 1, 1, 1, 1, tf, ind, when, value]
    text = _csv({0: (5.0, 1.0)}, extra=[row("eth", "deep scalp", ts, 9), row("btc", "deep local", ts, 9), row("btc", "deep scalp", "вчера", 9), row("btc", "deep scalp", ts, "nan"),
                                        row("btc", "deep scalp", ts, 9, tf="7w"), ["binance", "btc"]])
    points, skipped = parse_csv(io.StringIO(text))
    assert points == {("binance", "30m", T0): [1.0, 5.0]}
    assert skipped == {"не BTC": 1, "другой индикатор": 1, "не разобраны дата или значение": 2, "неизвестные биржа или таймфрейм": 1, "неполная строка": 1}


def test_parse_accepts_iso_dates_and_any_column_order():
    local = datetime.fromtimestamp(T0 / 1000 + 3 * 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+03:00")
    text = f"value,datetime,indicator,timeframe,symbol,exchange\n1.5,{local},Deep_Scalp,30M,BTC-USD,Coinbase\n-4,{_stamp(T0)},delta  index,30m,btc,coinbase\n"
    assert parse_csv(io.StringIO("\ufeff" + text))[0] == {("coinbase", "30m", T0): [1.5, -4.0]}


@pytest.mark.parametrize("text,why", [("", "пуст"), ("a,b\n1,2\n", "нет колонок"), (",".join(HEAD) + "\n", "только заголовок"), (_csv(symbol="eth"), "не BTC")])
def test_bad_file_is_refused_with_a_reason(text, why):
    with pytest.raises(PlatformDataError, match=why):
        parse_csv(io.StringIO(text))


def test_second_upload_adds_new_points_and_replaces_the_same_ones(tmp_path):
    store = PlatformStore(tmp_path / "x" / "platform.db")
    assert store.datasets() == [] and store.first_ts() is None and store.rows("binance", "30m") == []
    first = store.import_csv(io.StringIO(_csv({0: (5.0, 1.0), 1: (6.0, 1.1)})), "a.csv")
    v1 = store.version()
    assert first["added"] == 2 and store.info()["filename"] == "a.csv" and store.datasets() == [{"exchange": "binance", "tf": "30m", "count": 2, "first_ts": T0, "last_ts": T0 + HALF}]
    second = store.import_csv(io.StringIO(_csv({1: (60.0, 2.0), 2: (7.0, 1.2)})), "b.csv")
    assert second["points"] == 2 and second["added"] == 1 and store.version() != v1
    assert [(r[0], r[1], r[2]) for r in store.rows("binance", "30m")] == [(T0, 5.0, 1.0), (T0 + HALF, 60.0, 2.0), (T0 + 2 * HALF, 7.0, 1.2)]
    assert PlatformStore(tmp_path / "x" / "platform.db").datasets()[0]["count"] == 3                             # переживает перезапуск


def test_a_point_without_one_indicator_waits_for_it(tmp_path):
    store = PlatformStore(tmp_path / "platform.db")
    only_ds = ",".join(HEAD) + f"\nbinance,btc,1,1,1,1,30m,deep scalp,{_stamp(T0)},1.5\n"
    assert store.import_csv(io.StringIO(only_ds))["incomplete"] == 1 and store.datasets() == []
    res = store.import_csv(io.StringIO(only_ds.replace("deep scalp", "delta index").replace(",1.5\n", ",33\n")))
    assert res["incomplete"] == 0 and store.rows("binance", "30m") == [(T0, 33.0, 1.5, None, None, None, None, None)]


def test_a_broken_file_changes_nothing(tmp_path):
    store = PlatformStore(tmp_path / "platform.db")
    store.import_csv(io.StringIO(_csv({0: (5.0, 1.0)})))
    with pytest.raises(PlatformDataError):
        store.import_csv(io.StringIO("something,else\n1,2\n"))
    assert store.datasets()[0]["count"] == 1


# ---------------- файл, положенный на сервер ----------------
def _sets(c):
    return [(d["exchange"], d["tf"], d["count"]) for d in c.get("/api/config").json()["platform"]["datasets"]]


def test_a_file_put_on_the_server_is_read_by_itself_and_kept(client, tmp_path):
    info = client.get("/api/config").json()["platform"]
    assert info == {"datasets": [], "loaded_at": None, "filename": None, "skipped": 0, "path": str(tmp_path / "btc_indicators.csv"), "error": None}
    path = put(tmp_path)                                                              # сервер уже работает — перезапуск не нужен
    info = client.get("/api/config").json()["platform"]
    assert _sets(client) == [("binance", "30m", 40)] and info["filename"] == "btc_indicators.csv" and info["loaded_at"] and info["skipped"] == 0 and info["error"] is None
    assert (tmp_path / "platform.db").exists()
    path.unlink()                                                                     # «система его сохраняет»: файл можно убрать
    assert _sets(client) == [("binance", "30m", 40)] and idx(post(client, **RULE)[1])


def test_the_same_file_is_read_only_once(client, tmp_path, monkeypatch):
    put(tmp_path)
    assert _sets(client)
    monkeypatch.setattr(PlatformStore, "import_csv", lambda *a, **k: pytest.fail("тот же файл читать повторно не нужно"))
    assert _sets(client) and post(client, **RULE)[0] == 200
    assert DataStore(load_settings()).platform.datasets()                              # и после перезапуска (или другим процессом) — тоже


def test_a_new_file_adds_to_the_stored_data(client, tmp_path):
    put(tmp_path, _csv({0: (5.0, 1.0), 1: (6.0, 1.1)}))
    assert _sets(client) == [("binance", "30m", 2)]
    put(tmp_path, _csv({1: (60.0, 2.0), 2: (7.0, 1.2)}))
    assert _sets(client) == [("binance", "30m", 3)]


def test_a_bad_file_is_reported_and_not_reread_until_it_changes(client, tmp_path, monkeypatch):
    put(tmp_path, "a,b\n1,2\n")
    info = client.get("/api/config").json()["platform"]
    assert info["datasets"] == [] and "нет колонок" in info["error"] and "btc_indicators.csv" in info["error"]
    s, r = post(client, **RULE)
    assert s == 422 and "не прочитан" in r["detail"] and "нет колонок" in r["detail"]
    with monkeypatch.context() as m:
        m.setattr(PlatformStore, "import_csv", lambda *a, **k: pytest.fail("тот же плохой файл читать повторно не нужно"))
        assert client.get("/api/config").json()["platform"]["error"]
    put(tmp_path)
    assert _sets(client) == [("binance", "30m", 40)] and client.get("/api/config").json()["platform"]["error"] is None


def test_deleting_the_database_reads_the_file_again(client, tmp_path):
    put(tmp_path, _csv({0: (5.0, 1.0)}))
    assert _sets(client) == [("binance", "30m", 1)]
    put(tmp_path, _csv({1: (6.0, 1.1)}))
    assert _sets(client) == [("binance", "30m", 2)]
    (tmp_path / "platform.db").unlink()                                                # «начать заново» на работающем сервере
    assert _sets(client) == [("binance", "30m", 1)]                                    # остаётся только то, что в лежащем файле


def test_a_broken_database_breaks_only_this_mode(client, tmp_path):
    (tmp_path / "platform.db").write_bytes(b"not a database, just some text " * 100)
    put(tmp_path)
    r = client.get("/api/config")
    assert r.status_code == 200 and r.json()["platform"]["datasets"] == [] and "platform.db" in r.json()["platform"]["error"]
    s, r = post(client, **RULE)
    assert s == 422 and "platform.db" in r["detail"]
    assert post(client, source="binance", local_min=1, scalp_min=1.5, confirm=1)[0] == 200                  # обычный режим работает


def test_an_unreadable_file_does_not_break_the_site(client, tmp_path):
    (tmp_path / "btc_indicators.csv").mkdir()                                          # открыть не получится, как и файл без прав
    r = client.get("/api/config")
    assert r.status_code == 200 and r.json()["platform"]["error"]


# ---------------- расчёт ----------------
def test_both_metrics_each_metric_alone_and_sides(client):
    put(client.dir)
    s, both = post(client, **RULE)
    assert s == 200 and idx(both) == [(3, "long"), (4, "long"), (5, "long"), (20, "short"), (21, "short")]
    assert idx(post(client, **RULE, only="local")[1]) == [(3, "long"), (4, "long"), (5, "long"), (10, "long"), (20, "short"), (21, "short"), (30, "short")]       # только Delta Index
    assert idx(post(client, **RULE, only="scalp")[1]) == [(3, "long"), (4, "long"), (5, "long"), (12, "long"), (20, "short"), (21, "short")]                       # только Deep Scalp
    assert idx(post(client, **RULE, side="short")[1]) == [(20, "short"), (21, "short")]
    assert idx(post(client, **{**RULE, "di_min": 150, "side": "long"})[1]) == [(3, "long"), (4, "long")]        # порог включительно
    assert idx(post(client, **{**RULE, "confirm": 2})[1]) == [(4, "long"), (5, "long"), (21, "short")]


def test_entry_is_not_earlier_than_the_indicator_bar_close(client):
    put(client.dir)
    _, r = post(client, **RULE)
    t = r["trades"][0]
    assert t["signal_ts"] == T0 + 3 * HALF == t["entry_ts"] and t["local"] == 150.0 and t["scalp"] == 1.8 and t["global"] is None
    assert t["fills"] and all(f["metrics"]["dg"] is None for f in t["fills"])
    assert r["platform"] == {"exchange": "binance", "tf": "30m", "points": 40} and r["source"] == {"id": "platform", "label": "PLATFORM binance 30m", "liq_source": None}
    assert r["params"]["di_min"] == 70 and r["params"]["top_enabled"] is True and r["top"]["enabled"] is False  # параметры — как прислали; топ-коинов в этих данных нет
    assert r["coin_index"] is None and r["dual"] is None


@pytest.mark.parametrize("extra", [{}, {"only": "local"}, {"only": "scalp"}, {"confirm": 2}, {"exit_long_ds": 1.2, "exit_short_ds": 1.1}, {"long_scalp_max": 1.85}, {"long_cross": "up", "long_cross_metric": "local"},
                                   {"short_cross": "down", "short_cross_metric": "scalp"}, {"sl_hold_strong": True}, {"cool_declines": 1, "cool_metric": "local"}, {"cool_drop": 5.0, "cool_metric": "local"},
                                   {"pyramid_enabled": True, "pyramid_max": 2, "pyramid_pct": 5}, {"trend_enabled": True, "trend_emas": [5], "trend_tf": "5m"}])
def test_same_numbers_give_the_same_trades_as_the_deep_mode(client, extra):
    """PLATFORM считается тем же движком: отчёты Maverick с Deep Local = Delta Index и тем же Deep Scalp дают в точности те же сделки."""
    put(client.dir)
    s, a = post(client, **{**RULE, **extra})
    settings = load_settings()
    # пороги Delta Index — в Local обычного режима (через умолчания: API не принимает в Local такие большие числа)
    defaults = {**settings.defaults, "local_min": RULE["di_min"], "short_local_max": RULE["short_di_max"]}
    same = dict(source="binance", top_enabled=False, scalp_min=RULE["scalp_min"], short_scalp_max=RULE["short_scalp_max"], confirm=1)
    b = run_backtest(DataStore(settings), defaults, BacktestParams(**{**same, **extra}), use_cache=False)
    assert s == 200 and a["trades"]
    assert trades(a) == trades(b) and idx(a) == idx(b) and a["skipped_reasons"] == b["skipped_reasons"]


def test_waiting_lines_and_errors_name_delta_index(client):
    put(client.dir)
    s, r = post(client, **RULE, cool_drop=1000, cool_metric="local", side="long")
    assert s == 200 and not r["trades"] and r["pending"] and all("DI" in x["lines"][0] and "DL" not in x["lines"][0] for x in r["pending"])
    s, r = post(client, **RULE, only="scalp", long_cross="up", long_cross_metric="local")
    assert s == 422 and "Delta Index" in r["detail"]


@pytest.mark.parametrize("kw,why", [({"platform_exchange": "coinbase"}, "не загружено"), ({"platform_tf": "5m"}, "есть: binance 30m"), ({"only": "global"}, "Global"),
                                    ({"cool_drop": 1, "cool_metric": "global"}, "Global"), ({"di_min": None}, "Delta Index ≥"), ({"short_di_max": None}, "Delta Index ≤"),
                                    ({"scalp_min": None}, "Scalp ≥"), ({"short_scalp_max": None}, "Scalp ≤")])
def test_wrong_settings_are_explained(client, kw, why):
    put(client.dir)
    s, r = post(client, **{**RULE, **kw})
    assert s == 422 and why in r["detail"], r


def test_unused_thresholds_may_be_empty(client):
    put(client.dir)
    assert post(client, **{**RULE, "di_min": None, "short_di_max": None, "only": "scalp"})[0] == 200
    assert post(client, **{**RULE, "scalp_min": None, "short_scalp_max": None, "only": "local"})[0] == 200
    assert post(client, **{**RULE, "short_di_max": None, "short_scalp_max": None, "side": "long"})[0] == 200


def test_without_data_the_mode_says_where_to_put_the_file(client, tmp_path):
    s, r = post(client, **RULE)
    assert s == 422 and "положите CSV" in r["detail"] and str(tmp_path / "btc_indicators.csv") in r["detail"]


def test_a_new_file_is_not_answered_from_the_cache(client):
    put(client.dir)
    assert idx(post(client, **RULE, side="long")[1]) == [(3, "long"), (4, "long"), (5, "long")]
    put(client.dir, _csv({4: (10.0, 1.0)}))                                                       # исправили одну точку в середине: снимок прошлого расчёта не годится
    assert idx(post(client, **RULE, side="long")[1]) == [(3, "long"), (5, "long")]


def test_the_deep_mode_cache_key_does_not_change():
    eff = {"side": "both", "local_min": 1.8, "entry_mode": "deep"}
    new = {**eff, "platform_exchange": "binance", "platform_tf": "5m", "di_min": 70.0, "short_di_max": -30.0}
    assert make_key(new, "binance", None, SYM) == make_key(eff, "binance", None, SYM)
    plat = {**new, "entry_mode": "platform"}
    assert make_key(plat, "binance", None, SYM, "1") != make_key(plat, "binance", None, SYM, "2")
    assert make_key(plat, "binance", None, SYM, "1") != make_key({**plat, "di_min": 80.0}, "binance", None, SYM, "1")


def test_liquidations_can_come_from_a_maverick_source(client):
    put(client.dir)
    s, r = post(client, **RULE, liq_hours=2, liq_frac=1, liq_pct=0)
    assert s == 422 and "ликвидаций" in r["detail"]
    s, r = post(client, **RULE, liq_hours=2, liq_frac=1, liq_pct=0, liq_source="binance")
    assert s == 200 and r["trades"] and r["trades"][0]["liq_long_k"] == 10.0 and r["source"]["liq_source"] == "binance"


def test_montecarlo_and_walkforward_work_with_delta_index(client, tmp_path):
    put(client.dir)
    r = client.post("/api/montecarlo", json={**RULE, "runs": 100, "seed": 1})
    assert r.status_code == 200, r.text
    r = client.post("/api/walkforward", json={**RULE, "grid": [{"param": "local_min", "values": [1, 2]}]})
    assert r.status_code == 422 and "PLATFORM" in r.json()["detail"]
    r = client.post("/api/walkforward", json={"grid": [{"param": "di_min", "values": [1, 2]}]})
    assert r.status_code == 422 and "PLATFORM" in r.json()["detail"]


def test_candles_are_downloaded_from_the_start_of_the_uploaded_data(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, hist_from=10)
    store = DataStore(load_settings())
    assert store.first_signal_ts() == T0 + 10 * HALF
    put(tmp_path)
    assert store.first_signal_ts() == T0


def test_platform_stays_out_of_monitoring_and_the_bot(client, tmp_path):
    put(client.dir)
    s = load_settings()
    with pytest.raises(ConfigError, match="PLATFORM"):
        validate({**RULE, "symbol": SYM}, s.defaults)
    with pytest.raises(ParamError, match="PLATFORM"):
        cached_result(DataStore(s), s.defaults, {**RULE, "symbol": SYM})
    r = client.post("/api/monitor/configs/import", json={"text": '{"entry_mode": "platform"}'})
    assert r.status_code == 422 and "PLATFORM" in r.json()["detail"]
    assert client.post("/api/runs", json={"name": "pf", "params": {**RULE, "symbol": SYM, "source": "binance"}, "tf": "auto", "summary": {}}).status_code == 200
    assert client.post("/api/monitor", json={"runs": True}).json()["entries"] == []
