"""RISEx в боте (только для TradFi): подключение командой /risex (адрес аккаунта -> ключ API-кошелька), экран счёта, отключение, «закрыть всё» и «СТОП ВСЁ» — без попадания RISEx в крипто-списки."""
import re

import pytest

from conftest import *  # noqa: F401,F403
from test_monitor_ui import CHAT, cb, kb_data, last_edit, texts_all, tmsg  # noqa: F401
from test_signalbot import env  # noqa: F401
from test_tradfi_bot import add_sub

ACC = "0x" + "ab" * 20
SIGNER = "0x" + "cd" * 20
KEY = "0x" + "22" * 32


def flat(text):
    return re.sub(r"\s", " ", text)


@pytest.fixture()
def fake_risex(monkeypatch):
    state = {"calls": [], "equity": 1234.5}

    def fake(account, key, net="mainnet", base_url=None, transport=None, user_id=None):
        state["calls"].append((account, key, net))
        if key.endswith("bad"):
            raise ValueError("Этот API-кошелёк не зарегистрирован на аккаунте")
        return {"account": account, "signer": SIGNER, "equity": state["equity"], "free": 1000.0, "net": net}
    monkeypatch.setattr("sigbot.bot.verify_risex", fake)
    return state


def connect(env, fake_risex, net="t", mid=800):
    env.handle_update(cb(f"rx:{net}"))
    env.handle_update(tmsg(ACC, mid=mid))
    env.handle_update(tmsg(KEY, mid=mid + 1))


def test_connect_flow_asks_address_then_key_stores_them_encrypted_and_deletes_both_messages(env, fake_risex):
    env.handle_update(tmsg("/risex"))
    shown = env.tg.texts(CHAT)[-1]
    assert "RISEx" in shown and "не подключён" in shown and "только автоторговля TradFi" in shown
    env.handle_update(cb("xr"))
    assert {"rx:t", "crm"} <= set(kb_data(last_edit(env)[3]))
    env.handle_update(cb("rx:t"))
    t = env.tg.texts(CHAT)[-1]
    assert "Подключение RISEx" in t and "тестовая сеть" in t and "TradFi" in t and "rxx" in kb_data(env.tg.keyboards[-1][1])
    env.handle_update(tmsg("0x123", mid=801))                                                                    # не адрес
    assert (CHAT, 801) in env.tg.deleted and "42 символа" in env.tg.texts(CHAT)[-1] and not fake_risex["calls"]
    env.handle_update(tmsg(ACC, mid=802))
    assert (CHAT, 802) in env.tg.deleted and "Шаг 2 из 2" in env.tg.texts(CHAT)[-1] and not fake_risex["calls"]
    env.handle_update(tmsg(KEY, mid=803))
    assert (CHAT, 803) in env.tg.deleted and fake_risex["calls"] == [(ACC, KEY, "testnet")]
    acc = env.db.get_exchange_account(env.alice["id"], "risex")
    assert acc and acc["wallet"] == ACC and acc["net"] == "testnet" and acc["testnet"] is True and acc["agent_address"] == SIGNER and KEY not in acc["key_enc"] and acc["key_enc"].startswith("gAAAA")
    assert env.db.get_exchange_account(env.alice["id"]) is None and env.db.get_exchange_account(env.alice["id"], "upscale") is None
    ok = flat(env.tg.texts(CHAT)[-1])
    assert "RISEx подключён" in ok and "тестовая сеть" in ok and "1 234.50" in ok and "abab" in ok and ACC not in ok and KEY not in texts_all(env) and ACC not in texts_all(env)
    assert "TradFi → «Сигналы в Telegram»" in ok and env.alice["id"] not in env.ui.svc._rx
    from app.risex import RisexAdapter
    from app.trading import adapter_for
    ad = adapter_for(env.db, env.alice["id"], "risex")
    assert isinstance(ad, RisexAdapter) and ad.account_addr == ACC and ad.signer_key == KEY and ad.net == "testnet"


def test_account_and_key_in_one_message_work_and_mainnet_needs_a_confirmation(env, fake_risex):
    env.handle_update(cb("xr"))
    env.handle_update(cb("crm"))
    assert "БОЕВУЮ" in last_edit(env)[2] and {"rx:m", "xr"} <= set(kb_data(last_edit(env)[3])) and env.db.get_exchange_account(env.alice["id"], "risex") is None
    env.handle_update(cb("rx:m"))
    assert "БОЕВАЯ сеть" in env.tg.texts(CHAT)[-1]
    env.handle_update(tmsg(f"{ACC} {KEY}", mid=810))
    assert (CHAT, 810) in env.tg.deleted and fake_risex["calls"] == [(ACC, KEY, "mainnet")]
    acc = env.db.get_exchange_account(env.alice["id"], "risex")
    assert acc["net"] == "mainnet" and acc["testnet"] is False and "БОЕВАЯ сеть" in env.tg.texts(CHAT)[-1]


def test_bad_key_attempts_cancel_and_timeout(env, fake_risex, monkeypatch):
    env.handle_update(cb("rx:t"))
    env.handle_update(tmsg(ACC, mid=820))
    env.handle_update(tmsg("22" * 31 + "bad", mid=821))
    assert "❌" in env.tg.texts(CHAT)[-1] and "не зарегистрирован" in env.tg.texts(CHAT)[-1] and (CHAT, 821) in env.tg.deleted and env.db.get_exchange_account(env.alice["id"], "risex") is None
    env.handle_update(cb("rxx"))
    assert env.alice["id"] not in env.ui.svc._rx
    env.handle_update(tmsg(KEY, mid=822))                                                                        # после отмены это обычный текст
    assert env.db.get_exchange_account(env.alice["id"], "risex") is None and len(fake_risex["calls"]) == 1
    env.handle_update(cb("rx:t"))
    env.handle_update(tmsg(ACC, mid=830))
    for i in range(5):
        env.handle_update(tmsg("22" * 31 + "bad", mid=831 + i))
    assert env.alice["id"] not in env.ui.svc._rx and "Слишком много попыток" in env.tg.texts(CHAT)[-1]
    env.handle_update(cb("rx:t"))
    env.handle_update(tmsg("/cancel", mid=840))
    assert env.alice["id"] not in env.ui.svc._rx and "отменено" in env.tg.texts(CHAT)[-1]
    env.handle_update(cb("rx:t"))
    import time as _t
    real = _t.time
    monkeypatch.setattr("sigbot.bot.time.time", lambda: real() + 3600)
    env.handle_update(tmsg(ACC, mid=841))
    assert any("Время подключения вышло" in t for t in env.tg.texts(CHAT)) and env.db.get_exchange_account(env.alice["id"], "risex") is None


def test_starting_another_connection_drops_the_risex_one(env, fake_risex):
    env.handle_update(cb("rx:t"))
    assert env.alice["id"] in env.ui.svc._rx
    env.handle_update(cb("up"))
    assert env.alice["id"] not in env.ui.svc._rx
    env.handle_update(cb("rx:t"))
    env.handle_update(cb("hl:t"))
    assert env.alice["id"] not in env.ui.svc._rx


def test_exchange_screen_shows_account_and_positions_and_disconnect_turns_tradfi_auto_off(env, fake_risex, monkeypatch):
    from app.risex import RisexAdapter
    connect(env, fake_risex)
    monkeypatch.setattr(RisexAdapter, "account", lambda s: {"equity": 1234.5, "free": 1100.0, "used": 134.5})
    monkeypatch.setattr(RisexAdapter, "positions", lambda s: [{"symbol": "XAU/USDC", "side": "long", "size": 0.274, "entry": 3639.0, "mark": 3650.0, "liq": None, "pnl_usd": 3.0, "leverage": 5.0, "margin": 200.0, "notional": 1000.0}])
    monkeypatch.setattr(RisexAdapter, "open_orders", lambda s: [{"symbol": "XAU/USDC", "type": "stop"}, {"symbol": "XAU/USDC", "type": "take"}])
    monkeypatch.setattr(RisexAdapter, "fills", lambda s, limit=20: [])
    sub = add_sub(env)
    env.db.set_tradfi_auto(env.alice["id"], sub, "risex", open=True)
    env.handle_update(cb("xr"))
    body, kb = flat(last_edit(env)[2]), kb_data(last_edit(env)[3])
    assert "RISEx" in body and "тестовая сеть" in body and "1 234.50" in body and "XAU/USDC" in body and "Открытых ордеров (в том числе стоп и тейки): 2" in body and "только TradFi" in body
    assert {"cdr", "crc", "xr"} <= set(kb)
    env.handle_update(cb("cdr"))
    assert "Отключить счёт RISEx" in last_edit(env)[2] and "dxr" in kb_data(last_edit(env)[3])
    env.handle_update(cb("dxr"))
    assert env.db.get_exchange_account(env.alice["id"], "risex") is None and "не подключён" in last_edit(env)[2]
    assert env.db.tradfi_subs(env.alice["id"])[0]["auto"]["risex"]["open"] is False                              # автоторговля на RISEx выключена вместе с отключением счёта
    env.handle_update(cb("m"))
    assert "xr" not in kb_data(last_edit(env)[3])                                                                 # в крипто-мониторинге RISEx не появляется


def test_close_all_button_closes_every_risex_position_and_reports_errors(env, fake_risex, monkeypatch):
    from app.risex import RisexAdapter
    connect(env, fake_risex)
    calls = []
    monkeypatch.setattr(RisexAdapter, "close_all", lambda s: (calls.append(1), {"closed": [{"symbol": "XAU/USDC"}], "cancelled": 3, "errors": ["XAG/USDC: закрытие не исполнилось"]})[1])
    monkeypatch.setattr(RisexAdapter, "account", lambda s: {"equity": 1.0, "free": 1.0, "used": 0.0})
    monkeypatch.setattr(RisexAdapter, "positions", lambda s: [])
    monkeypatch.setattr(RisexAdapter, "open_orders", lambda s: [])
    monkeypatch.setattr(RisexAdapter, "fills", lambda s, limit=20: [])
    env.handle_update(cb("crc"))
    assert "ВСЕ позиции на RISEx" in last_edit(env)[2] and "rcy" in kb_data(last_edit(env)[3]) and not calls
    env.handle_update(cb("rcy"))
    assert calls == [1] and "Закрыто позиций: 1" in env.tg.answers[-1][1] and env.tg.answers[-1][2] is True
    assert any("RISEx: закрыто не всё" in t and "XAG/USDC" in t for t in env.tg.texts(CHAT))


def test_panic_closes_risex_positions_too_and_turns_tradfi_auto_off(env, fake_risex, monkeypatch):
    from app.risex import RisexAdapter
    connect(env, fake_risex)
    sub = add_sub(env)
    env.db.set_tradfi_auto(env.alice["id"], sub, "risex", open=True)
    closed = []
    monkeypatch.setattr(RisexAdapter, "close_all", lambda s: (closed.append(1), {"closed": [{"symbol": "XAU/USDC", "side": "long", "size": 0.1}], "cancelled": 2, "errors": []})[1])
    env.handle_update(cb("pny"))
    assert closed == [1]
    assert env.db.tradfi_subs(env.alice["id"])[0]["auto"]["risex"]["open"] is False
    assert "закрыто позиций 1" in env.tg.answers[-1][1]


def test_command_menu_and_help_mention_risex_and_ex_does_not_accept_it(env):
    from sigbot.main import COMMANDS
    from sigbot.formatting import HELP
    assert any(c == "risex" for c, _ in COMMANDS) and "/risex" in HELP
    cid = env.db.add_config(env.alice["id"], "крипто", {"symbol": "BTC/USDT:USDT"})[0]["id"]
    env.handle_update(tmsg(f"/ex {cid} risex trade_pct=5"))
    assert "Биржа:" in env.tg.texts(CHAT)[-1] and "risex" not in env.db.get_config(cid)["ex"]
    env.handle_update(tmsg("/close risex"))
    assert "Биржа:" in env.tg.texts(CHAT)[-1]
