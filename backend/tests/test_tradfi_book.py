"""Режим TradFi: строки стакана, которые дописывает сервер (app/tradfi/bookmath.py), совпадают со строками tradfi_smart.

Эталон tests/tradfi_ref/book_golden.json.gz получен прогоном синтетических снимков через настоящий код tradfi_smart (download/minute_book.py make_row,
download/average_30m.py, dashboard/live.py snapshot_rows, download/l4_book.py make_row): в нём входы и то, что получилось в CSV."""
import gzip
import json
from datetime import datetime
from pathlib import Path

import pytest

from app.tradfi import bookmath as B

GOLDEN = json.loads(gzip.open(Path(__file__).parent / "tradfi_ref" / "book_golden.json.gz", "rt", encoding="utf-8").read())


def epoch(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def num(text):
    return None if text in ("", None) else float(text)


def assert_row(mine, csv_row, depths):
    """Строка bookmath против строки CSV tradfi_smart: время, mid, флаги и четыре числа на каждой глубине."""
    assert mine["ts"] == int(round(epoch(csv_row["time_utc"]))) and mine["snapshot_ts"] == pytest.approx(epoch(csv_row["snapshot_utc"]), abs=1e-6)
    assert mine["gap_sec"] == num(csv_row["gap_sec"]) and mine["mid"] == num(csv_row["mid"])
    assert mine["complete"] == num(csv_row["complete"]) and mine["crossed"] == num(csv_row["crossed"])
    for key in ("orders", "reach_bid_pct", "reach_ask_pct"):
        assert mine[key] == num(csv_row.get(key)), key
    assert [d[0] for d in mine["depths"]] == [float(p) for p in depths]
    for (p, bids, asks, ratio, covered), want in zip(mine["depths"], depths):
        label = f"{want:g}"
        assert (bids, asks, ratio, covered) == (num(csv_row[f"bids_{label}pct_usd"]), num(csv_row[f"asks_{label}pct_usd"]), num(csv_row[f"ratio_{label}pct"]),
                                                 num(csv_row.get(f"covered_{label}pct"))), f"{csv_row['time_utc']} глубина {label}"


def minute_rows():
    return [B.minute_row(item, taken, GOLDEN["depths"]) for item, taken in zip(GOLDEN["items"], GOLDEN["taken"])]


def test_minute_rows_match_tradfi_smart_row_by_row():
    mine = minute_rows()
    assert len(mine) == len(GOLDEN["minute_rows"]) == 77
    for row, want in zip(mine, GOLDEN["minute_rows"]):
        assert_row(row, want, GOLDEN["depths"])
    # в эталоне есть и обрезанные стаканы (покрытие глубин неполное), и пересечённый — иначе сверка ничего не доказывала бы
    assert any(r["complete"] == 0 for r in mine) and any(r["crossed"] == 1 for r in mine) and any(r["complete"] == 1 for r in mine)
    assert any(d[4] == 0 for r in mine for d in r["depths"]) and all(r["ts"] % 60 == 0 and 0 <= r["ts"] - r["snapshot_ts"] < 60.0001 for r in mine)


def test_half_hour_averages_and_snapshots_match_tradfi_smart():
    rows = minute_rows()
    latest = rows[-1]["snapshot_ts"]
    averages = [B.average(end, window) for end, window in B.windows(rows) if end < latest]
    assert len(averages) == len(GOLDEN["averages"]) == 2
    for mine, want in zip(averages, GOLDEN["averages"]):
        assert_row(mine, want, GOLDEN["depths"])
    snaps = list(B.snapshot_rows(rows))
    assert len(snaps) == len(GOLDEN["snapshots"]) == 2
    for mine, want in zip(snaps, GOLDEN["snapshots"]):
        want = {**want, **{f"covered_{d:g}pct": "" for d in GOLDEN["depths"]}}          # в файле снимков покрытия глубин нет
        assert_row(mine, want, GOLDEN["depths"])
    assert any(sum(1 for _ in w) < 30 for _, w in B.windows(rows)) and snaps[0]["depths"][0][4] is None


def test_l4_rows_match_tradfi_smart():
    for case in GOLDEN["l4"]:
        mine = B.l4_row(case["minute"], case["data"])
        assert_row(mine, case["row"], GOLDEN["l4_depths"])
    kinds = [B.l4_row(c["minute"], c["data"]) for c in GOLDEN["l4"]]
    assert any(r["crossed"] for r in kinds) and any(not r["complete"] for r in kinds) and any(r["complete"] for r in kinds)


def test_rows_without_one_side_are_dropped_and_windows_need_sorted_input():
    item = {"bids": [], "asks": [{"px": 1, "sz": 1}], "bid_levels": 0, "ask_levels": 1}
    assert B.minute_row(item, 100.0, [1.5]) is None and B.l4_row(60, {"bids": [], "asks": [{"price": 1, "size": 1}]}) is None
    rows = minute_rows()
    with pytest.raises(ValueError, match="не отсортированы"):
        list(B.windows(rows[40:] + rows[:10]))
    assert list(B.windows([])) == [] and list(B.snapshot_rows([])) == []
    # окно, которое не дошло до своей границы, не отдаётся
    assert [e for e, _ in B.windows(rows[:10])] == []
