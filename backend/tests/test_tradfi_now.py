"""Режим TradFi: «сейчас» — последний минутный стакан и ожидаемое к следующему отчёту (как в шапке дашборда tradfi_smart)."""
import pytest

from app.tradfi import bookmath as B
from app.tradfi import engine as E
from app.tradfi import now as N
from app.tradfi.store import TradfiStore
from test_tradfi_sync import NAME, START, Harness, norm, rows_of
from tradfi_scenarios import DEPTHS as LABELS, TREND_META

DEPTHS = [1.5, 3, 5, 8]


def scanner(signals=None, **trade):
    saved = {"signals": signals or [{"color": "up", "on": True, "conditions": [{"depth": "1.5", "op": ">", "value": "0"}]},
                                    {"color": "down", "on": True, "conditions": [{"depth": "1.5", "op": "<", "value": "0"}]}],
             "trade": trade}
    return E.Scanner(E.normalize_strategy(saved, "average"), LABELS, TREND_META, E.trade_rules(25))


def world(tmp_path, until):
    h = Harness(tmp_path, until)
    return h, TradfiStore(h.path)


def test_latest_is_the_last_minute_row_with_its_reliability(tmp_path):
    until = START + 3600 + 600
    h, store = world(tmp_path, until)
    r = N.now_values(store, NAME, "average", DEPTHS, now=until + 20)
    last = rows_of(h, "1m")[-1]
    assert r["latest"]["at"] == int(last["snapshot_ts"] * 1000) and r["latest"]["ratios"] == [d[3] for d in last["depths"]] and r["latest"]["ok"] == [True] * 4
    # у неполной минуты (стакан обрезан) глубина без покрытия помечается ненадёжной
    import sqlite3
    con = sqlite3.connect(str(h.path))
    con.execute("UPDATE book_depth SET covered = 0 WHERE depth = 8 AND book_id = (SELECT id FROM book WHERE kind = '1m' ORDER BY snapshot_ts DESC LIMIT 1)")
    con.commit()
    con.close()
    assert N.now_values(store, NAME, "average", DEPTHS, now=until + 20)["latest"]["ok"] == [True, True, True, False]


def test_preview_is_the_average_of_the_minutes_of_the_forming_half_hour(tmp_path):
    until = START + 3600 + 600                          # 10 минут идёт получасовка, которая закончится в START + 5400
    h, store = world(tmp_path, until)
    r = N.now_values(store, NAME, "average", DEPTHS, now=until + 20)
    p = r["preview"]
    end = START + 5400
    window = rows_of(h, "1m", after=end - 1800, until=end)
    want = B.average(end, window)
    assert p["time"] == end * 1000 and p["minutes"] == len(window) and 9 <= len(window) <= 11 and p["averaged"] is True
    assert p["ratios"] == [d[3] for d in want["depths"]] and p["ok"] == [True] * 4 and p["pending"] == []


def test_preview_of_snapshot_source_is_the_last_snapshot_and_has_no_coverage(tmp_path):
    until = START + 3600 + 600
    h, store = world(tmp_path, until)
    r = N.now_values(store, NAME, "snapshot", DEPTHS, now=until + 20)
    last = rows_of(h, "1m")[-1]
    assert r["preview"]["ratios"] == [d[3] for d in last["depths"]] and r["preview"]["averaged"] is False and r["preview"]["ok"] == [True] * 4


def test_no_preview_when_the_row_is_already_there_or_the_minute_book_is_stale(tmp_path):
    until = START + 3600 + 600
    h, store = world(tmp_path, until)
    assert N.now_values(store, NAME, "average", DEPTHS, now=until + 20 + N.FRESH + 1)["preview"] is None               # стакан старше FRESH
    assert N.now_values(store, NAME, "average", DEPTHS, now=until + 20 + N.FRESH + 1)["latest"] is not None
    h.tick(START + 5400 + 200)                                                                                          # получасовка закончилась, строка записана
    r = N.now_values(store, NAME, "average", DEPTHS, now=START + 5400 + 150)
    assert r["preview"] is not None and r["preview"]["time"] == (START + 7200) * 1000                                    # идущая теперь — следующая
    done = TradfiStore(h.path)
    assert N.now_values(done, NAME, "average", DEPTHS, now=h.fake.now)["preview"]["time"] == (START + 7200) * 1000


def test_pending_shows_what_the_rules_would_do_with_the_expected_values(tmp_path):
    until = START + 3600 + 600
    h, store = world(tmp_path, until)
    r = N.now_values(store, NAME, "average", DEPTHS, scanner(), now=until + 20)
    assert [(x["color"], x["entry"], x["text"]) for x in r["preview"]["pending"]] == [("up", True, "будет вход")]           # правило «1.5 % > 0» выполнено всегда, а «< 0» никогда
    assert r["preview"]["pending"][0]["rules"] == ["1.5 % > 0"] and r["preview"]["pending"][0]["side"] == "long"
    r = N.now_values(store, NAME, "average", DEPTHS, scanner(streakUp="3"), now=until + 20)
    assert r["preview"]["pending"][0]["text"] == "без входа: 1-й отчёт подряд, нужно 3" and r["preview"]["pending"][0]["entry"] is False
    trend = {"trend": {"long": {"direction": "above", "periods": [10], "frames": ["1h"]}}}
    sc = E.Scanner(E.normalize_strategy({"signals": [{"color": "up", "on": True, "conditions": [{"depth": "1.5", "op": ">", "value": "0"}]}], "trade": {}, **trend}, "average"), LABELS, TREND_META, E.trade_rules(25))
    r = N.now_values(store, NAME, "average", DEPTHS, sc, now=until + 20)
    assert r["preview"]["pending"][0]["text"] == "отсеет фильтр тренда" and r["preview"]["pending"][0]["trend"] is True            # у EMA 10 на 1 часе в базе нет истории
    r = N.now_values(store, NAME, "average", DEPTHS, scanner(signals=[{"color": "up", "on": True, "conditions": [{"depth": "1.5", "op": ">", "value": "99"}]}]), now=until + 20)
    assert r["preview"]["pending"] == []


def test_the_series_continues_from_the_last_real_report_and_the_weekend_is_called_out(tmp_path, monkeypatch):
    until = START + 3600 + 600
    h, store = world(tmp_path, until)
    sc = scanner(streakUp="2")
    book, _ = store.book(NAME, "average")
    for s in book:
        sc.next(s)                                                                                                       # правило «1.5 % > 0» срабатывает на каждом отчёте: серия уже набрана
    r = N.now_values(store, NAME, "average", DEPTHS, sc, now=until + 20)
    assert r["preview"]["pending"][0]["entry"] is True and r["preview"]["pending"][0]["length"] >= 2
    monkeypatch.setattr(N, "is_weekend", lambda t: True)
    r = N.now_values(store, NAME, "average", DEPTHS, sc, weekend_no_entry=True, now=until + 20)
    assert r["preview"]["pending"][0]["text"] == "вход придётся на выходные, позиция не откроется"


def test_nothing_to_show_without_minute_rows(tmp_path):
    h, store = world(tmp_path, START + 3600)
    import sqlite3
    con = sqlite3.connect(str(h.path))
    con.execute("DELETE FROM book_depth WHERE book_id IN (SELECT id FROM book WHERE kind = '1m')")
    con.execute("DELETE FROM book WHERE kind = '1m'")
    con.commit()
    con.close()
    assert N.now_values(store, NAME, "average", DEPTHS, now=START + 3700) == {"latest": None, "preview": None}


def test_l4_source_uses_the_l4_minutes_and_book(tmp_path):
    until = START + 1200
    h = Harness(tmp_path, until, l4_until=START + 1500)
    store = TradfiStore(h.path)
    r = N.now_values(store, NAME, "l4", DEPTHS, now=START + 1530)
    last = rows_of(h, "l4_1m")[-1]
    assert r["latest"]["at"] == int(last["snapshot_ts"] * 1000) and r["latest"]["ratios"] == [d[3] for d in last["depths"][:4]] and r["preview"]["time"] == (START + 1800) * 1000
    assert r["preview"]["averaged"] is True and r["preview"]["minutes"] == 25


def test_backtest_response_carries_the_now_block(tmp_path, monkeypatch):
    from test_tradfi_api import make_client, post
    c = make_client(tmp_path, monkeypatch)
    s, r = post(c)
    assert s == 200 and r["tradfi"]["now"] == {"latest": None, "preview": None}                                          # в базе API-тестов нет минутных строк
    s, r = post(c, date_to="2026-01-05")
    assert s == 200 and r["tradfi"]["now"] is None                                                                       # период закончился раньше данных: «сейчас» не показывается


def test_reliability_of_an_incomplete_snapshot():
    from app.tradfi.store import reliability
    cut = [(10, 10, 1.0, None), (20, 20, 1.0, None), (20, 20, 1.0, None), (30, 30, 1.0, None)]       # на 3 % объём такой же, как на 5 %
    assert reliability(cut, 0, 0) == [True, False, True, False] and reliability(cut, 1, 0) == [True] * 4 and reliability(cut, 1, 1) == [False] * 4
    assert reliability([(1, 1, 1.0, 1), (1, 1, 1.0, 0.97)], 1, 0) == [True, False] and reliability([None, (1, 1, 1.0, 1)], 1, 0) == [False, True]
