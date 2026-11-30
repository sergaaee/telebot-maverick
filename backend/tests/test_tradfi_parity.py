"""Режим TradFi: скрипт сверки с результатами наборов tradfi_smart (tools/tradfi_parity.py) на синтетической базе.
Итоги «из набора» получены JS-эталоном на тех же данных, что читает Python (через TradfiStore), поэтому совпадение доказывает и сам скрипт, и движок."""
import json
import sqlite3
from datetime import datetime, timezone

import pytest

from app.tradfi.store import TradfiStore
from test_tradfi_engine import NODE, run_js
from tools import tradfi_parity as P
from tradfi_fixture import add_book, add_instrument, connect
from tradfi_scenarios import DEPTHS, MAX_LEVERAGE, make_scenario

pytestmark = pytest.mark.skipif(NODE is None, reason="нет Node.js для запуска JS-эталона")
NAME = "gold"


def build_db(path, sc):
    con = connect(path)
    add_instrument(con, NAME, "xyz:GOLD", MAX_LEVERAGE)
    m = sc["minutes"]
    con.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?,?,?,?)", [(NAME, "1m", m.start[i], m.end[i], m.o[i], m.h[i], m.l[i], m.c[i], 1.0, 1) for i in range(len(m))])
    add_book(con, NAME, "30m_avg", [{"ts": s.time, "depths": {float(d): (1.0, 1.0, r, 1 if ok else 0) for d, r, ok in zip(DEPTHS, s.ratios, s.ok)}} for s in sc["book"]])
    con.commit()
    con.close()


def iso(sec):
    return datetime.fromtimestamp(sec, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def make_preset(db, seed, folder):
    """Набор с настройками сценария и итогами, посчитанными JS-эталоном по данным из базы."""
    sc = make_scenario(seed)
    settings = {**sc["saved"], "source": "average", "trend": {"long": {"direction": "above", "periods": [], "frames": []}, "short": {"direction": "below", "periods": [], "frames": []}}}
    store = TradfiStore(db)
    snaps, meta = store.book(NAME, "average")
    minutes = store.minutes(NAME)
    js = run_js({"minutes": minutes, "book": snaps, "saved": settings, "probes": [], "fee": None})
    results = {"from": iso(js["from"]), "to": iso(minutes.end[-1])}
    for row in ("long", "short", "total"):
        s = js["rows"][row]["summary"]
        results[row] = {k: s[k] for k in P.FIELDS}
    path = folder / NAME / f"набор-{seed}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"name": f"набор {seed}", "settings": settings, "results": results}, ensure_ascii=False), encoding="utf-8")
    return path, results


@pytest.fixture()
def world(tmp_path):
    db = tmp_path / "marketdata.db"
    build_db(db, make_scenario(3))
    return db, tmp_path / "presets"


def test_saved_results_of_presets_are_reproduced(world, capsys):
    db, presets = world
    made = [make_preset(db, seed, presets) for seed in (3, 101, 7)]
    assert any(r["total"]["trades"] > 5 for _, r in made)
    code = P.main(["--presets", str(presets), "--db", str(db)])
    out = capsys.readouterr().out
    assert code == 0 and out.count("OK ") == 3 and "расхождений 0" in out


def test_a_changed_result_is_reported_with_the_field_and_a_failing_exit_code(world, capsys):
    db, presets = world
    path, results = make_preset(db, 3, presets)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["results"]["total"]["finalEquity"] += 5
    data["results"]["long"]["trades"] += 1
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    code = P.main(["--presets", str(presets), "--db", str(db)])
    out = capsys.readouterr().out
    assert code == 1 and "РАСХОЖДЕНИЕ" in out and "total.finalEquity" in out and "long.trades" in out and "расхождений 1" in out


def test_data_written_after_the_preset_was_saved_does_not_change_the_comparison(world, capsys):
    db, presets = world
    make_preset(db, 101, presets)
    sc = make_scenario(5)                                                                   # к базе дописывается ещё две недели других данных
    shift = TradfiStore(db).minutes(NAME).end[-1] + 60 - sc["minutes"].start[0]
    con = sqlite3.connect(str(db))
    m = sc["minutes"]
    con.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?,?)", [(NAME, "1m", m.start[i] + shift, m.end[i] + shift, m.o[i], m.h[i], m.l[i], m.c[i], 1.0, 1) for i in range(len(m))])
    con.commit()
    con.close()
    assert P.main(["--presets", str(presets), "--db", str(db)]) == 0
    assert "OK " in capsys.readouterr().out


def test_presets_without_results_and_missing_data_are_skipped(world, capsys, tmp_path):
    db, presets = world
    (presets / NAME).mkdir(parents=True)
    (presets / NAME / "выходы.json").write_text(json.dumps({"name": "только выходы", "exits": {}}), encoding="utf-8")
    (presets / NAME / "битый.json").write_text("{не json", encoding="utf-8")
    with pytest.raises(SystemExit, match="Нет наборов"):
        P.main(["--presets", str(presets), "--db", str(db)])
    make_preset(db, 3, presets)
    (presets / "nope").mkdir()
    (presets / "nope" / "x.json").write_text(json.dumps({"settings": {}, "results": {"long": {}}}), encoding="utf-8")
    assert P.main(["--presets", str(presets), "--db", str(db)]) == 0
    assert "ПРОПУЩЕН  nope/x.json" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="Нет базы"):
        P.main(["--presets", str(presets), "--db", str(tmp_path / "none.db")])


def test_number_parsing_of_saved_results():
    assert P.number("∞") == float("inf") and P.number(None) is None and P.number("1.5") == 1.5
    assert P.compare({"total": {"profitFactor": "∞", "sharpe": None, "trades": 3}}, {"long": {}, "short": {}, "total": {"profitFactor": float("inf"), "sharpe": None, "trades": 3}}, 1e-6) == []
