"""Режим входа «Два источника»: пороги Deep основного источника И пороги Deep второго источника одновременно (отчёты склеиваются по времени)."""
import csv
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.core import backtest
from app.core.entries import entries
from app.main import create_app
from app.runcache import make_key
from app.service import _src2_gates
from test_api import H, M, T0

SYM = "BTC/USDT:USDT"
HALF = H // 2


def _candles(n, step=0.0004, base=100.0):
    price, rows = base, []
    for i in range(n):
        price *= 1 + step
        rows.append((T0 + i * M, price, price * 1.0002, price * 0.9998, price))
    return rows


def _write(path, rows):
    """rows: [(ts, local, scalp, global)]"""
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["id", "date_utc", "deep_global", "deep_local", "deep_scalp", "liq_long_k", "liq_short_k", "text"])
        for i, (ts, loc, sc, gl) in enumerate(rows, 1):
            w.writerow([i, datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat(), gl, loc, sc, 10.0, 20.0, ""])


# Binance (основной): Local 2.0, DS по отчётам; Coinbase (второй): те же номера, но отчёт приходит на 2 минуты позже; отчёта 15 у Coinbase нет совсем
BN = {i: 1.0 for i in range(40)} | {3: 1.6, 4: 1.6, 5: 1.6, 10: 1.3, 20: 1.9, 21: 1.9, 30: 1.5, 35: 0.3, 36: 0.3}
CB = {i: 1.0 for i in range(40)} | {3: 2.5, 4: 1.0, 5: 2.2, 10: 3.0, 20: 2.0, 21: 1.99, 30: 2.1, 35: 0.5, 36: 1.5}


def make_client(tmp_path, monkeypatch, cb_shift=2 * M, drop=(15,), cb_ts_offset=0):
    bn = [(T0 + i * HALF, 2.0, BN[i], 1.0) for i in range(40)]
    cb = [(T0 + i * HALF + cb_shift + cb_ts_offset, 2.0, CB[i], 1.0) for i in range(40) if i not in drop]
    _write(tmp_path / "bn.csv", bn)
    _write(tmp_path / "cb.csv", cb)
    cache = tmp_path / "cache"
    cache.mkdir()
    with open(backtest.cache_path("binanceusdm", SYM, "1m", str(cache)), "w", newline="") as f:
        csv.writer(f).writerows(_candles(3000))
    for k, v in dict(SOURCES="binance,coinbase", SOURCE_DEFAULT="binance", SOURCE_BINANCE_LABEL="Binance Maverick", SOURCE_BINANCE_FILE=str(tmp_path / "bn.csv"),
                     SOURCE_COINBASE_LABEL="Coinbase Maverick", SOURCE_COINBASE_FILE=str(tmp_path / "cb.csv"), HISTORY_FILE="", LIQ_FILE="", LIQ_SOURCE="",
                     CACHE_DIR=str(cache), SYMBOLS=SYM, SYMBOL_DEFAULT=SYM, SYMBOL="", LOCAL_MIN="1.65", SCALP_MIN="1.45", SHORT_LOCAL_MAX="9", SHORT_SCALP_MAX="0.65", SIDE="both", ONLY="scalp",
                     CONFIRM="1", TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="", STATE_FILE=str(tmp_path / "s.json"), ASSETS_FILE=str(tmp_path / "a.json"), COOL_DROP="",
                     COOL_DECLINES="", LIQ_HOURS="", COOLDOWN_H="0", ORDER_SIZE="0.1", FEE="0", SLIPPAGE="0", TOP_ENABLED="false", GLOBAL_MIN="", SHORT_GLOBAL_MAX="", ENTRY_MODE="",
                     COIN_INDEX_MIN="", SOURCE2="").items():
        monkeypatch.setenv(k, v)
    return TestClient(create_app(load_settings()))


def post(c, **kw):
    r = c.post("/api/backtest", json=kw)
    return r.status_code, r.json()


def idx(r):
    return [(round((x["ts"] - T0) / HALF), x["side"]) for x in r["signals"]]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    return make_client(tmp_path, monkeypatch)


DUAL = dict(entry_mode="dual_source", source2="coinbase", src2_scalp_min=2.0, side="long")


def test_long_needs_both_sources_and_thresholds_are_inclusive(client):
    s, deep = post(client, source="binance", side="long")
    assert s == 200 and [i for i, _ in idx(deep)] == [3, 4, 5, 20, 21, 30] and deep["dual"] is None                    # обычный режим: только Binance DS ≥ 1.45
    s, r = post(client, source="binance", **DUAL)                                                                      # «лонг, если DS Binance ≥ 1.45 и DS Coinbase ≥ 2»
    assert s == 200 and [i for i, _ in idx(r)] == [3, 5, 20, 30]                                                        # 4 (CB 1.0), 21 (CB 1.99) отсечены; 20 — ровно на пороге 2.0
    d = r["dual"]
    assert (d["source"], d["source2"], d["pair_min"], d["primary_reports"], d["second_reports"], d["pairs"], d["unmatched"]) == ("Binance Maverick", "Coinbase Maverick", 15.0, 40, 39, 39, 1)
    assert (d["primary_ok"], d["both_ok"]) == (6, 4) and r["coin_index"] is None
    assert r["params"]["entry_mode"] == "dual_source" and r["params"]["source2"] == "coinbase"


def test_pair_time_is_the_later_of_the_two_reports_so_nothing_is_known_in_advance(client):
    s, r = post(client, source="binance", **DUAL)
    assert [x["ts"] - T0 for x in r["signals"]][:2] == [3 * HALF + 2 * M, 5 * HALF + 2 * M]                              # отчёт Coinbase приходит на 2 минуты позже — вход не раньше него
    assert all(t["signal_ts"] >= T0 + 3 * HALF + 2 * M for t in r["trades"]) and r["trades"][0]["entry_ts"] >= T0 + 3 * HALF + 2 * M


def test_pair_window_is_inclusive_and_the_nearest_report_wins(tmp_path, monkeypatch):
    c = make_client(tmp_path, monkeypatch)                                                                             # Coinbase приходит на 2 минуты позже
    s, err = post(c, source="binance", src2_pair_min=1, **DUAL)                                                        # окно 1 мин меньше разницы в 2 мин — пар нет
    assert s == 422 and "ни одного отчёта" in err["detail"] and "окно" in err["detail"]
    s, ok = post(c, source="binance", src2_pair_min=2, **DUAL)                                                         # граница окна включается
    assert s == 200 and ok["dual"]["pairs"] == 39 and [i for i, _ in idx(ok)] == [3, 5, 20, 30]


def test_a_lagging_source_is_paired_with_its_nearest_earlier_report(tmp_path, monkeypatch):
    (tmp_path / "lag").mkdir()
    c = make_client(tmp_path / "lag", monkeypatch, cb_shift=20 * M)                                                   # Coinbase опаздывает на 20 минут
    s, r = post(c, source="binance", **DUAL)
    d = r["dual"]
    assert s == 200 and d["pairs"] == 38 and d["unmatched"] == 2                                                       # отчёт 0 (Coinbase ближе чем в 15 мин ещё нет) и 16 (у Coinbase нет отчёта 15) без пары
    assert [i for i, _ in idx(r)] == [4, 21]                                                                           # к отчёту Binance i подбирается ближайший по времени, т.е. отчёт Coinbase i−1 (на 10 минут РАНЬШЕ)
    assert [x["ts"] - T0 for x in r["signals"]] == [4 * HALF, 21 * HALF]                                               # время пары — более позднее (отчёт Binance), заглядывания вперёд нет
    assert not any("без пары" in w for w in r["warnings"])                                                             # 2 из 40 — немного, предупреждения нет


def test_many_unmatched_reports_give_a_warning(tmp_path, monkeypatch):
    c = make_client(tmp_path, monkeypatch, drop=tuple(range(10, 22)))                                                  # у Coinbase нет 12 отчётов подряд — у Binance они остаются без пары
    s, r = post(c, source="binance", **DUAL)
    assert s == 200 and r["dual"]["unmatched"] == 12 and any("остались без пары" in w and "Coinbase Maverick" in w for w in r["warnings"])
    assert [i for i, _ in idx(r)] == [3, 5, 30]                                                                        # 20 и 21 пришлись на пропуск — без пары входа нет


def test_shorts_use_their_own_second_source_thresholds(client):
    s, r = post(client, source="binance", entry_mode="dual_source", source2="coinbase", src2_scalp_min=2.0, src2_short_scalp_max=1.0, side="both")
    assert s == 200 and [x for x in idx(r) if x[1] == "short"] == [(35, "short")]                                       # 36: DS Coinbase 1.5 > 1.0
    assert [x for x in idx(r) if x[1] == "long"] == [(3, "long"), (5, "long"), (20, "long"), (30, "long")]
    s, lo = post(client, source="binance", **DUAL)
    assert [x for x in idx(lo) if x[1] == "short"] == []                                                               # «только лонг» — шортов нет, у второго источника пороги шорта не требуются
    s, shorts_only = post(client, source="binance", entry_mode="dual_source", source2="coinbase", src2_short_scalp_max=1.0, side="short")
    assert s == 200 and idx(shorts_only) == [(35, "short")]


def test_trades_carry_second_source_metrics(client):
    s, r = post(client, source="binance", **DUAL)
    first = r["trades"][0]
    assert first["scalp"] == 1.6 and first["scalp2"] == 2.5 and first["local2"] == 2.0 and first["global2"] == 1.0
    s, deep = post(client, source="binance", side="long")
    assert "scalp2" not in deep["trades"][0]                                                                           # в обычном режиме полей второго источника нет


def test_validation(client):
    assert post(client, entry_mode="dual_source", src2_scalp_min=2.0)[1]["detail"].endswith("выберите второй источник отчётов")
    s, same = post(client, source="binance", entry_mode="dual_source", source2="binance", src2_scalp_min=2.0)
    assert s == 422 and "отличаться" in same["detail"]
    s, unknown = post(client, source="binance", entry_mode="dual_source", source2="нет-такого", src2_scalp_min=2.0)
    assert s == 422 and "Неизвестный источник" in unknown["detail"]
    s, no_long = post(client, source="binance", entry_mode="dual_source", source2="coinbase", side="long")
    assert s == 422 and "для лонга" in no_long["detail"]
    s, no_short = post(client, source="binance", entry_mode="dual_source", source2="coinbase", src2_scalp_min=2.0, side="both")
    assert s == 422 and "для шорта" in no_short["detail"]
    assert post(client, entry_mode="dual_source", source2="coinbase", src2_scalp_min=99, side="long")[0] == 422             # вне диапазона схемы
    assert post(client, entry_mode="dual_source", source2="coinbase", src2_scalp_min=2.0, src2_pair_min=0, side="long")[0] == 422


def test_second_source_gate_function_handles_missing_values_and_sides():
    sec = {1: (2.0, 2.5, None), 2: (None, 2.5, 1.0)}
    long_g, short_g = _src2_gates({"src2_scalp_min": 2.0, "src2_global_min": 0.5, "src2_short_local_max": 1.0}, sec)
    assert long_g({"ts": 1}) is False and long_g({"ts": 2}) is True and long_g({"ts": 3}) is False                        # нет Global у второго — условие не выполнено; нет пары — не выполнено
    assert short_g({"ts": 1}) is False and short_g({"ts": 2}) is False                                                 # Local ≤ 1.0: 2.0 — нет; значения нет — нет
    assert _src2_gates({}, sec) == (None, None)


def test_gate_pair_in_entries_is_applied_per_side():
    sigs = [(T0 + i * HALF, 2.0, 2.0, 10.0, 20.0) for i in range(2)] + [(T0 + (2 + i) * HALF, 0.0, 0.0, 10.0, 20.0) for i in range(2)]
    only_long_second = (lambda s: s["ts"] == sigs[1][0], None)                                                          # фильтр у лонга, у шорта фильтра нет
    got = entries(sigs, 1.0, 1.0, confirm=1, short=(0.5, 0.5), gate=only_long_second)
    assert got == [(sigs[1][0], 1), (sigs[2][0], -1), (sigs[3][0], -1)]
    both = entries(sigs, 1.0, 1.0, confirm=1, short=(0.5, 0.5), gate=(lambda s: False, lambda s: s["ts"] == sigs[3][0]))
    assert both == [(sigs[3][0], -1)]


def test_cache_key_and_bot_import(client):
    eff = {"symbol": SYM, "sl_pct": 2.0}
    key = make_key(eff, "src", None, SYM)
    off = {"source2": None, "src2_local_min": None, "src2_scalp_min": 2.0, "src2_pair_min": 15.0}
    assert make_key({**eff, **off}, "src", None, SYM) == key and make_key({**eff, "entry_mode": "deep", **off}, "src", None, SYM) == key        # обычный режим: поля второго источника в ключ не входят
    d1 = make_key({**eff, "entry_mode": "dual_source", **off, "source2": "coinbase"}, "src", None, SYM)
    assert d1 != key and d1 != make_key({**eff, "entry_mode": "dual_source", **off, "source2": "coinbase", "src2_scalp_min": 2.5}, "src", None, SYM)
    assert d1 != make_key({**eff, "entry_mode": "dual_source", **off, "source2": "binance"}, "src", None, SYM)
    from app.botconfigs import ConfigError, validate
    with pytest.raises(ConfigError, match="только в бэктесте"):
        validate({"symbol": SYM, "entry_mode": "dual_source", "source2": "coinbase", "src2_scalp_min": 2}, load_settings().defaults)
    from app.legacy_off import LEGACY_OFF
    assert LEGACY_OFF["source2"] is None and LEGACY_OFF["src2_pair_min"] == 15.0 and LEGACY_OFF["src2_scalp_min"] is None
