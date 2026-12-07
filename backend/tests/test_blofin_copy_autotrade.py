"""Автоторговля TradFi на настоящем адаптере BloFin Copy Trading (строгая имитация /copytrading/*): несколько позиций по одному тикеру — каждая «по ордеру» со своими стопом и тейками;
id ордера входа ходит через учёт бота: перенос стопа в безубыток, закрытие по обратному сигналу и снятие ордеров касаются только своей позиции."""
from decimal import Decimal

import pytest

from app.blofin_copy import BlofinCopyAdapter
from test_blofin import KEY, NO_SLEEP, PASS, SECRET
from test_blofin_copy import FakeCopy, tp_view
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
    assert a["status"] == b["status"] == "open" and len(fake.bp) == 2
    assert {a["own"]["entry"], b["own"]["entry"]} == set(fake.bp) and a["own"]["entry"] != b["own"]["entry"]          # у каждой позиции свой ордер входа
    for r in (a, b):
        oid = r["own"]["entry"]
        view = tp_view(fake, oid)
        assert [v[0] for v in view] == ["sl", "tp", "tp"] and view[0][2] == Decimal(-1)                                  # стоп — на всю позицию, тейки — долями
        assert r["own"]["stop"]["id"] == f"{oid}:sl" and len(r["own"]["takes"]) == 2
        assert Decimal(fake.bp[oid]["size"]) * Decimal("0.001") == pytest.approx(Decimal(str(r["own"]["amount"])), rel=Decimal("0.001"))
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
    b_view = tp_view(fake, ob)
    fake.move_price(INST, "101.3")                                                                 # тейк 1 первой позиции (≈101.2) исполнился на бирже, у второй (≈102) — нет
    assert len(fake.rec[oa]) == 2 and fake.bp[oa]["avail"] < fake.bp[oa]["size"]
    run.step([fills(first, TAKE1)])
    assert a["be"] and a["own"]["stop"]["price"] == pytest.approx(100.2) and a["own"]["stop"]["id"] == f"{oa}:sl"
    view = tp_view(fake, oa)
    assert view[0] == ("sl", Decimal("100.2"), Decimal(-1)) and [v[0] for v in view] == ["sl", "tp"]       # новый стоп на остаток и один оставшийся тейк
    assert tp_view(fake, ob) == b_view and not b.get("be")                                          # вторая позиция не тронута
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
    b_view = tp_view(fake, ob)
    b_size = fake.bp[ob]["avail"]
    run.step([fills(first, {"reason": "reverse", "take": None, "share": 1.0, "price": 99.0})])
    assert a["status"] == "closed" and b["status"] == "open"
    assert oa not in fake.bp and oa not in fake.rec                                                # позиция и её TP/SL ушли
    assert fake.bp[ob]["avail"] == b_size and tp_view(fake, ob) == b_view                          # вторая цела и под защитой
    closes = [c for c in fake.calls if c["method"] == "POST" and c["path"].endswith("close-position-by-order")]
    assert len(closes) == 1 and closes[0]["body"]["orderId"] == oa
    assert any("обратный сигнал" in t for t in run.said)
