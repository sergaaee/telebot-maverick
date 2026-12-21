"""Кривая результата портфеля с учётом открытых позиций (core/equity.mtm_curve_multi) и поле curve_mtm в портфеле."""
import pytest

from app.core import equity
from app.portfolio import build_portfolio

M = 60_000


def mtm_curve_multi(groups, **kw):
    """Минутные сценарии теста — с минутным шагом (по умолчанию в расчёте — 30 минут)."""
    return equity.mtm_curve_multi(groups, **{"min_step": M, **kw})


def candles(closes, t0=0):
    return [(t0 + i * M, c, max(c, closes[i - 1] if i else c), min(c, closes[i - 1] if i else c), c) for i, c in enumerate(closes)]


def leg(side, entry, notional, entry_i, exit_i, exit_px, pnl, reason="TP", fills=None):
    return {"side": side, "entry": entry, "notional": notional, "entry_ts": entry_i * M, "exit_ts": exit_i * M, "exit": exit_px, "pnl_usd": pnl, "reason": reason,
            "fills": fills if fills is not None else ([] if reason == "OPEN" else [{"ts": exit_i * M, "price": exit_px, "share": 1.0}])}


def at(curve, minute):
    """Значение кривой на момент (минута): последняя точка не позже него. Свеча i закрывается на минуте i+1 — на ней значение отражает её цену закрытия."""
    got = [v for ts, v in curve if ts <= minute * M]
    return got[-1] if got else None


def test_open_position_is_marked_to_the_market_before_it_closes():
    c = candles([100, 100, 105, 110, 90, 100, 120])
    t = leg("long", 100.0, 1000.0, 1, 6, 120.0, 200.0)                         # лонг 1000 $ с минуты 1, закрыт на 120 (+200 $)
    cur = mtm_curve_multi([([t], c)])
    assert cur[0] == [1 * M, 0.0]                                              # кривая начинается с первого входа
    assert at(cur, 3) == pytest.approx(50.0)                                   # свеча 2 закрылась на 105: +5 % от 1000
    assert at(cur, 4) == pytest.approx(100.0)
    assert at(cur, 5) == pytest.approx(-100.0)                                 # просадка внутри сделки видна, хотя по закрытым ещё 0
    assert cur[-1][1] == pytest.approx(200.0)                                  # закрылась — итог сделки
    assert cur[-1][0] == 6 * M and len(cur) <= 7                               # блок не короче минуты: точек не больше, чем минут, и последняя — ровно на выходе


def test_short_and_parts_taken_before_the_exit():
    c = candles([100, 100, 85, 80, 80, 80, 80])
    t = leg("short", 100.0, 1000.0, 0, 6, 70.0, 200.0, fills=[{"ts": 2 * M, "price": 90.0, "share": 0.5}, {"ts": 6 * M, "price": 70.0, "share": 0.5}])
    cur = mtm_curve_multi([([t], c)])
    assert at(cur, 2) == pytest.approx(0.0)                                    # цена 100: пока ничего
    assert at(cur, 3) == pytest.approx(50.0 + 0.5 * 150.0)                     # тейк половины по 90 (+50) уже в деле в той же свече, остаток на 85: +75
    assert at(cur, 4) == pytest.approx(50.0 + 0.5 * 200.0)                     # остаток на 80: +100 (а не +200, если бы тейк не учитывался)
    assert at(cur, 5) == pytest.approx(150.0)
    assert cur[-1][1] == pytest.approx(200.0)                                  # закрылась на 70: итог ноги


def test_gaps_in_candles_hold_the_last_price_and_missing_history_counts_as_flat():
    full = candles([100, 110, 110, 110, 120, 120])
    gap = [full[0], full[1], full[4], full[5]]                                 # свечей 2 и 3 нет
    t = leg("long", 100.0, 1000.0, 0, 5, 120.0, 200.0)
    cur = mtm_curve_multi([([t], gap)])
    assert at(cur, 3) == pytest.approx(100.0) and at(cur, 4) == pytest.approx(100.0)   # провал в данных держит прошлую цену, а не ноль
    late = candles([50, 55], t0=3 * M)                                         # история актива начинается позже входа
    t2 = leg("long", 50.0, 500.0, 1, 5, 55.0, 50.0)
    cur2 = mtm_curve_multi([([t2], late)])
    assert at(cur2, 2) == pytest.approx(0.0) and at(cur2, 4) == pytest.approx(0.0)     # цены ещё нет — оцениваем нулём
    assert at(cur2, 5) == pytest.approx(50.0)                                  # +10 % от 500


def test_position_still_open_at_the_end_stays_marked_not_closed():
    c = candles([100, 100, 110, 120])
    t = leg("long", 100.0, 1000.0, 0, 3, 120.0, 190.0, reason="OPEN")           # открыта до конца данных: pnl_usd по последней цене с комиссией
    cur = mtm_curve_multi([([t], c)])
    assert cur[-1][1] == pytest.approx(200.0)                                  # нереализованный результат по цене 120 (комиссия за выход ещё не вычтена)
    flat = mtm_curve_multi([([leg("long", 100.0, 1000.0, 0, 3, 120.0, 190.0)], c)])
    assert flat[-1][1] == pytest.approx(190.0)                                 # закрытая — итог с комиссией


def test_two_strategies_on_different_assets_add_up_and_timeline_is_monotonic():
    btc, eth = candles([100, 100, 90, 100, 100]), candles([50, 50, 50, 55, 55])
    a = leg("long", 100.0, 1000.0, 0, 4, 100.0, 0.0, reason="BE")
    b = leg("long", 50.0, 500.0, 1, 4, 55.0, 50.0)
    cur = mtm_curve_multi([([a], btc), ([b], eth)])
    assert at(cur, 3) == pytest.approx(-100.0)                                 # BTC на 90, ETH на входе
    assert at(cur, 4) == pytest.approx(50.0)                                   # BTC вернулся на 100, ETH +10 % от 500
    assert cur[-1][1] == pytest.approx(50.0)
    assert all(x[0] < y[0] for x, y in zip(cur, cur[1:]))


def test_empty_and_missing_candles():
    assert mtm_curve_multi([]) == [] and mtm_curve_multi([([leg("long", 1, 1, 0, 1, 1, 0)], None)]) == []
    assert mtm_curve_multi([([{"side": "long", "entry": 1, "entry_ts": 0, "exit_ts": 1, "pnl_usd": 0, "reason": "TP", "fills": []}], candles([1, 1]))]) == []     # нет notional


def test_blocks_keep_the_result_close_on_a_long_history():
    closes = [100 + i * 0.001 for i in range(6000)]                            # цена растёт монотонно: нога в плюсе всё время
    c = candles(closes)
    t = leg("long", 100.0, 1000.0, 10, 5990, closes[5990], 1000.0 * (closes[5990] / 100.0 - 1))
    fine, coarse = mtm_curve_multi([([t], c)], max_blocks=100000), mtm_curve_multi([([t], c)], max_blocks=50)
    assert len(coarse) <= 52 and len(fine) > 5000
    assert fine[-1][1] == pytest.approx(coarse[-1][1])
    for ts, v in coarse[:-1]:                                                  # крупные блоки идут по той же кривой с точностью до одной свечи ($0.01)
        assert abs(v - at(fine, ts / M)) < 0.05


def test_portfolio_returns_the_curve_and_the_open_result():
    c = candles([100, 100, 90, 100, 110])
    closed = leg("long", 100.0, 1000.0, 0, 3, 100.0, 0.0, reason="BE")
    opened = leg("long", 100.0, 1000.0, 3, 4, 110.0, 99.0, reason="OPEN")
    row = {"id": 1, "name": "A", "symbol": "BTC/USDT:USDT", "paused": False, "deposit": 1000.0, "trades": [closed, opened], "candles": c, "error": None,
           "stats": {"trades": 2, "total_usd": 0.0}, "sizing": {"trade_pct": 10.0, "leverage": 10.0, "pyramid_pct": None, "pyramid_leverage": None, "compound": False}}
    p = build_portfolio([row])["portfolio"]
    assert p["total_usd"] == pytest.approx(0.0) and p["curve"] and p["curve_mtm"]
    assert p["curve_mtm"][-1][1] == pytest.approx(100.0) and p["open_pnl_usd"] == pytest.approx(100.0)      # открытая нога +10 % от 1000 $
    row2 = {**row, "trades": [closed]}
    p2 = build_portfolio([row2])["portfolio"]
    assert p2["open_pnl_usd"] == pytest.approx(0.0) and p2["curve_mtm"][-1][1] == pytest.approx(p2["total_usd"])
    nocandles = build_portfolio([{**row, "candles": None}])["portfolio"]
    assert nocandles["curve_mtm"] == [] and nocandles["open_pnl_usd"] is None


def test_period_ends_with_the_leg_still_open_and_it_is_marked_at_the_period_end():
    H = 3_600_000
    closes = [100 + i / 60 for i in range(4800)]                               # минутные свечи 0…80 ч, цена растёт на 1 в час
    c = candles(closes)
    t = {"side": "long", "entry": 150.0, "entry_ts": 50 * H, "exit_ts": 80 * H, "exit": 180.0, "pnl_pct": 20.0, "pnl_usd": 0.0, "reason": "TP", "leg": 1, "notional": 0.0, "margin": 0.0,
         "fills": [{"ts": 60 * H, "price": 160.0, "share": 0.5}, {"ts": 80 * H - M, "price": 180.0, "share": 0.5}]}
    row = {"id": 1, "name": "A", "symbol": "BTC/USDT:USDT", "paused": False, "deposit": 500.0, "trades": [t], "candles": c, "error": None, "stats": {"trades": 1, "total_usd": 0.0},
           "sizing": {"trade_pct": 10.0, "leverage": 2.0, "pyramid_pct": None, "pyramid_leverage": None, "compound": True}}
    p = build_portfolio([row], total_deposit=1000.0, date_from="1970-01-03", date_to="1970-01-03")["portfolio"]
    assert p["period"]["open_at_end"] == 1 and p["total_usd"] == 0.0           # по закрытым в периоде пока ничего
    want = 200.0 * (0.5 * (160.0 / 150.0 - 1) + 0.5 * (closes[4319] / 150.0 - 1))   # 200 $ на ногу: тейк половины по 160 уже взят, остаток на последней цене периода
    assert p["open_pnl_usd"] == pytest.approx(want, rel=1e-6)
    assert p["curve_mtm"][-1][0] == 72 * H - 1                                 # кривая кончается на конце периода, не на выходе вне его
    full = build_portfolio([row], total_deposit=1000.0)["portfolio"]
    assert full["open_pnl_usd"] == pytest.approx(0.0) and full["curve_mtm"][-1][1] == pytest.approx(full["total_usd"])    # без периода нога закрылась: открытых нет


def test_curve_agrees_with_the_market_drawdown_on_random_walks():
    """Свечи без теней: минимальный капитал по кривой (депозит + значение) совпадает с min_equity_usd из mtm_drawdown_multi, а итог — с суммой результатов сделок (два разных расчёта одного и того же)."""
    import random
    mtm_drawdown_multi = equity.mtm_drawdown_multi
    for seed in range(12):
        rnd = random.Random(seed)
        groups, total = [], 0.0
        for _asset in range(2):
            px, closes = 100.0, []
            for _ in range(1500):
                px *= 1 + rnd.uniform(-0.004, 0.004)
                closes.append(px)
            c = [(i * M, p, p, p, p) for i, p in enumerate(closes)]              # без теней: худшая цена блока = цена закрытия
            tr = []
            for _ in range(rnd.randint(2, 5)):
                i0 = rnd.randint(0, 1300)
                i1 = rnd.randint(i0 + 1, 1499)
                side = rnd.choice(["long", "short"])
                notional = rnd.uniform(200, 2000)
                d = 1 if side == "long" else -1
                pnl = d * (closes[i1] / closes[i0] - 1) * notional
                tr.append(leg(side, closes[i0], notional, i0, i1, closes[i1], pnl))
                total += pnl
            groups.append((tr, c))
        cur = mtm_curve_multi(groups)
        dd = mtm_drawdown_multi(groups, 1000.0)
        assert cur[-1][1] == pytest.approx(total, abs=1e-6)
        assert min(1000.0, 1000.0 + min(v for _, v in cur)) == pytest.approx(dd["min_equity_usd"], abs=1e-6), seed


def test_default_snapshot_step_is_thirty_minutes():
    c = candles([100 + (i % 90) * 0.1 for i in range(600)])                    # 10 часов минутных свечей
    t = leg("long", 100.0, 1000.0, 0, 599, c[599][4], 1000.0 * (c[599][4] / 100.0 - 1))
    cur = equity.mtm_curve_multi([([t], c)])
    assert len(cur) <= 22 and all(b[0] - a[0] >= 30 * M for a, b in zip(cur[:-2], cur[1:-1]))      # точка раз в 30 минут (последняя — ровно на выходе)
    assert cur[-1][0] == 599 * M and cur[-1][1] == pytest.approx(t["pnl_usd"])
    fine = mtm_curve_multi([([t], c)])
    for ts, v in cur[:-1]:                                                      # значения на конец получасового блока — те же, что на минутной сетке
        assert v == pytest.approx(at(fine, ts / M), abs=0.11)
