"""Режим TradFi через API: выключен без базы, свечи графика из базы, бэктест (сделки, комиссия за сторону, выходы по сторонам), ограничения для бота и мониторинга."""
import csv
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.botconfigs import ConfigError, validate
from app.config import load_settings
from app.core import backtest
from app.main import create_app
from app.monitor import cached_result
from app.runcache import make_key
from app.service import ParamError, effective_params
from app.schemas import BacktestParams
from tradfi_fixture import DAY, T0, add_book, add_candles, add_instrument, connect

SYM = "BTC/USDT:USDT"
GOLD = "tradfi:gold"
MINUTES = 3 * 1440
SNAP = 1800
S0 = T0 + 6 * 3600        # данные начинаются в понедельник 06:00 UTC = 01:00 по Нью-Йорку: торговая неделя уже идёт


def write_reports(path):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["id", "date_utc", "deep_global", "deep_local", "deep_scalp", "liq_long_k", "liq_short_k", "text"])
        for i in range(5):
            w.writerow([i + 1, datetime.fromtimestamp(T0 + i * 3600, timezone.utc).isoformat(), 1.0, 1.0, 1.0, 10.0, 20.0, ""])


def gold_closes():
    """Цена по минутам: рост к 101.5 (тейк лонга +1 %), падение к 99 (тейк шорта +2 %), падение к 96.5 (стоп лонга −1 %; при плече 25× — ликвидация)."""
    return [100.0 if i < 125 else 101.5 if i < 300 else 99.0 if i < 480 else 96.5 for i in range(MINUTES)]


# снимки: k-й — через k * 30 минут от начала; 4-й — стрелка вверх (минута 119), 10-й — вниз (минута 299), 16-й — снова вверх (минута 479)
def book_rows(extra=None):
    ratios = {4: [1, 2.5, 1, 1], 10: [1, 1, 0.8, 1], 16: [1, 2.5, 1, 1], **(extra or {})}
    return [{"ts": S0 + SNAP * k, "ratios": ratios.get(k, [1.0, 1.0, 1.0, 1.0])} for k in range(1, 3 * 48 + 1)]


def make_db(path, rows=None, closes=None):
    con = connect(path)
    add_instrument(con, "gold")
    add_candles(con, "gold", "1m", S0, MINUTES, 60, closes=closes or gold_closes())
    add_book(con, "gold", "30m_avg", rows or book_rows())
    con.commit()
    con.close()


def make_client(tmp_path, monkeypatch, db=True, **env):
    write_reports(tmp_path / "bn.csv")
    cache = tmp_path / "cache"
    cache.mkdir(exist_ok=True)
    with open(backtest.cache_path("binanceusdm", SYM, "1m", str(cache)), "w", newline="") as f:
        csv.writer(f).writerows([(T0 * 1000 + i * 60000, 100, 100, 100, 100) for i in range(100)])
    if db:
        make_db(tmp_path / "marketdata.db")
    base = dict(SOURCES="binance", SOURCE_DEFAULT="binance", SOURCE_BINANCE_LABEL="Binance", SOURCE_BINANCE_FILE=str(tmp_path / "bn.csv"), HISTORY_FILE="", LIQ_FILE="", LIQ_SOURCE="",
                CACHE_DIR=str(cache), SYMBOLS=SYM, SYMBOL_DEFAULT=SYM, SYMBOL="", STATE_FILE=str(tmp_path / "s.json"), ASSETS_FILE=str(tmp_path / "a.json"),
                TRADFI_DB=str(tmp_path / "marketdata.db"), TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="", COOL_DROP="", COOL_DECLINES="", LIQ_HOURS="", COOLDOWN_H="0",
                FEE="0", SLIPPAGE="0", TOP_ENABLED="false", GLOBAL_MIN="", SHORT_GLOBAL_MAX="", ENTRY_MODE="", COIN_INDEX_MIN="", SOURCE2="", CANDLES_SYNC="false", HISTORY_SYNC="false")
    for k, v in {**base, **env}.items():
        monkeypatch.setenv(k, v)
    return TestClient(create_app(load_settings()))


def exit_(take, stop, **kw):
    return {"takeCount": "1", "take": str(take), "take2": "2", "take3": "3", "stop": str(stop), "breakeven": False,
            "shares": {"1": ["100"], "2": ["50", "50"], "3": ["40", "30", "30"]}, **kw}


def params(**kw):
    tradfi = {"source": "average", "incomplete": False,
              "signals": [{"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": "2"}]},
                          {"color": "down", "on": True, "conditions": [{"depth": "5", "op": "<=", "value": "0.9"}]}],
              "streakUp": "1", "streakDown": "1", "streakMode": "each", "maxLong": "1", "maxShort": "1", "reverse": False,
              "exits": {"long": exit_(1, 1), "short": exit_(2, 1)},
              "trend": {"long": {"direction": "above", "periods": [], "frames": []}, "short": {"direction": "below", "periods": [], "frames": []}}}
    tradfi.update(kw.pop("tradfi", {}))
    return {"entry_mode": "tradfi", "symbol": GOLD, "deposit": 1000, "trade_pct": 10, "leverage": 10, "compound": False, "fee": 0.0005,
            "weekend_no_entry": False, "weekend_close": False, "tradfi": tradfi, **kw}


def post(c, **kw):
    r = c.post("/api/backtest", json=params(**kw))
    return r.status_code, r.json()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    return make_client(tmp_path, monkeypatch)


# ---------- режим выключен без базы ----------
def test_mode_is_off_without_a_database_and_other_modes_keep_working(tmp_path, monkeypatch):
    c = make_client(tmp_path, monkeypatch, db=False)
    cfg = c.get("/api/config").json()["tradfi"]
    assert cfg["available"] is False and cfg["instruments"] == [] and "TRADFI_DB" in cfg["reason"] and "не найден" in cfg["reason"]
    r = c.post("/api/backtest", json=params())
    assert r.status_code == 404 and "Нет базы режима TradFi" in r.json()["detail"]
    assert c.get("/api/candles", params={"symbol": GOLD}).status_code == 404
    assert c.get("/api/tradfi/status", params={"instrument": "gold"}).status_code == 404
    assert c.post("/api/backtest", json={"symbol": SYM, "side": "long", "source": "binance"}).status_code in (200, 422)     # обычный режим не затронут (ответ зависит от данных, не от TradFi)


def test_config_lists_ready_instruments_and_the_chart_reads_candles_from_the_database(client):
    cfg = client.get("/api/config").json()["tradfi"]
    assert cfg["available"] is True and [i["id"] for i in cfg["instruments"]] == ["gold"]
    gold = cfg["instruments"][0]
    assert (gold["symbol"], gold["label"], gold["max_leverage"], gold["sources"], gold["default_source"]) == (GOLD, "GOLD", 25, ["average"], "average")
    assert gold["depths"] == ["1.5", "3", "5", "8"] and 60 in gold["timeframes"]
    r = client.get("/api/candles", params={"symbol": GOLD, "tf": 60, "max_bars": 5000})
    bars = r.json()["bars"]
    assert r.status_code == 200 and len(bars) == MINUTES and bars[0][0] == S0 and bars[125][4] == 101.5
    r = client.get("/api/candles", params={"symbol": GOLD, "tf": 3600})
    assert r.json()["tf"] == 3600 and len(r.json()["bars"]) == 72
    cut = client.get("/api/candles", params={"symbol": GOLD, "tf": 60}).json()                                  # шире max_bars: остаётся последняя часть
    assert cut["truncated"] is True and len(cut["bars"]) == 3001 and cut["bars"][-1][0] == S0 + (MINUTES - 1) * 60
    assert client.get("/api/candles", params={"symbol": "tradfi:nope"}).status_code == 422
    st = client.get("/api/tradfi/status", params={"instrument": "gold"}).json()
    assert st["candles_until"] == S0 + MINUTES * 60 and st["book_until"] == {"average": S0 + SNAP * 144} and st["version"]
    assert client.get("/api/tradfi/status", params={"instrument": "nope"}).status_code == 422


# ---------- бэктест ----------
def test_trades_use_the_close_of_the_snapshot_minute_per_side_exits_and_fee_per_side(client):
    s, r = post(client)
    assert s == 200
    t1, t2, t3 = r["trades"]
    # лонг: вход по закрытию минуты 119 (она закрылась в момент снимка), тейк +1 %: 1000 $ объёма * (1 % − 2 * 0.05 %) = 9 $
    assert (t1["side"], t1["entry"], t1["entry_ts"], t1["signal_ts"]) == ("long", 100.0, (S0 + 4 * SNAP) * 1000, (S0 + 4 * SNAP) * 1000)
    assert (t1["reason"], t1["exit"], t1["tp_hits"]) == ("TP", pytest.approx(101.0), 1) and t1["exit_ts"] == (S0 + 125 * 60) * 1000
    assert (t1["margin"], t1["notional"]) == (100.0, 1000.0) and t1["pnl_usd"] == pytest.approx(9.0) and t1["pnl_pct"] == pytest.approx(0.9)
    # шорт со своим тейком 2 %: 1000 * (2 % − 0.1 %) = 19 $; у шорта и лонга выходы разные
    assert (t2["side"], t2["entry"], t2["reason"], t2["exit"]) == ("short", 101.5, "TP", pytest.approx(101.5 * 0.98)) and t2["pnl_usd"] == pytest.approx(19.0)
    assert t2["sl"] == pytest.approx(101.5 * 1.01) and t1["sl"] == pytest.approx(100 * 0.99) and t2["tps"] == [pytest.approx(101.5 * 0.98)]
    # лонг по стопу −1 %: 1000 * (−1 % − 0.1 %) = −11 $
    assert (t3["side"], t3["reason"], t3["exit"]) == ("long", "SL", pytest.approx(99 * 0.99)) and t3["pnl_usd"] == pytest.approx(-11.0)
    st = r["stats"]["total"]
    assert st["trades"] == 3 and st["tp"] == 2 and st["sl"] == 1 and st["total_usd"] == pytest.approx(17.0) and st["winrate"] == pytest.approx(200 / 3)
    assert r["stats"]["long"]["trades"] == 2 and r["stats"]["short"]["trades"] == 1 and r["stats"]["short"]["total_usd"] == pytest.approx(19.0)
    assert r["tradfi"]["fee_pct"] == pytest.approx(0.1) and r["tradfi"]["total"]["trades"] == 3 and r["tradfi"]["total"]["finalEquity"] == pytest.approx(1017.0)
    assert t1["tradfi"]["rules"] == ["3 % > 2"] and t1["tradfi"]["values"] == [{"depth": "3", "value": 2.5}] and t1["tradfi"]["streak"] == {"length": 1, "need": 1.0}
    assert [x["label"] for x in t1["fills"]] == ["TP1"] and t3["fills"][0]["label"] == "SL" and t3["bal_entry"] == pytest.approx(1028.0)         # счёт на момент входа: депозит + результаты двух закрытых сделок


def test_response_has_everything_the_page_reads_from_a_backtest(client):
    s, r = post(client)
    assert s == 200
    for key in ("params", "symbol", "source", "warnings", "range", "stats", "trades", "signals", "signals_truncated", "skipped_reasons", "time_stats", "hold_stats", "weekday_split",
                "pending", "ready_now", "hold_now", "last_signals", "equity", "monthly", "top", "trend", "coin_index", "dual", "tradfi"):
        assert key in r, key
    for key in ("total", "long", "short", "first_half", "second_half"):
        assert {"trades", "winrate", "total_usd", "profit_factor", "max_dd_usd", "sharpe", "tp_reach", "positions"} <= set(r["stats"][key]), key
    assert {"max_dd_real_usd", "max_dd_real_pct", "min_equity_usd"} <= set(r["stats"]["total"])
    assert r["symbol"] == GOLD and r["source"]["id"] == "average" and r["top"] == {"enabled": False}
    assert [(x["side"], x["taken"], x["trend_blocked"]) for x in r["signals"]] == [("long", True, False), ("short", True, False), ("long", True, False)]
    assert r["range"]["first_ts"] == (S0 + SNAP) * 1000 and r["range"]["candles_last_ts"] == (S0 + (MINUTES - 1) * 60) * 1000
    assert r["equity"][0] == [r["trades"][0]["entry_ts"], 0.0] and r["equity"][-1][1] == pytest.approx(17.0)
    assert r["monthly"] == [{"month": "2026-01", "trades": 3, "pnl_usd": pytest.approx(17.0), "wins": 2}]
    assert sum(r["time_stats"]["entry"]["day"][d]["trades"] for d in range(7)) == 3 and r["hold_stats"]["summary"]["all"]["n"] == 3
    assert r["weekday_split"]["weekday"]["trades"] == 3 and r["weekday_split"]["entered"]["weekday"] == 3


def test_deposit_leverage_and_compounding_come_from_the_common_fields(client):
    s, r = post(client, trade_pct=50, leverage=4, compound=True, fee=0)
    t1, t2, t3 = r["trades"]
    assert (t1["margin"], t1["notional"], t1["pnl_usd"]) == (500.0, 2000.0, pytest.approx(20.0))           # 1 % от объёма 2000 $, без комиссии
    assert (t2["margin"], t2["bal_entry"], t2["pnl_usd"]) == (pytest.approx(510.0), pytest.approx(1020.0), pytest.approx(40.8))      # сложный процент: 50 % от счёта 1020 $, тейк шорта 2 %
    assert (t3["margin"], t3["bal_entry"], t3["pnl_usd"]) == (pytest.approx(530.4), pytest.approx(1060.8), pytest.approx(-21.216))
    s, r = post(client, trade_pct=50, leverage=4, compound=False, fee=0)
    assert [t["margin"] for t in r["trades"]] == [500.0, 500.0, 500.0]                                      # без сложного процента — от начального депозита
    s, r = post(client, leverage=26)
    assert s == 422 and "Плечо" in r["detail"] and "25" in r["detail"]                                         # у инструмента максимум 25×


def test_a_stop_not_closer_than_liquidation_is_reported_and_liquidates(client):
    s, r = post(client, leverage=25, tradfi={"exits": {"long": exit_(1, 5), "short": exit_(2, 1)}})
    assert s == 200 and any("ликвидаци" in w for w in r["warnings"])
    t3 = r["trades"][2]
    assert t3["reason"] == "LIQ" and t3["pnl_usd"] == pytest.approx(-100.0)                                  # вся маржа 100 $
    assert r["tradfi"]["liquidation"]["long"] == pytest.approx(100 * (1 / 25 - 0.02) / 0.98) and t3["exit"] == pytest.approx(99 * (1 - 0.0204 / 1.0), rel=1e-3)


def make_db_over(client, rows):
    path = client.app.state.settings.tradfi_db
    path.unlink()
    make_db(path, rows)


UP_SERIES = {5: [1, 2.5, 1, 1], 6: [1, 2.5, 1, 1], 7: [1, 2.5, 1, 1]}          # стрелки вверх на снимках 4, 5, 6, 7 подряд


def test_series_of_reports_and_position_limits(client):
    make_db_over(client, book_rows(UP_SERIES))
    s, r = post(client, tradfi={"maxLong": "", "streakUp": "3", "streakMode": "once"})
    longs = [x for x in r["signals"] if x["side"] == "long"]
    assert s == 200 and [x["ts"] for x in longs][:1] == [(S0 + 6 * SNAP) * 1000]                           # вход на третьем отчёте подряд и только один раз
    assert r["tradfi"]["once"] is True and r["tradfi"]["required"] == {"up": 3.0, "down": 1.0}
    s, r = post(client, tradfi={"maxLong": "", "streakUp": "3", "streakMode": "each"})
    assert [x["ts"] for x in r["signals"] if x["side"] == "long"][:2] == [(S0 + 6 * SNAP) * 1000, (S0 + 7 * SNAP) * 1000]       # each — на каждом отчёте после серии
    s, r = post(client, tradfi={"maxLong": "1"})
    assert r["skipped_reasons"] == {"позиция этой стороны уже открыта (лимит позиций)": 2}                  # снимки 6 и 7: лонг со снимка 5 ещё открыт
    assert [(x["ts"], x["taken"]) for x in r["signals"] if x["side"] == "long"] == [((S0 + k * SNAP) * 1000, k in (4, 5, 16)) for k in (4, 5, 6, 7, 16)]
    s, r = post(client, tradfi={"maxLong": "2"})
    assert r["skipped_reasons"] == {"позиция этой стороны уже открыта (лимит позиций)": 1} and len(r["trades"]) == 5
    s, r = post(client, tradfi={"maxLong": ""}, trade_pct=60)
    assert r["skipped_reasons"] == {"не хватает свободной маржи": 3}                                          # на вторую позицию 60 % депозита уже не хватает


def test_opposite_signal_closes_positions_when_reverse_is_on(client):
    make_db_over(client, book_rows(UP_SERIES))
    s, r = post(client, tradfi={"maxLong": "", "reverse": True})
    rev = [t for t in r["trades"] if t["reason"] == "REV"]
    assert s == 200 and len(rev) == 3 and all(t["exit_ts"] == (S0 + 300 * 60) * 1000 and t["fills"][-1]["label"] == "REV" for t in rev)     # шорт со снимка 10 закрыл три лонга
    assert all(t["exit"] == 101.5 and t["pnl_usd"] == pytest.approx(-1.0) for t in rev) and r["stats"]["total"]["rev"] == 3         # закрытие по цене 101.5 = вход: остаётся комиссия
    s, r = post(client, tradfi={"maxLong": ""})
    assert not any(t["reason"] == "REV" for t in r["trades"])


def test_date_range_limits_signals_and_candles(client):
    s, r = post(client, date_from="2026-01-06")
    assert s == 200 and r["trades"] == [] and r["range"]["first_ts"] >= (T0 + DAY) * 1000                  # все стрелки были 5 января
    s, r = post(client, date_to="2026-01-05")
    assert s == 200 and r["range"]["last_ts"] < (T0 + DAY) * 1000 and len(r["trades"]) == 3
    s, r = post(client, date_from="2026-01-07")
    assert s == 200 and r["trades"] == [] and r["range"]["candles_last_ts"] == (S0 + (MINUTES - 1) * 60) * 1000
    s, r = post(client, date_from="2026-02-01")
    assert s == 422 and "нет снимков" in r["detail"].lower()


def test_wrong_inputs_give_clear_errors(client):
    s, r = post(client, symbol=SYM)
    assert s == 422 and "только с инструментами TradFi" in r["detail"]
    s, r = post(client, symbol="tradfi:nope")
    assert s == 422 and "Неизвестный инструмент" in r["detail"]
    s, r = post(client, tradfi={"signals": []})
    assert s == 422 and "Нет действующих сигналов" in r["detail"]
    s, r = post(client, tradfi={"source": "l4"})
    assert s == 422 and "нет данных стакана" in r["detail"].lower()
    s, r = post(client, tradfi={"exits": {"long": exit_(1, 0), "short": exit_(2, 1)}})
    assert s == 422 and "Стоп-лосс" in r["detail"]
    s, r = post(client, tradfi={"signals": [{"color": "sideways", "conditions": []}]})
    assert s == 422


def test_trend_filter_blocks_arrows_and_is_shown_as_waiting(tmp_path, monkeypatch):
    c = make_client(tmp_path, monkeypatch)
    trend = {"long": {"direction": "above", "periods": [10], "frames": ["1h"]}, "short": {"direction": "below", "periods": [], "frames": []}}
    s, r = post(c, tradfi={"trend": trend})
    assert s == 200 and r["trend"]["enabled"] is True
    assert [t["side"] for t in r["trades"]] == ["short"]                                                     # у лонга EMA 10 на 1 часе ещё нет истории: стрелки не прошли фильтр
    blocked = [x for x in r["signals"] if x["trend_blocked"]]
    assert len(blocked) == 2 and all(x["reason"] == "против тренда" and not x["taken"] for x in blocked) and r["trend"]["blocked"] == 2
    waiting = [p for p in r["pending"] if p["waiting"] == ["trend"]]
    assert len(waiting) == 2 and "EMA 10 (1h)" in waiting[0]["lines"][0] and "нет истории" in " ".join(waiting[0]["lines"])
    assert r["skipped_reasons"]["против тренда"] == 2


# ---------- только бэктест ----------
def test_tradfi_configs_cannot_go_to_the_bot_or_the_monitor(client):
    defaults = client.app.state.settings.defaults
    with pytest.raises(ConfigError, match="только в бэктесте"):
        validate(params(), defaults)
    with pytest.raises(ParamError, match="только в бэктесте"):
        cached_result(client.app.state.store, defaults, params())
    r = client.post("/api/walkforward", json={**params(), "grid": [{"param": "sl_pct", "values": [1, 2]}]})
    assert r.status_code == 422 and "TradFi" in r.json()["detail"]
    r = client.post("/api/monitor/configs/import", json={"text": json.dumps({"name": "gold", "params": params()})})
    assert r.status_code == 422 and "только в бэктесте" in r.json()["detail"]
    assert client.get("/api/monitor/configs/1").status_code in (404, 422)


def test_the_new_field_does_not_change_result_cache_keys_of_other_modes():
    defaults = {"deposit": 1000, "side": "long", "leverage": 5}
    base = make_key(defaults, "binance", None, SYM)
    assert make_key({**defaults, "tradfi": None}, "binance", None, SYM) == base
    assert make_key({**defaults, "tradfi": {"signals": []}}, "binance", None, SYM) == base
    eff = effective_params({"tps": [], "top_tps": []}, BacktestParams(entry_mode="tradfi", tradfi={"streakUp": 2}))
    assert isinstance(eff["tradfi"], dict) and eff["tradfi"]["streakUp"] == 2


def test_montecarlo_works_on_tradfi_trades(client):
    r = client.post("/api/montecarlo", json={**params(), "runs": 100, "seed": 1})
    assert r.status_code == 200 and r.json()["runs"] == 100


def test_sync_settings_come_from_env(tmp_path, monkeypatch):
    c = make_client(tmp_path, monkeypatch)
    s = c.app.state.settings
    assert s.tradfi_sync is False and s.oxarchive_key is None and s.tradfi_sync_instruments == ["xyz100", "sp500", "silver", "cl", "gold"] and s.tradfi_l4 is True
    st = c.get("/api/tradfi/status", params={"instrument": "gold"}).json()
    assert st["sync"]["enabled"] is False and "TRADFI_SYNC" in st["sync"]["reason"] and st["sync"]["last_error"] is None
    assert c.post("/api/tradfi/sync/run").status_code == 409
    monkeypatch.setenv("OXARCHIVE_API_KEY", "k")                                  # есть ключ — обновление включается само
    from app.config import load_settings
    s2 = load_settings()
    assert s2.tradfi_sync is True and s2.oxarchive_key == "k"
    monkeypatch.setenv("TRADFI_SYNC", "false")
    monkeypatch.setenv("TRADFI_SYNC_INSTRUMENTS", "Gold, sp500")
    monkeypatch.setenv("TRADFI_L4", "false")
    s3 = load_settings()
    assert s3.tradfi_sync is False and s3.tradfi_sync_instruments == ["gold", "sp500"] and s3.tradfi_l4 is False


def test_the_page_config_says_why_the_mode_is_off(tmp_path, monkeypatch):
    c = make_client(tmp_path, monkeypatch, db=False)
    reason = c.get("/api/config").json()["tradfi"]["reason"]
    assert str(tmp_path / "marketdata.db") in reason and "не найден" in reason and "Docker" in reason and "/app/data" in reason
    assert c.get("/api/tradfi/instruments").json()["reason"] == reason
    r = c.get("/api/tradfi/status", params={"instrument": "gold"})
    assert r.status_code == 404 and "не найден" in r.json()["detail"]
    (tmp_path / "empty").mkdir()
    empty = make_client(tmp_path / "empty", monkeypatch, db=False)                            # файл есть, но в нём нет ни одного инструмента
    connect(tmp_path / "empty" / "marketdata.db").commit()
    cfg = empty.get("/api/config").json()["tradfi"]
    assert cfg["available"] is False and "нет ни одного инструмента" in cfg["reason"]


def test_a_bare_file_name_in_tradfi_db_is_looked_up_in_the_data_folder(tmp_path, monkeypatch):
    from app import config
    data = tmp_path / "data"
    data.mkdir()
    (data / "marketdata.db").write_bytes(b"x")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setenv("TRADFI_DB", "marketdata.db")
    assert config.load_settings().tradfi_db == (data / "marketdata.db").resolve()              # в backend/ такого файла нет — берётся из data/
    monkeypatch.setenv("TRADFI_DB", "sub/marketdata.db")
    assert config.load_settings().tradfi_db == (config.BACKEND_DIR / "sub" / "marketdata.db").resolve()       # путь с папкой — как задан
    monkeypatch.delenv("TRADFI_DB")
    assert config.load_settings().tradfi_db == (config.BACKEND_DIR / ".." / "data" / "marketdata.db").resolve()
