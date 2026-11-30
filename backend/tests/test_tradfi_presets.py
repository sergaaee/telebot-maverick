"""Режим TradFi: библиотека наборов tradfi_smart на сервере (папка presets/<инструмент>/*.json)."""
import json

import pytest

from app.tradfi import presets as P
from test_tradfi_api import make_client


def preset(name, saved="2026-11-27T07:20:48+00:00", source="average", total=None, **extra):
    return {"name": name, "savedAt": saved, "description": ["Сигнал 1: 3 % > 2", "Депозит 1000 $"], "settings": {"signals": [], "trade": {"fee": "0.018"}, "source": source},
            "results": {"from": "2026-04-01T01:30:00.000Z", "to": "2026-11-27T07:03:00.000Z", "total": total or {"totalReturn": 850.7, "trades": 240, "finalEquity": 9507.4, "sharpe": 4.46, "ignored": 1}}, **extra}


def write(root, instrument, file, data):
    folder = root / instrument
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{file}.json").write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture()
def root(tmp_path):
    r = tmp_path / "presets"
    write(r, "gold", "1.5-3 лонг без EMA", preset("старое имя внутри файла"))
    write(r, "gold", "gold_3700apy_noema", preset("x", saved="2026-11-28T10:00:00+00:00", source="snapshot"))
    write(r, "gold", "выходы лонг", {"name": "выходы лонг", "exits": {}})                  # нет settings — не набор
    write(r, "gold", "битый", "{не json")
    write(r, "sp500", "sp", preset("sp"))
    return r


def test_list_has_only_real_presets_newest_first_with_saved_results(root):
    found = P.list_presets(root, "gold")
    assert [p["file"] for p in found] == ["gold_3700apy_noema", "1.5-3 лонг без EMA"]
    first = found[1]
    assert first["name"] == "1.5-3 лонг без EMA" and first["source"] == "average" and first["description"] == ["Сигнал 1: 3 % > 2", "Депозит 1000 $"]       # имя — по файлу
    assert first["results"] == {"totalReturn": 850.7, "finalEquity": 9507.4, "trades": 240, "winRate": None, "sharpe": 4.46, "profitFactor": None, "maxDrawdown": None, "liquidations": None}
    assert first["from"].startswith("2026-04-01") and P.list_presets(root, "silver") == [] and P.list_presets(root, "../sp500") == []


def test_read_returns_the_file_and_refuses_to_leave_the_folder(root):
    assert P.read_preset(root, "gold", "1.5-3 лонг без EMA")["settings"]["trade"]["fee"] == "0.018"
    assert P.read_preset(root, "gold", "выходы лонг") is None and P.read_preset(root, "gold", "битый") is None and P.read_preset(root, "gold", "нет такого") is None
    for bad in ("../sp500/sp", "..", ".hidden", "a/b", "a\\b", ""):
        assert P.read_preset(root, "gold", bad) is None, bad
    assert P.read_preset(root, "../presets", "x") is None and P.read_preset(root, "GOLD", "x") is None


def test_api_lists_and_serves_presets(tmp_path, monkeypatch):
    root = tmp_path / "presets"
    write(root, "gold", "набор 1", preset("x"))
    monkeypatch.setenv("TRADFI_PRESETS", str(root))
    c = make_client(tmp_path, monkeypatch)
    r = c.get("/api/tradfi/presets", params={"instrument": "gold"}).json()
    assert r["exists"] is True and r["dir"] == str(root) and [p["file"] for p in r["presets"]] == ["набор 1"]
    got = c.get("/api/tradfi/presets/gold/набор 1")
    assert got.status_code == 200 and got.json()["settings"]["source"] == "average" and got.json()["name"] == "набор 1"
    assert c.get("/api/tradfi/presets/gold/nope").status_code == 404
    assert c.get("/api/tradfi/presets/gold/..%2Fsp500%2Fsp").status_code == 404
    empty = c.get("/api/tradfi/presets", params={"instrument": "silver"}).json()
    assert empty == {"dir": str(root), "exists": False, "presets": []}


def test_default_folder_is_data_presets(tmp_path, monkeypatch):
    monkeypatch.delenv("TRADFI_PRESETS", raising=False)
    from app import config
    assert config.load_settings().tradfi_presets == (config.BACKEND_DIR / ".." / "data" / "presets").resolve()
