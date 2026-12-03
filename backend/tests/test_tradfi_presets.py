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


# ---------- наборы, сохранённые с сайта ----------
def made(**kw):
    """Набор, как его собирает страница (paramsToPreset)."""
    return {"name": "x", "settings": {"signals": [{"color": "up", "on": True, "conditions": []}], "trade": {"fee": "0.018", "deposit": "1000", "share": "10", "leverage": "10"}, "source": "average"}, **kw}


def test_a_preset_saved_from_the_site_lands_in_the_library_in_tradfi_smart_format(root):
    assert P.save_preset(root, "gold", "мой набор 1%", made(), owner=7) == "мой набор 1%"
    saved = json.loads((root / "gold" / "мой набор 1%.json").read_text(encoding="utf-8"))
    assert saved["settings"]["trade"]["share"] == "10" and saved["name"] == "мой набор 1%" and saved["maverick_owner"] == 7 and saved["savedAt"]
    mine = [p for p in P.list_presets(root, "gold", owner=7) if p["file"] == "мой набор 1%"][0]
    assert mine["own"] is True and mine["source"] == "average"
    assert P.read_preset(root, "gold", "мой набор 1%", owner=7)["settings"]["signals"] and "maverick_owner" not in P.read_preset(root, "gold", "мой набор 1%", owner=7)


def test_a_saved_preset_is_private_to_its_owner_and_tradfi_smart_ones_stay_shared(root):
    P.save_preset(root, "gold", "личный", made(), owner=7)
    assert "личный" in [p["file"] for p in P.list_presets(root, "gold", owner=7)]
    assert "личный" not in [p["file"] for p in P.list_presets(root, "gold", owner=8)] and "личный" not in [p["file"] for p in P.list_presets(root, "gold")]
    assert P.read_preset(root, "gold", "личный", owner=8) is None
    assert {"gold_3700apy_noema", "1.5-3 лонг без EMA"} <= {p["file"] for p in P.list_presets(root, "gold", owner=8)}
    assert all(p["own"] is False for p in P.list_presets(root, "gold", owner=8))


def test_names_are_protected_from_overwriting_and_path_tricks(root):
    P.save_preset(root, "gold", "мой", made(), owner=7)
    with pytest.raises(P.PresetError) as e:
        P.save_preset(root, "gold", "мой", made(), owner=7)
    assert e.value.status == 409 and "уже есть" in str(e.value)
    P.save_preset(root, "gold", "мой", made(name="новее"), owner=7, overwrite=True)
    with pytest.raises(P.PresetError) as e:
        P.save_preset(root, "gold", "мой", made(), owner=8, overwrite=True)                       # чужой набор заменить нельзя даже с overwrite
    assert e.value.status == 409
    with pytest.raises(P.PresetError) as e:
        P.save_preset(root, "gold", "gold_3700apy_noema", made(), owner=7, overwrite=True)        # набор tradfi_smart с сайта не заменяется
    assert e.value.status == 409 and "tradfi_smart" in str(e.value)
    for bad in ("../evil", "a/b", ".скрытый", "", "x" * 121, "a\\b"):
        with pytest.raises(P.PresetError):
            P.save_preset(root, "gold", bad, made(), owner=7)
    with pytest.raises(P.PresetError):
        P.save_preset(root, "../gold", "ok", made(), owner=7)
    for broken in ({}, {"settings": {}}, {"settings": {"signals": [], "trade": "x"}}, {"settings": {"signals": "x", "trade": {}}}):
        with pytest.raises(P.PresetError):
            P.save_preset(root, "gold", "ok", broken, owner=7)
    assert not any(p.name.startswith(".save-") for p in (root / "gold").iterdir())                # временные файлы не остаются


def test_only_the_owner_deletes_a_saved_preset(root):
    P.save_preset(root, "gold", "удали меня", made(), owner=7)
    for owner, status in ((8, 403), (None, 403)):
        with pytest.raises(P.PresetError) as e:
            P.delete_preset(root, "gold", "удали меня", owner)
        assert e.value.status == status
    with pytest.raises(P.PresetError) as e:
        P.delete_preset(root, "gold", "gold_3700apy_noema", 7)                                    # из tradfi_smart — нельзя
    assert e.value.status == 403 and (root / "gold" / "gold_3700apy_noema.json").exists()
    with pytest.raises(P.PresetError) as e:
        P.delete_preset(root, "gold", "нет такого", 7)
    assert e.value.status == 404
    P.delete_preset(root, "gold", "удали меня", 7)
    assert not (root / "gold" / "удали меня.json").exists()


def test_a_folder_the_server_cannot_write_to_is_explained(tmp_path):
    blocked = tmp_path / "ro"
    blocked.write_text("файл вместо папки")
    with pytest.raises(P.PresetError) as e:
        P.save_preset(blocked, "gold", "x", made(), owner=1)
    assert e.value.status == 500 and "TRADFI_PRESETS" in str(e.value)


def test_api_saves_lists_applies_and_deletes_a_preset(tmp_path, monkeypatch):
    root = tmp_path / "presets"
    monkeypatch.setenv("TRADFI_PRESETS", str(root))
    c = make_client(tmp_path, monkeypatch)
    r = c.post("/api/tradfi/presets/gold", json={"name": "из браузера", "preset": made()})
    assert r.status_code == 200 and r.json()["file"] == "из браузера" and (root / "gold" / "из браузера.json").is_file()
    listed = c.get("/api/tradfi/presets", params={"instrument": "gold"}).json()
    assert [(p["file"], p["own"]) for p in listed["presets"]] == [("из браузера", True)]
    assert c.get("/api/tradfi/presets/gold/из браузера").json()["settings"]["trade"]["leverage"] == "10"
    again = c.post("/api/tradfi/presets/gold", json={"name": "из браузера", "preset": made()})
    assert again.status_code == 409 and "уже есть" in again.json()["detail"]
    assert c.post("/api/tradfi/presets/gold", json={"name": "из браузера", "preset": made(), "overwrite": True}).status_code == 200
    assert c.post("/api/tradfi/presets/nope", json={"name": "x", "preset": made()}).status_code == 422
    assert c.post("/api/tradfi/presets/gold", json={"name": "../x", "preset": made()}).status_code == 422
    deleted = c.delete("/api/tradfi/presets/gold/из браузера")
    assert deleted.status_code == 200 and deleted.json()["presets"] == [] and not (root / "gold" / "из браузера.json").exists()
    assert c.delete("/api/tradfi/presets/gold/из браузера").status_code == 404
