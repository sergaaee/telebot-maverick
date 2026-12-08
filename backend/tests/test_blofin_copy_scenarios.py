"""Скрипт полного прогона сценариев Copy Trading (tools/blofin_copy_scenarios.py) на строгой имитации биржи: все сценарии проходят в long/short- и в нетто-режиме, после прогона на счёте
ничего не остаётся, провал одного сценария виден в итоге и останавливает прогон, секреты в вывод и журнал не попадают, а без подтверждения и при чужих позициях по контракту сделок нет."""
import pytest

from test_blofin import KEY, NO_SLEEP, PASS, SECRET
from test_blofin_copy import FakeCopy, make  # noqa: F401
from tools.blofin_copy_scenarios import SCENARIOS, Run, build, main

INST = "XAU-USDT"


def world(hedge=True, usd=None, lev=5):
    fake = FakeCopy()
    fake.mode = "long_short_mode" if hedge else "net_mode"
    rec, ad, probe = build(KEY, SECRET, PASS, base_url=fake.base, transport=fake, sleep=NO_SLEEP)
    lines = []
    return fake, Run(ad, probe, rec, INST, usd, lev, out=lines.append, sleep=NO_SLEEP), lines


def clean(fake):
    return not fake.bp and not fake.rec and not fake.rest


def market_orders(fake):
    return [c for c in fake.calls if c["method"] == "POST" and c["body"] and c["body"].get("orderType") == "market"]


def test_every_scenario_passes_in_long_short_mode_and_leaves_nothing_behind():
    fake, run, lines = world(hedge=True)
    assert run.prepare(lambda text: True) == 0
    assert run.run_all() == 0
    text = "\n".join(lines)
    assert [r["key"] for r in run.results] == [s[0] for s in SCENARIOS] and not [r for r in run.results if r["skipped"]]
    assert "❌" not in text and "✅" in text and "ИТОГ" in text and clean(fake)
    assert sum(len(r["checks"]) for r in run.results) > 100                                                    # проверок много: это не пустой прогон
    assert SECRET not in text and PASS not in text and KEY not in text
    assert all(KEY not in str(x) and SECRET not in str(x) for x in run.rec.log)                              # в записи обмена ни ключа, ни подписи


def test_net_mode_skips_only_the_long_and_short_together_scenario():
    fake, run, lines = world(hedge=False)
    assert run.prepare(lambda text: True) == 0
    assert run.run_all() == 0
    skipped = [r["key"] for r in run.results if r["skipped"]]
    assert skipped == ["both_sides"] and clean(fake)
    assert "❌" not in "\n".join(lines) and "пропущено" in "\n".join(lines)


def test_the_two_same_side_entries_are_really_four_legs_each_with_exactly_one_record():
    fake, run, lines = world(hedge=True)
    assert run.prepare(lambda text: True) == 0
    seen = []
    orig = run.ad.close_amount

    def spy(*a, **kw):                                                                                         # в момент первого закрытия оба входа (по две ноги) уже стоят, у каждой ноги своя запись
        if not seen:
            seen.append((dict(fake.bp), {k: len(v) for k, v in fake.rec.items()}))
        return orig(*a, **kw)
    run.ad.close_amount = spy
    assert run.run_all(["same_side"]) == 0
    positions, records = seen[0]
    assert len(positions) == 4 and sorted(records.values()) == [1, 1, 1, 1] and clean(fake)


def test_a_failed_scenario_is_reported_stops_the_run_and_still_cleans_up():
    fake, run, lines = world(hedge=True)
    fake.swallow_tpsl = True                                                                                   # биржа отвечает «успех», а TP/SL не сохраняет: бот закроет позицию, сценарий провален
    assert run.prepare(lambda text: True) == 0
    assert run.run_all() == 1
    text = "\n".join(lines)
    assert len(run.results) == 1 and run.results[0]["error"] and "стоп/тейки не поставлены" in run.results[0]["error"]
    assert "❌" in text and "запросы сценария, которые что-то меняли" in text and "place-order" in text and "place-tpsl-by-order" in text and "Прогон остановлен" in text and "--keep-going" in text and clean(fake)


def test_keep_going_runs_the_remaining_scenarios_after_a_failure():
    fake, run, lines = world(hedge=True)
    fake.swallow_tpsl = True
    assert run.prepare(lambda text: True) == 0
    assert run.run_all(["single_long", "limit"], keep_going=True) == 1
    assert [r["key"] for r in run.results] == ["single_long", "limit"]
    assert run.results[0]["error"] and not run.results[1]["error"] and all(c["ok"] for c in run.results[1]["checks"]) and clean(fake)       # лимитный сценарий не зависит от TP/SL


def test_the_run_wont_start_next_to_existing_positions_or_orders_or_without_a_yes():
    fake, run, lines = world(hedge=True)
    run.ad.open_market("XAU/USDT:USDT", "long", 12.0, 3, stop=3500.0)                                          # позиция по тому же контракту уже есть
    n = len(market_orders(fake))
    assert run.prepare(lambda text: True) == 2 and len(market_orders(fake)) == n and "уже есть" in "\n".join(lines)
    fake, run, lines = world(hedge=True)
    assert run.prepare(lambda text: False) == 3 and not fake.writes() and "Отменено" in "\n".join(lines)
    fake, run, lines = world(hedge=True)
    fake.rest["1"] = {"orderId": "1", "symbol": INST, "instId": INST, "positionSide": "long"}
    assert run.prepare(lambda text: True) == 2 and not fake.writes()


def test_too_small_size_and_too_little_margin_are_refused_before_any_trade():
    fake, run, lines = world(hedge=True, usd=4.0)
    assert run.prepare(lambda text: True) == 2 and "слишком мал" in "\n".join(lines) and not fake.writes()
    fake, run, lines = world(hedge=True, usd=60000.0, lev=1)
    assert run.prepare(lambda text: True) == 2 and not fake.writes() and "TRADE_MAX_USD" in "\n".join(lines)
    fake, run, lines = world(hedge=True, usd=900.0, lev=1)
    assert run.prepare(lambda text: True) == 2 and "маржи" in "\n".join(lines) and not fake.writes()


def test_cleanup_closes_everything_that_appeared_on_the_contract():
    fake, run, lines = world(hedge=True)
    assert run.prepare(lambda text: True) == 0
    run.cur = {"checks": [], "title": "x"}
    run.ad.open_market("XAU/USDT:USDT", "long", 12.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    run.ad.open_own("XAU/USDT:USDT", "short", 12.0, 3, stop=3700.0, takes=[(3500.0, 100)])
    run.ad.place_limit_entry("XAU/USDT:USDT", "long", 12.0, 1800.0, 3)
    assert len(fake.bp) == 2 and fake.rest and fake.rec
    assert run.cleanup() == [] and clean(fake)


def test_main_lists_scenarios_needs_env_keys_and_writes_a_log_without_secrets(tmp_path, monkeypatch):
    lines = []
    assert main(["--list"], out=lines.append) == 0 and "same_side" in "\n".join(lines) and "both_sides" in "\n".join(lines)
    for k in ("BLOFIN_KEY", "BLOFIN_SECRET", "BLOFIN_PASSPHRASE", "BLOFIN_API_URL"):
        monkeypatch.delenv(k, raising=False)
    lines.clear()
    assert main([], out=lines.append) == 2 and "BLOFIN_KEY" in "\n".join(lines)
    assert main(["--only", "nope"], out=lines.append) == 2
    monkeypatch.setenv("BLOFIN_KEY", KEY)
    monkeypatch.setenv("BLOFIN_SECRET", SECRET)
    monkeypatch.setenv("BLOFIN_PASSPHRASE", PASS)
    fake = FakeCopy()
    fake.mode = "long_short_mode"
    log = tmp_path / "scen.log"
    lines.clear()
    code = main(["--inst", INST, "--only", "single_long,both_sides", "--log", str(log)], transport=fake, confirm=lambda t: True, out=lines.append, sleep=NO_SLEEP)
    text, journal = "\n".join(lines), log.read_text(encoding="utf-8")
    assert code == 0 and clean(fake) and "Полный журнал" in text and "place-tpsl-by-order" in journal and "close-position-by-order" in journal
    assert SECRET not in journal and PASS not in journal and KEY not in journal and SECRET not in text
    lines.clear()
    assert main(["--inst", INST, "--only", "single_long", "--log", str(log)], transport=fake, confirm=lambda t: False, out=lines.append, sleep=NO_SLEEP) == 3


@pytest.mark.parametrize("hedge", [True, False])
def test_levels_lie_on_the_right_side_of_the_price_and_the_stop_stays_inside_the_liquidation(hedge):
    fake, run, lines = world(hedge=hedge, lev=20)
    assert run.prepare(lambda text: True) == 0
    for side, d in (("long", 1), ("short", -1)):
        lv = run.levels(side)
        assert (lv["stop"] - run.mark) * d < 0 and all((t - run.mark) * d > 0 for t in lv["takes"])
        assert abs(lv["stop"] - run.mark) / run.mark <= 0.5 / 20 + 0.001                                       # стоп — не дальше половины пути до ликвидации
