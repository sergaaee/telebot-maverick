"""Отчёт бота за период (app/report.py): тейк-профиты и ROI по инструментам."""
import pytest

from app import report
from app.service import ParamError

H = 3_600_000


def trade(reason="TP", exit_h=10, pnl_pct=2.0, notional=1000.0, margin=200.0, fills=None):
    return {"reason": reason, "exit_ts": exit_h * H, "pnl_pct": pnl_pct, "notional": notional, "margin": margin,
            "fills": fills if fills is not None else [{"ts": exit_h * H, "label": "TP1" if reason == "TP" else reason, "share": 1.0}]}


def row(trades, symbol="BTC/USDT:USDT", leverage=3.0):
    return {"symbol": symbol, "leverage": leverage, "trades": trades}


def fill(h, label):
    return {"ts": h * H, "label": label, "share": 0.5}


def test_takes_are_counted_per_fill_inside_the_period_and_roi_is_on_margin():
    rows = [row([
        trade(exit_h=10, pnl_pct=2.0, fills=[fill(9, "TP1"), fill(10, "TP2")]),            # 2 тейка, ROI 2 % × (1000 / 200) = +10 %
        trade("BE", exit_h=11, pnl_pct=1.0, fills=[fill(10.5, "TP1"), fill(11, "BE")]),     # тейк и безубыток: 1 тейк, ROI +5 %
        trade("SL", exit_h=12, pnl_pct=-3.0),                                              # стоп: ROI −15 %
        trade(exit_h=4, pnl_pct=50.0),                                                     # до периода — не входит ни в тейки, ни в ROI
        trade(exit_h=30, pnl_pct=50.0),                                                    # после конца периода
    ])]
    r = report.summarize(rows, 5 * H, 20 * H)
    assert r["total"] == {"takes": 3, "trades": 3, "wins": 2, "losses": 1, "roi": pytest.approx(0.0)}
    [btc] = r["items"]
    assert btc["asset"] == "BTC" and btc["takes"] == 3 and r["open_n"] == 0


def test_take_before_the_period_is_not_counted_but_the_closed_trade_is():
    r = report.summarize([row([trade(exit_h=8, fills=[fill(2, "TP1"), fill(8, "TP2")])])], 5 * H, 20 * H)
    assert r["total"]["takes"] == 1 and r["total"]["trades"] == 1 and r["total"]["roi"] == pytest.approx(10.0)


def test_open_positions_count_their_takes_but_stay_out_of_the_result():
    opened = trade("OPEN", exit_h=15, pnl_pct=-4.0, fills=[fill(7, "TP1"), fill(15, "OPEN")])
    r = report.summarize([row([opened])], 5 * H, 20 * H)
    assert r["total"] == {"takes": 1, "trades": 0, "wins": 0, "losses": 0, "roi": 0.0} and r["open_n"] == 1 and r["open_roi"] == pytest.approx(-20.0)
    quiet = report.summarize([row([trade("OPEN", exit_h=15, fills=[fill(15, "OPEN")])])], 5 * H, 20 * H)
    assert quiet["items"] == [] and quiet["open_n"] == 1                                   # без тейков и закрытий инструмент в список не попадает


def test_instruments_are_separate_sorted_by_roi_and_add_up_to_the_total():
    rows = [row([trade(exit_h=8, pnl_pct=-1.0)]), row([trade(exit_h=9, pnl_pct=4.0)], "tradfi:gold"),
            row([trade(exit_h=9, pnl_pct=1.0)], "ETH/USDT:USDT"), row([trade(exit_h=10, pnl_pct=1.0)], "ETH/USDT:USDT")]
    r = report.summarize(rows, 0, 20 * H)
    assert [e["asset"] for e in r["items"]] == ["GOLD", "ETH", "BTC"]
    assert r["items"][1]["trades"] == 2 and r["items"][1]["roi"] == pytest.approx(10.0)
    assert r["total"]["roi"] == pytest.approx(20.0 + 10.0 - 5.0) and r["total"]["takes"] == 4


def test_roi_uses_the_real_leverage_of_the_trade_and_the_config_one_when_margin_is_empty():
    assert report.roi({"pnl_pct": 2.0, "notional": 4000.0, "margin": 400.0}, 3.0) == pytest.approx(20.0)     # усреднённая позиция: объём / маржа
    assert report.roi({"pnl_pct": 2.0, "notional": 0.0, "margin": 0.0}, 3.0) == pytest.approx(6.0)
    assert report.roi({"pnl_pct": -2.0, "notional": None, "margin": None}, 5.0) == pytest.approx(-10.0)


def test_collect_skips_paused_and_reports_broken_configs(monkeypatch):
    def fake(store, defaults, params, available_fn=None):
        if params.get("bad"):
            raise ParamError("нет данных")
        return {"symbol": params["symbol"], "params": {"leverage": 2.0}, "trades": [1]}

    monkeypatch.setattr(report, "cached_result", fake)
    monkeypatch.setattr(report.tradfi_views, "result_of", lambda store, defaults, sub: {"symbol": "tradfi:gold", "params": {"leverage": 4.0}, "trades": []})
    configs = [{"id": 1, "name": "A", "paused": False, "params": {"symbol": "BTC/USDT:USDT"}}, {"id": 2, "name": "B", "paused": True, "params": {"symbol": "X"}},
               {"id": 3, "name": "C", "paused": False, "params": {"bad": True}}]
    subs = [{"name": "золото", "paused": False}, {"name": "пауза", "paused": True}]
    rows, errors = report.collect(None, None, configs, subs)
    assert [(x["symbol"], x["leverage"]) for x in rows] == [("BTC/USDT:USDT", 2.0), ("tradfi:gold", 4.0)]
    assert errors == [("#3 C", "нет данных")]
