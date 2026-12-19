"""Стоп и тейки в ATR через API бэктеста."""
import pytest

from test_api import H, M, T0, client  # noqa: F401  (client — фикстура из test_api)


def post(client, **kw):
    r = client.post("/api/backtest", json={"top_enabled": False, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_defaults_are_percent_and_old_requests_do_not_change(client):
    j = client.get("/api/config").json()["defaults"]
    assert j["sl_unit"] == "pct" and j["tp_unit"] == "pct" and j["atr_tf"] == "15m" and j["atr_period"] == 14
    a = post(client)
    b = post(client, sl_unit="pct", tp_unit="pct", atr_tf="1h", atr_period=5)                      # единицы — проценты: ATR ни на что не влияет
    key = lambda r: [(t["entry"], t["sl"], t["tps"], t["exit"], t["reason"]) for t in r["trades"]]
    assert key(a) == key(b) and all("atr" not in t for t in a["trades"])


def test_distances_in_the_response_are_numbers_of_atr(client):
    j = post(client, sl_unit="atr", sl_pct=3.0, tp_unit="atr", tps=[{"pct": 5.0, "share": 100}], atr_tf="5m", atr_period=14)
    assert j["trades"] and j["params"]["sl_unit"] == "atr"
    for t in j["trades"]:
        d = 1 if t["side"] == "long" else -1
        assert t["atr"] > 0
        assert d * (t["entry"] - t["sl"]) == pytest.approx(3 * t["atr"], rel=1e-9)
        assert d * (t["tps"][0] - t["entry"]) == pytest.approx(5 * t["atr"], rel=1e-9)


def test_stop_in_atr_and_takes_in_percent_can_be_mixed(client):
    j = post(client, sl_unit="atr", sl_pct=2.0, tp_unit="pct", tps=[{"pct": 1.0, "share": 100}], atr_tf="15m", atr_period=10)
    for t in j["trades"]:
        d = 1 if t["side"] == "long" else -1
        assert d * (t["entry"] - t["sl"]) == pytest.approx(2 * t["atr"], rel=1e-9)
        assert d * (t["tps"][0] - t["entry"]) == pytest.approx(t["entry"] * 0.01, rel=1e-9)


def test_atr_changes_the_result_and_the_timeframe_matters(client):
    pct = post(client, sl_pct=1.0)
    small = post(client, sl_unit="atr", sl_pct=1.0, atr_tf="5m", atr_period=2)
    big = post(client, sl_unit="atr", sl_pct=1.0, atr_tf="1h", atr_period=2)                       # в тестовых данных всего ~19 часов: длинный период на 1h не прогреется
    dist = lambda r: [abs(t["entry"] - t["sl"]) / t["entry"] for t in r["trades"]]
    assert small["trades"] and big["trades"]
    assert dist(small) != dist(pct) and dist(small) != dist(big)
    assert max(dist(big)) > max(dist(small))                                                      # на крупном таймфрейме размах свечи больше


def test_signals_before_the_atr_warms_up_are_skipped_and_explained(client):
    j = post(client, sl_unit="atr", sl_pct=2.0, atr_tf="4h", atr_period=200)                      # 200 четырёхчасовых свечей в тестовых данных нет
    assert j["trades"] == []
    assert any("ATR недоступен" in (s.get("reason") or "") for s in j["signals"])


def test_no_liquidation_warning_for_a_stop_in_atr(client):
    pct = post(client, sl_pct=50.0, leverage=10)
    atr = post(client, sl_unit="atr", sl_pct=50.0, atr_tf="5m", leverage=10)
    assert any("за ценой ликвидации" in w for w in pct["warnings"]) and not any("за ценой ликвидации" in w for w in atr["warnings"])


@pytest.mark.parametrize("bad", [{"sl_unit": "ticks"}, {"tp_unit": "x"}, {"atr_tf": "3m"}, {"atr_period": 0}, {"atr_period": 201}, {"atr_period": 1.5}])
def test_invalid_atr_settings_are_rejected(client, bad):
    assert client.post("/api/backtest", json={"top_enabled": False, **bad}).status_code == 422


def test_results_come_out_the_same_from_the_cache(client):
    kw = dict(sl_unit="atr", sl_pct=2.0, tp_unit="atr", tps=[{"pct": 3.0, "share": 100}], atr_tf="5m", atr_period=14)
    first, second = post(client, **kw), post(client, **kw)
    assert [(t["entry"], t["sl"], t["exit"], t["atr"]) for t in first["trades"]] == [(t["entry"], t["sl"], t["exit"], t["atr"]) for t in second["trades"]]


def test_atr_now_is_the_atr_on_the_last_minute_for_the_bot_and_absent_in_percent_mode(client):
    from app.core.atr import build_atr
    store = client.app.state.store
    j = post(client, sl_unit="atr", sl_pct=2.0, atr_tf="5m", atr_period=14)
    candles = store.candles(j["params"]["symbol"])
    now = j["atr_now"]
    assert now["ts"] == candles[-1][0] + 60_000 and now["tf"] == "5m" and now["period"] == 14 and now["value"] > 0
    assert now["value"] == pytest.approx(build_atr(candles, "5m", 14)(now["ts"]))                       # то же ATR, что у независимого расчёта по тем же свечам
    assert post(client, sl_pct=2.0)["atr_now"] is None
    assert post(client, sl_unit="atr", sl_pct=2.0, atr_tf="4h", atr_period=200)["atr_now"] is None      # не прогрет — значения нет, а не 0
