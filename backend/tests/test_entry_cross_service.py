"""Момент входа «вверх / вниз» через расчёт стратегии (service.run_backtest), ключ кеша и отказ в живых путях."""
import json

import pytest

from app import botconfigs, monitor, runcache, service
from app.config import load_settings
from app.core.entries import entries
from app.schemas import BacktestParams
from test_runcache import FakeStore, make

BASE = {"top_enabled": False, "side": "both", "sl_pct": 0.3, "tps": [{"pct": 0.3, "share": 100}], "local_min": 1.65, "scalp_min": 2.0, "short_local_max": 1.05, "short_scalp_max": 0.65, "confirm": 1}


def bt(tmp_path, monkeypatch, **kw):
    monkeypatch.setenv("RESULT_CACHE", "off")
    sigs, candles = make()
    return service.run_backtest(FakeStore(tmp_path, sigs, candles), load_settings().defaults, BacktestParams(**{**BASE, **kw}), now_ms=0), sigs


def stamps(res):
    return [(s["ts"], s["side"]) for s in res["signals"]]


def expected(sigs, cross, confirm=1):
    return [(ts, "long" if d == 1 else "short") for ts, d in entries(sigs, 1.65, 2.0, confirm, (1.05, 0.65), cross=cross)]


def test_level_is_the_default_and_changes_nothing(tmp_path, monkeypatch):
    base, sigs = bt(tmp_path, monkeypatch)
    lvl, _ = bt(tmp_path, monkeypatch, long_cross="level", short_cross="level", long_cross_metric="local")
    assert stamps(base) == stamps(lvl) == expected(sigs, None)
    assert json.dumps(base["trades"], sort_keys=True) == json.dumps(lvl["trades"], sort_keys=True)


@pytest.mark.parametrize("cross,kw", [
    ({1: ("scalp", "up")}, dict(long_cross="up")),
    ({1: ("scalp", "down")}, dict(long_cross="down")),
    ({1: ("local", "up"), -1: ("scalp", "up")}, dict(long_cross="up", long_cross_metric="local", short_cross="up")),
    ({-1: ("local", "down")}, dict(short_cross="down", short_cross_metric="local")),
])
def test_signals_follow_the_entry_generator(tmp_path, monkeypatch, cross, kw):
    res, sigs = bt(tmp_path, monkeypatch, **kw)
    assert stamps(res) == expected(sigs, cross) and stamps(res)
    assert len(stamps(res)) < len(expected(sigs, None))                                   # входов меньше, чем «по уровню»: один на пересечение, а не на каждый отчёт


def test_confirm_goes_into_the_series_before_the_cross(tmp_path, monkeypatch):
    res, sigs = bt(tmp_path, monkeypatch, long_cross="down", confirm=3)
    assert stamps(res) == expected(sigs, {1: ("scalp", "down")}, confirm=3)


def test_disabled_side_ignores_its_cross_setting(tmp_path, monkeypatch):
    a, _ = bt(tmp_path, monkeypatch, side="long")
    b, _ = bt(tmp_path, monkeypatch, side="long", short_cross="up", short_cross_metric="global")
    assert stamps(a) == stamps(b)


@pytest.mark.parametrize("kw,text", [
    (dict(long_cross="up", long_cross_metric="global"), "порог Global"),                   # порога Global нет
    (dict(short_cross="down", short_cross_metric="global"), "порог Global"),
    (dict(long_cross="up", long_cross_metric="local", only="scalp"), "Local"),             # «только Scalp»: Local не участвует
    (dict(long_cross="down", long_cross_metric="scalp", only="local"), "Scalp"),
])
def test_metric_without_threshold_is_refused(tmp_path, monkeypatch, kw, text):
    with pytest.raises(service.ParamError, match=text):
        bt(tmp_path, monkeypatch, **kw)


def test_cache_key_of_level_equals_the_old_key_and_cross_has_its_own():
    eff = {"symbol": "X", "confirm": 2, "side": "both"}
    old = runcache.make_key(eff, "s", None, "X")
    assert runcache.make_key({**eff, "long_cross": "level", "long_cross_metric": "local", "short_cross": "level", "short_cross_metric": "global"}, "s", None, "X") == old
    k_up = runcache.make_key({**eff, "long_cross": "up", "long_cross_metric": "scalp"}, "s", None, "X")
    assert k_up != old and k_up != runcache.make_key({**eff, "long_cross": "down", "long_cross_metric": "scalp"}, "s", None, "X")
    assert k_up != runcache.make_key({**eff, "long_cross": "up", "long_cross_metric": "local"}, "s", None, "X")
    assert runcache.make_key({**eff, "short_cross": "up"}, "s", None, "X") != k_up


def test_bot_configs_and_monitor_refuse_the_backtest_only_entry():
    d = load_settings().defaults
    for kw in ({"long_cross": "up"}, {"short_cross": "down"}):
        with pytest.raises(botconfigs.ConfigError, match="только в бэктесте"):
            botconfigs.validate({"symbol": d["symbol"], **kw}, d)
        with pytest.raises(service.ParamError, match="только в бэктесте"):
            monitor.cached_result(None, d, {**kw})
    params, _ = botconfigs.validate({"symbol": d["symbol"], "long_cross": "level", "short_cross": "level"}, d)
    assert params["long_cross"] == "level"
    assert not monitor.backtest_only_entry({}) and not monitor.backtest_only_entry({"long_cross": "level"}) and monitor.backtest_only_entry({"short_cross": "up"})
