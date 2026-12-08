"""Автоторговля TradFi на настоящем адаптере BloFin Copy Trading (строгая имитация /copytrading/*): несколько позиций по одному тикеру — каждая — один или несколько ордеров-ног (по ноге на тейк) со своими стопом и тейком;
id ордера входа ходит через учёт бота: перенос стопа в безубыток, закрытие по обратному сигналу и снятие ордеров касаются только своей позиции."""
from decimal import Decimal

import pytest

from app.blofin_copy import BlofinCopyAdapter
from test_blofin import KEY, NO_SLEEP, PASS, SECRET
from test_blofin_copy import FakeCopy, leg_rec, legs, tp_view
from test_tradfi_autotrade import AutoWorld
from test_tradfi_stack import TAKE1, Run, fills, sig, start

INST = "XAU-USDT"


@pytest.fixture()
def cw(tmp_path, monkeypatch):
    fake = FakeCopy()
    fake.marks[INST] = Decimal("100.2")                                                       # цена золота на «бирже» — как в сценариях автоторговли
    ad = BlofinCopyAdapter(KEY, SECRET, "live", passphrase=PASS, transport=fake, sleep=NO_SLEEP)
    w = AutoWorld(tmp_path, monkeypatch, exchanges={"bybit": ad})
    w.cp = fake
    return w


def entries(fake):
    return sorted(fake.bp)


def test_each_signal_is_its_own_by_order_position_with_its_own_stop_and_takes(cw):
    start(cw)
    fake = cw.cp
    run = Run(cw)
    run.add(sig(1, cw), sig(2, cw))
    run.step()
    a, b = run.rec(0), run.rec(1)
    assert a["status"] == b["status"] == "open" and len(fake.bp) == 4                                 # два входа по две ноги
    assert set(legs(a["own"]["entry"])) | set(legs(b["own"]["entry"])) == set(fake.bp) and a["own"]["entry"] != b["own"]["entry"]          # у каждого входа свои ордера-ноги
    for r in (a, b):
        oid = r["own"]["entry"]
        first, second = legs(oid)                                                                                          # два тейка — две ноги, у каждой одна запись «стоп + её тейк»
        assert leg_rec(fake, first)[0] == leg_rec(fake, second)[0] and leg_rec(fake, first)[1] != leg_rec(fake, second)[1]
        assert r["own"]["stop"]["id"] == f"{oid}:sl" and len(r["own"]["takes"]) == 2 and [t["id"].split(":")[0] for t in r["own"]["takes"]] == [first, second]
        assert sum(Decimal(fake.bp[x]["size"]) for x in (first, second)) * Decimal("0.001") == pytest.approx(Decimal(str(r["own"]["amount"])), rel=Decimal("0.001"))
    assert not [c for c in fake.calls if c["path"].endswith(("close-position-by-contract", "cancel-tpsl-by-contract", "place-tpsl-by-contract"))]      # «по контракту» не используется


def test_breakeven_moves_only_the_stop_of_the_position_whose_take_was_filled(cw):
    start(cw)
    fake = cw.cp
    run = Run(cw)
    first, second = sig(1, cw), sig(2, cw)
    run.add(first)
    run.step()
    fake.marks[INST] = Decimal("101.0")
    run.add(second)
    run.step()
    a, b = run.rec(0), run.rec(1)
    oa, ob = a["own"]["entry"], b["own"]["entry"]
    a1, a2 = legs(oa)
    b_view = [leg_rec(fake, x) for x in legs(ob)]
    fake.move_price(INST, "101.3")                                                                 # тейк 1 первого входа (≈101.2) исполнился на бирже: его нога закрылась, у второго (≈102) — нет
    assert a1 not in fake.bp and a2 in fake.bp and a1 not in fake.rec
    run.step([fills(first, TAKE1)])
    assert a["be"] and a["own"]["stop"]["price"] == pytest.approx(100.2) and a["own"]["stop"]["id"] == f"{oa}:sl"
    rec = leg_rec(fake, a2)
    assert rec[0] == Decimal("100.2") and rec[1] is not None and rec[2] == fake.bp[a2]["avail"]       # новый стоп на оставшуюся ногу, её тейк сохранён
    assert [leg_rec(fake, x) for x in legs(ob)] == b_view and not b.get("be")                       # второй вход не тронут
    assert len(run.texts("Стоп перенесён в безубыток")) == 1
    n = len(fake.calls)
    run.step()
    assert len([c for c in fake.calls[n:] if c["method"] == "POST"]) == 0                           # без новых событий — ни одной записи


def test_reversal_closes_only_the_remainder_of_that_position_by_its_order(cw):
    start(cw)
    fake = cw.cp
    run = Run(cw)
    first = sig(1, cw)
    run.add(first, sig(2, cw))
    run.step()
    a, b = run.rec(0), run.rec(1)
    oa, ob = a["own"]["entry"], b["own"]["entry"]
    b_view = [leg_rec(fake, x) for x in legs(ob)]
    b_size = [fake.bp[x]["avail"] for x in legs(ob)]
    run.step([fills(first, {"reason": "reverse", "take": None, "share": 1.0, "price": 99.0})])
    assert a["status"] == "closed" and b["status"] == "open"
    assert not set(legs(oa)) & set(fake.bp) and not set(legs(oa)) & set(fake.rec)                  # ноги первого входа и их TP/SL ушли
    assert [fake.bp[x]["avail"] for x in legs(ob)] == b_size and [leg_rec(fake, x) for x in legs(ob)] == b_view          # второй вход цел и под защитой
    closes = [c for c in fake.calls if c["method"] == "POST" and c["path"].endswith("close-position-by-order")]
    assert sorted(c["body"]["orderId"] for c in closes) == sorted(legs(oa))
    assert any("обратный сигнал" in t for t in run.said)
