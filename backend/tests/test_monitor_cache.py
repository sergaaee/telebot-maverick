"""Память расчётов стратегий (monitor.cached_result): пока файлы отчётов и свечей не менялись, расчёт не повторяется, а когда изменились — считается заново;
одинаковый расчёт, запрошенный одновременно, выполняется один раз."""
import threading
import time

import pytest

from app import monitor


class Store:
    def __init__(self, stamp=1):
        self.value = stamp

    def stamp(self):
        return self.value


class NoStamp:
    """Хранилище без отметки данных: действует только TTL."""


@pytest.fixture
def calls(monkeypatch):
    monitor._cache.clear()
    n = {"runs": 0, "delay": 0.0}

    def fake(store, defaults, params, available_fn=None):
        n["runs"] += 1
        time.sleep(n["delay"])
        return {"run": n["runs"], "params": params}

    monkeypatch.setattr(monitor, "run_backtest", fake)
    monkeypatch.setattr(monitor, "BacktestParams", lambda **kw: kw)
    clock = {"t": 1000.0}
    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock["t"])
    n["clock"] = clock
    yield n
    monitor._cache.clear()


def test_within_ttl_the_result_is_reused(calls):
    store = Store()
    first = monitor.cached_result(store, {}, {"symbol": "BTC"})
    calls["clock"]["t"] += monitor.TTL - 1
    assert monitor.cached_result(store, {}, {"symbol": "BTC"}) is first
    assert calls["runs"] == 1


def test_after_ttl_the_result_is_still_reused_while_the_files_did_not_change(calls):
    store = Store()
    first = monitor.cached_result(store, {}, {"symbol": "BTC"})
    for _ in range(5):                                               # опрос раз в 30 с, как у страницы мониторинга
        calls["clock"]["t"] += 30
        assert monitor.cached_result(store, {}, {"symbol": "BTC"}) is first
    assert calls["runs"] == 1


def test_changed_files_mean_a_new_calculation(calls):
    store = Store()
    monitor.cached_result(store, {}, {"symbol": "BTC"})
    calls["clock"]["t"] += monitor.TTL + 1
    store.value = 2                                                  # докачаны свечи или пришёл отчёт
    second = monitor.cached_result(store, {}, {"symbol": "BTC"})
    assert second["run"] == 2
    calls["clock"]["t"] += 30
    assert monitor.cached_result(store, {}, {"symbol": "BTC"}) is second          # и новый расчёт снова помнится
    assert calls["runs"] == 2


def test_changed_files_inside_ttl_are_not_seen_until_it_ends(calls):
    """Как и раньше: меньше TTL секунд расчёт отдаётся безусловно."""
    store = Store()
    monitor.cached_result(store, {}, {"symbol": "BTC"})
    store.value = 2
    calls["clock"]["t"] += 5
    monitor.cached_result(store, {}, {"symbol": "BTC"})
    assert calls["runs"] == 1


def test_a_result_is_not_kept_longer_than_max_age_even_when_the_files_did_not_change(calls):
    store = Store()
    monitor.cached_result(store, {}, {"symbol": "BTC"})
    calls["clock"]["t"] += monitor.MAX_AGE + 1
    assert monitor.cached_result(store, {}, {"symbol": "BTC"})["run"] == 2


def test_other_params_are_calculated_separately(calls):
    store = Store()
    a = monitor.cached_result(store, {}, {"symbol": "BTC"})
    b = monitor.cached_result(store, {}, {"symbol": "ETH"})
    assert a is not b and calls["runs"] == 2


def test_a_store_without_a_stamp_keeps_only_the_short_ttl(calls):
    store = NoStamp()
    monitor.cached_result(store, {}, {"symbol": "BTC"})
    calls["clock"]["t"] += monitor.TTL + 1
    assert monitor.cached_result(store, {}, {"symbol": "BTC"})["run"] == 2


def test_two_requests_for_the_same_calculation_run_it_once(calls):
    calls["delay"] = 0.3
    store = Store()
    out = []

    def go():
        out.append(monitor.cached_result(store, {}, {"symbol": "BTC"}))

    threads = [threading.Thread(target=go) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls["runs"] == 1 and len(out) == 3 and all(x is out[0] for x in out)


def test_the_real_store_stamp_follows_the_files(tmp_path):
    import dataclasses

    from app.config import load_settings
    from app.data import DataStore

    st = DataStore(dataclasses.replace(load_settings(), cache_dir=tmp_path))
    (tmp_path / "binanceusdm_BTCUSDT_USDT_1m.csv").write_text("1,1,1,1,1\n")
    a = st.stamp()
    st._stamp = None
    (tmp_path / "binanceusdm_BTCUSDT_USDT_1m.csv").write_text("1,1,1,1,1\n2,1,1,1,1\n")
    assert st.stamp() != a
    st._stamp = None
    (tmp_path / "runcache").mkdir()
    (tmp_path / "runcache" / "x.pkl").write_bytes(b"1")
    b = st.stamp()
    st._stamp = None
    (tmp_path / "runcache" / "x.pkl").write_bytes(b"22")
    assert st.stamp() == b                                           # снимки расчёта отметку не меняют
