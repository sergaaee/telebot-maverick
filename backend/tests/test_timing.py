"""Журнал медленного: счётчики, порог, запись в журнал сервера и ручка /api/timings."""
import logging
import time

import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.main import create_app
from app.timing import Timings, route_name
from test_tradfi_api import make_client


def test_counters_and_the_slow_list(monkeypatch, caplog):
    monkeypatch.setenv("SLOW_LOG_SEC", "0.05")
    t = Timings()
    with caplog.at_level(logging.WARNING, logger="slow"):
        t.record("быстро", 0.01)
        t.record("медленно", 0.2, config="золото")
        with t.measure("измерено"):
            time.sleep(0.06)
    snap = t.snapshot()
    names = {x["name"]: x for x in snap["stats"]}
    assert names["быстро"]["count"] == 1 and names["медленно"]["max"] == 0.2 and names["измерено"]["total"] >= 0.05
    assert [x["name"] for x in snap["slow"]] == ["измерено", "медленно"] and snap["slow"][1]["info"] == {"config": "золото"}
    assert any("медленно: медленно — 0.20 с config=золото" in r.getMessage() for r in caplog.records) and not any("быстро —" in r.getMessage() for r in caplog.records)
    assert snap["stats"][0]["name"] == "медленно"                                     # по убыванию суммарного времени
    t.reset()
    assert t.snapshot()["stats"] == [] and t.snapshot()["slow"] == []


def test_the_threshold_can_be_turned_off_and_a_bad_value_falls_back(monkeypatch):
    from app.timing import threshold
    monkeypatch.setenv("SLOW_LOG_SEC", "0")
    t = Timings()
    t.record("x", 99)
    assert t.snapshot()["slow"] == [] and threshold() == 0
    monkeypatch.setenv("SLOW_LOG_SEC", "не число")
    assert threshold() == 1.0


def test_route_names_use_the_address_template_not_the_numbers():
    assert route_name({"method": "GET", "path": "/api/monitor/configs/17"}) == "GET /api/monitor/configs/{n}"


def test_every_request_is_counted_and_the_admin_reads_the_timings(tmp_path, monkeypatch):
    from app import timing
    c = make_client(tmp_path, monkeypatch)
    timing.timings.reset()
    assert c.get("/api/health").status_code == 200
    assert c.get("/api/health").status_code == 200
    data = c.get("/api/timings").json()
    row = next(x for x in data["stats"] if x["name"] == "GET /api/health")
    assert row["count"] == 2 and data["threshold"] == 1.0
    again = c.get("/api/timings", params={"reset": "true"}).json()
    assert any(x["name"] == "GET /api/timings" for x in again["stats"])
    assert all(x["name"] != "GET /api/health" for x in c.get("/api/timings").json()["stats"])
