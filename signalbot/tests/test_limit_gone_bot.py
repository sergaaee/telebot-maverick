"""Лимитка на вход пропала из активных ордеров биржи: вход объявляется несостоявшимся, только когда это точно; иначе бот ждёт позицию и ставит стоп и тейки."""
import sys
from pathlib import Path

import pytest

from conftest import *  # noqa: F401,F403
from test_monitor_ui import _fresh_monitor_cache, _limit_env, _signal_cycle, add_cfg, cb, fake_verify, tmsg  # noqa: F401
from test_signalbot import CHAT, env  # noqa: F401
from test_upscale_bot import UPKEY, fake_upscale  # noqa: F401

sys.path.append(str(Path(__file__).resolve().parents[2] / "backend" / "tests"))
from test_upscale import ACC, FakeUpscale  # noqa: E402

POS = {"symbol": "BTC/USDC:USDC", "side": "long", "size": 4.0, "entry": 99.4}


def placed(env, fake_verify, monkeypatch):
    book, cid = _limit_env(env, fake_verify, monkeypatch, "Пропала")
    _signal_cycle(env)
    assert env.db.get_pending(cid)["order_id"] == "L1"
    return book, cid


def said(env, part):
    return sum(part in t for t in env.tg.texts(CHAT))


def state(status):
    return {"status": status, "filled": 0.0, "amount": 0.0, "avg": None}


@pytest.mark.parametrize("status", ["filled", "unknown"])
def test_position_that_shows_up_late_is_still_protected(env, fake_verify, monkeypatch, status):
    book, cid = placed(env, fake_verify, monkeypatch)
    book.state = state(status)                                   # из активных ордер ушёл, а позиции в ответе ещё нет
    env._tick_pending()
    assert env.db.get_pending(cid) and not book.protected and not said(env, "вход не состоялся")
    book.positions = [POS]
    env._tick_pending()
    env._tick_pending()
    assert env.db.get_pending(cid) is None and len(book.protected) == 1 and book.protected[0][2] == 4.0 and said(env, "лимитка исполнена")


def test_filled_order_without_a_position_ends_with_an_alarm_after_the_wait(env, fake_verify, monkeypatch):
    book, cid = placed(env, fake_verify, monkeypatch)
    book.state = state("filled")
    env._tick_pending()
    env.now["t"] += env.GONE_WAIT_SEC + 1
    env._tick_pending()
    assert env.db.get_pending(cid) is None and not book.protected and said(env, "Стоп и тейки НЕ поставлены") == 1


def test_order_with_unknown_fate_is_watched_until_it_expires_and_then_cancelled(env, fake_verify, monkeypatch):
    book, cid = placed(env, fake_verify, monkeypatch)
    book.state = state("unknown")
    env._tick_pending()
    for _ in range(3):
        env.now["t"] += env.GONE_WAIT_SEC + 1
        env._tick_pending()
    assert env.db.get_pending(cid) and said(env, "Продолжаю следить") == 1 and book.cancelled == []
    env.now["t"] += 3 * 3600                                      # срок жизни ордера — 2 ч
    env._tick_pending()
    assert env.db.get_pending(cid) is None and book.cancelled == ["L1"] and said(env, "биржа не сообщила") == 1 and not book.protected


def test_cancelled_order_ends_the_entry_at_once(env, fake_verify, monkeypatch):
    book, cid = placed(env, fake_verify, monkeypatch)
    book.state = state("canceled")
    env._tick_pending()
    assert env.db.get_pending(cid) is None and said(env, "вход не состоялся") == 1


def test_failed_position_read_keeps_the_pending_entry(env, fake_verify, monkeypatch):
    from app import trading
    book, cid = placed(env, fake_verify, monkeypatch)
    book.state = state("filled")

    def broken(self):
        raise trading.ExchangeError("нет связи")
    with monkeypatch.context() as m:
        m.setattr(trading.HyperliquidAdapter, "positions", broken)
        env._tick_pending()
    assert env.db.get_pending(cid) and not book.protected
    book.positions = [POS]
    env._tick_pending()
    assert env.db.get_pending(cid) is None and len(book.protected) == 1


def test_an_order_filled_just_before_cancelling_is_protected_not_cancelled(env, fake_verify, monkeypatch):
    book, cid = placed(env, fake_verify, monkeypatch)
    book.state, book.positions = state("filled"), [POS]
    env.handle_update(cb(f"a:{cid}:o"))                           # «открывать» выключили, а ордер уже исполнился
    env._tick_pending()
    assert book.cancelled == [] and len(book.protected) == 1 and said(env, "было уже поздно") == 1


def test_failed_cancel_of_an_order_that_turned_into_a_position_still_protects_it(env, fake_verify, monkeypatch):
    from app import trading
    book, cid = placed(env, fake_verify, monkeypatch)
    book.state, book.positions = state("unknown"), [POS]

    def gone(self, oid, sym):
        raise trading.ExchangeError("ордер уже не активен")
    monkeypatch.setattr(trading.HyperliquidAdapter, "cancel_order_id", gone)
    env.handle_update(cb(f"a:{cid}:o"))
    env._tick_pending()
    assert env.db.get_pending(cid) is None and len(book.protected) == 1 and not said(env, "не удалось отменить")


def test_upscale_limit_entry_gets_stop_and_takes_although_the_position_lags(env, fake_upscale, fake_verify, monkeypatch):
    from app import upscale
    fake = FakeUpscale(price=100.0, key=UPKEY)
    monkeypatch.setattr(upscale, "_requests_transport", fake)     # экраны бота создают адаптер сами — в сеть тоже не ходим
    fake.accounts = [fake.account("11111111-1111-4111-8111-111111111111", "demo", equity=1000.0)]
    env.handle_update(cb("up"))
    env.handle_update(tmsg(UPKEY, mid=960))
    env.handle_update(cb("upa:0"))
    ad = upscale.UpscaleAdapter(UPKEY, ACC, "demo", transport=fake, max_usd=100000)
    monkeypatch.setattr(env, "adapter_for", lambda uid, ex="hyperliquid": ad)
    cid = add_cfg(env, "Апскейл лимиткой", entry_limit_pct=0.5, entry_limit_dir="pullback", entry_limit_ttl_h=2.0)
    env.handle_update(cb(f"ay:{cid}:o:u"))
    env.handle_update(cb(f"ab:{cid}:u"))
    env.handle_update(tmsg(f"/ex {cid} upscale trade_pct=5 leverage=3"))
    _signal_cycle(env)
    order = next(o for o in fake.orders if o["type"] == "limit")
    assert env.db.get_pending(cid, "upscale")["order_id"] == order["id"]
    position = fake.fill_limit(order["id"], show=False)
    env._tick_pending()
    assert env.db.get_pending(cid, "upscale") and not said(env, "вход не состоялся")
    fake.positions.append(position)
    env._tick_pending()
    assert env.db.get_pending(cid, "upscale") is None and said(env, "лимитка исполнена")
    kinds = sorted(o["type"] for o in fake.orders if o["status"] == "active" and o["positionId"] == position["idx"])
    assert "stop" in kinds and "take" in kinds, kinds
