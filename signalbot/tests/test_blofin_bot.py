"""BloFin в боте: подключение (API-ключ, секрет и passphrase — по шагам или одним сообщением), экран биржи, переключатели конфига, отключение, чужие сценарии не мешают."""
import pytest

from conftest import *  # noqa: F401,F403
from test_monitor_ui import CHAT, add_cfg, cb, kb_data, last_edit, texts_all, tmsg  # noqa: F401
from test_signalbot import env  # noqa: F401

BFKEY = "bf-key-0123456789abcdef0123456789ab"
BFSECRET = "s3cr3tS3cr3tS3cr3tS3cr3tS3cr3t99"
BFPASS = "my-passphrase"


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    """Экран биржи читает счёт и позиции: настоящая сеть тестам не нужна (и ходить в BloFin они не должны) — любой запрос получает пустой успешный ответ."""
    monkeypatch.setattr("app.blofin._requests_transport", lambda method, url, headers, body, timeout: (200, {"code": "0", "msg": "success", "data": []}, {}))


@pytest.fixture()
def fake_blofin(monkeypatch):
    calls = []

    def fake(key, secret, passphrase, net="demo", **kw):
        calls.append((key, secret, passphrase, net))
        if passphrase.endswith("BAD"):
            raise ValueError("Неверная passphrase ключа")
        return {"account": {"equity": 750.0, "free": 700.0, "used": 50.0}, "permissions": {}, "net": net, "position_mode": "hedge" if "hedge" in passphrase else "net"}
    monkeypatch.setattr("sigbot.bot.verify_blofin", fake)
    return calls


def test_connect_blofin_step_by_step_stores_one_encrypted_blob_and_deletes_every_message(env, fake_blofin):
    env.handle_update(cb("xf"))
    body = last_edit(env)[2]
    assert "BloFin" in body and "не подключён" in body and "USDT-фьючерсы" in body and {"bf:d", "cbf"} <= set(kb_data(last_edit(env)[3]))
    env.handle_update(cb("bf:d"))
    t = env.tg.texts(CHAT)[-1]
    assert "Шаг 1 из 3" in t and "БЕЗ права вывода" in t and "multi-mode" in t and "bfx" in kb_data(env.tg.keyboards[-1][1])
    env.handle_update(tmsg(BFKEY, mid=901))
    assert (CHAT, 901) in env.tg.deleted and "Шаг 2 из 3" in env.tg.texts(CHAT)[-1]
    env.handle_update(tmsg(BFSECRET, mid=902))
    assert (CHAT, 902) in env.tg.deleted and "Шаг 3 из 3" in env.tg.texts(CHAT)[-1]
    env.handle_update(tmsg(BFPASS, mid=903))
    assert (CHAT, 903) in env.tg.deleted
    acc = env.db.get_exchange_account(env.alice["id"], "blofin")
    assert acc and acc["wallet"] == BFKEY and acc["net"] == "demo" and acc["testnet"] is True and acc["key_enc"].startswith("gAAAA") and BFSECRET not in acc["key_enc"] and BFPASS not in acc["key_enc"]
    assert fake_blofin == [(BFKEY, BFSECRET, BFPASS, "demo")] and env.db.get_exchange_account(env.alice["id"]) is None
    ok = env.tg.texts(CHAT)[-1]
    assert "BloFin подключён" in ok and "демо" in ok and "750" in ok and "Режим позиций: <b>Net</b>" in ok and "удалены из чата" in ok
    assert BFSECRET not in texts_all(env) and BFPASS not in texts_all(env) and BFKEY not in texts_all(env) and env.alice["id"] not in env.ui.svc._bf
    from app.blofin import BlofinAdapter
    from app.trading import DryRunAdapter, adapter_for
    ad = adapter_for(env.db, env.alice["id"], "blofin")
    assert isinstance(ad, BlofinAdapter) and ad.api_key == BFKEY and (ad.secret, ad.passphrase) == (BFSECRET, BFPASS) and ad.net == "demo"
    assert isinstance(adapter_for(env.db, env.bob["id"], "blofin"), DryRunAdapter)
    env.handle_update(cb("xf"))
    assert "BloFin" in last_edit(env)[2] and "bf-key…89ab" in last_edit(env)[2] and "cdf" in kb_data(last_edit(env)[3])


def test_connect_blofin_in_one_message_and_hedge_mode_is_reported(env, fake_blofin):
    env.handle_update(cb("bf:d"))
    env.handle_update(tmsg(f"{BFKEY} {BFSECRET} hedge-pass", mid=910))
    acc = env.db.get_exchange_account(env.alice["id"], "blofin")
    assert acc and (CHAT, 910) in env.tg.deleted and fake_blofin == [(BFKEY, BFSECRET, "hedge-pass", "demo")]
    assert "Режим позиций: <b>Long/Short</b>" in env.tg.texts(CHAT)[-1]
    from app.blofin import unpack_secret
    from app.secrets_store import decrypt
    assert unpack_secret(decrypt(acc["key_enc"], env.db.path)) == (BFSECRET, "hedge-pass")


def test_connect_blofin_errors_attempts_cancel_and_live(env, fake_blofin):
    env.handle_update(cb("bf:d"))
    env.handle_update(tmsg("коротко", mid=920))                                              # не похоже на ключ
    assert "16–64" in env.tg.texts(CHAT)[-1] and (CHAT, 920) in env.tg.deleted and not fake_blofin
    env.handle_update(tmsg(f"{BFKEY} плохой!секрет", mid=921))
    assert "Секрет" in env.tg.texts(CHAT)[-1] and not fake_blofin and env.ui.svc._bf[env.alice["id"]]["step"] == "secret"
    env.handle_update(tmsg(f"{BFSECRET} {BFPASS}BAD", mid=922))                              # биржа отказала по passphrase
    assert "❌" in env.tg.texts(CHAT)[-1] and "passphrase" in env.tg.texts(CHAT)[-1] and env.db.get_exchange_account(env.alice["id"], "blofin") is None
    assert env.ui.svc._bf[env.alice["id"]]["step"] == "secret"
    env.handle_update(tmsg(f"{BFSECRET} {BFPASS}", mid=923))
    acc = env.db.get_exchange_account(env.alice["id"], "blofin")
    assert acc["net"] == "demo" and "демо" in env.tg.texts(CHAT)[-1].lower()
    env.handle_update(cb("bf:d"))
    env.handle_update(cb("bfx"))                                                             # отмена кнопкой
    assert env.alice["id"] not in env.ui.svc._bf
    env.handle_update(cb("bf:d"))
    for i in range(5):
        env.handle_update(tmsg(f"{BFKEY} {BFSECRET} {BFPASS}BAD", mid=930 + i))
    assert env.alice["id"] not in env.ui.svc._bf and "Слишком много попыток" in env.tg.texts(CHAT)[-1]
    env.handle_update(cb("cbf"))                                                             # боевая сеть — через подтверждение
    assert "БОЕВОЙ" in last_edit(env)[2] and "bf:m" in kb_data(last_edit(env)[3])
    env.handle_update(cb("bf:m"))
    env.handle_update(tmsg(f"{BFKEY} {BFSECRET} {BFPASS}", mid=940))
    acc = env.db.get_exchange_account(env.alice["id"], "blofin")
    assert acc["net"] == "live" and acc["testnet"] is False and "БОЕВАЯ" in env.tg.texts(CHAT)[-1]
    env.handle_update(tmsg("/blofin", mid=941))
    env.handle_update(cb("bf:d"))
    env.handle_update(tmsg("/cancel", mid=942))                                              # команда /cancel посреди подключения
    assert env.alice["id"] not in env.ui.svc._bf and "отменено" in env.tg.texts(CHAT)[-1]


def test_too_many_words_are_refused_without_calling_the_exchange(env, fake_blofin):
    env.handle_update(cb("bf:d"))
    env.handle_update(tmsg(f"{BFKEY} {BFSECRET} {BFPASS} лишнее", mid=950))
    assert "Слишком много слов" in env.tg.texts(CHAT)[-1] and (CHAT, 950) in env.tg.deleted and not fake_blofin


def test_blofin_is_a_config_exchange_with_its_own_toggles_and_can_be_disconnected(env, fake_blofin):
    env.handle_update(cb("bf:d"))
    env.handle_update(tmsg(f"{BFKEY} {BFSECRET} {BFPASS}", mid=960))
    cid = add_cfg(env, "На BloFin")
    env.handle_update(cb(f"c:{cid}"))
    body, kb = last_edit(env)[2], last_edit(env)[3]
    assert "BloFin" in body and f"a:{cid}:o:f" in kb_data(kb) and f"a:{cid}:m:f" in kb_data(kb)
    env.handle_update(cb(f"a:{cid}:o:f"))                                                    # включение — через подтверждение про BloFin
    assert "BloFin" in last_edit(env)[2] and f"ay:{cid}:o:f" in kb_data(last_edit(env)[3]) and not env.db.get_config(cid)["ex"]["blofin"]["open"]
    env.handle_update(cb(f"ay:{cid}:o:f"))
    c = env.db.get_config(cid)
    assert c["ex"]["blofin"]["open"] and not c["ex"]["hyperliquid"]["open"] and not c["ex"]["bybit"]["open"]
    env.handle_update(tmsg(f"/ex {cid} blofin trade_pct=7 leverage=4"))
    assert env.db.get_config(cid)["ex"]["blofin"]["over"] == {"trade_pct": 7.0, "leverage": 4.0}
    env.handle_update(cb("cdf"))
    assert "BloFin" in last_edit(env)[2] and "dxf" in kb_data(last_edit(env)[3])
    env.handle_update(cb("dxf"))
    assert env.db.get_exchange_account(env.alice["id"], "blofin") is None and not env.db.get_config(cid)["ex"]["blofin"]["open"]


def test_starting_another_connection_drops_a_half_finished_blofin_one(env, fake_blofin):
    env.handle_update(cb("bf:d"))
    env.handle_update(tmsg(BFKEY, mid=970))
    assert env.alice["id"] in env.ui.svc._bf
    env.handle_update(cb("by:t"))                                                            # начали подключать Bybit — сценарий BloFin сброшен, ключ в памяти не остаётся
    assert env.alice["id"] not in env.ui.svc._bf
    env.handle_update(cb("bf:d"))
    env.handle_update(cb("up"))
    assert env.alice["id"] not in env.ui.svc._bf


def test_the_help_and_commands_mention_blofin(env):
    from sigbot import formatting as fm
    from sigbot.main import COMMANDS
    assert "/blofin" in fm.HELP and any(c[0] == "blofin" for c in COMMANDS)
    assert fm.exchange_name("blofin") == "BloFin" if hasattr(fm, "exchange_name") else True


# ---------- ключ счёта лид-трейдера (Copy Trading) ----------
@pytest.fixture()
def fake_copy(monkeypatch):
    calls = []

    def fake(key, secret, passphrase, net="demo", **kw):
        calls.append({"key": key, "net": net, **kw})
        if kw.get("copy") and passphrase.endswith("NOLEAD"):
            raise ValueError("Этот счёт copy trading — не лидер-трейдер")
        return {"account": {"equity": 420.0, "free": 400.0, "used": 20.0}, "permissions": {}, "net": net, "position_mode": "net", "copy": bool(kw.get("copy")), "nick": "BloFin_lead" if kw.get("copy") else None}
    monkeypatch.setattr("sigbot.bot.verify_blofin", fake)
    return calls


def test_the_copy_trading_connection_is_a_separate_live_only_choice_with_a_warning(env, fake_copy):
    env.handle_update(cb("xf"))
    assert {"bf:d", "cbf", "cbc"} <= set(kb_data(last_edit(env)[3])) and "Copy Trading" in last_edit(env)[2]
    env.handle_update(cb("cbc"))
    body, kb = last_edit(env)[2], kb_data(last_edit(env)[3])
    assert "подписчики" in body and "реальные деньги" in body and "bf:c" in kb and "xf" in kb
    env.handle_update(cb("bf:c"))
    t = env.tg.texts(CHAT)[-1]
    assert "Copy Trading" in t and "БОЕВАЯ" in t and "подписчики" in t and "Шаг 1 из 3" in t
    env.handle_update(tmsg(f"{BFKEY} {BFSECRET} {BFPASS}", mid=980))
    assert (CHAT, 980) in env.tg.deleted and fake_copy == [{"key": BFKEY, "net": "live", "user_id": env.alice["id"], "copy": True}]
    ok = env.tg.texts(CHAT)[-1]
    assert "Copy Trading подключён" in ok and "BloFin_lead" in ok and "подписчиками" in ok and "420" in ok and "нет демо-режима" in ok and BFSECRET not in texts_all(env) and BFPASS not in texts_all(env)
    acc = env.db.get_exchange_account(env.alice["id"], "blofin")
    assert acc and acc["net"] == "live" and acc["testnet"] is False
    from app.blofin import unpack_copy, unpack_secret
    from app.blofin_copy import BlofinCopyAdapter
    from app.secrets_store import decrypt
    blob = decrypt(acc["key_enc"], env.db.path)
    assert unpack_copy(blob) is True and unpack_secret(blob) == (BFSECRET, BFPASS)
    from app.trading import adapter_for
    ad = adapter_for(env.db, env.alice["id"], "blofin")
    assert isinstance(ad, BlofinCopyAdapter) and ad.copy and ad.net == "live" and ad.label == "BloFin Copy"


def test_copy_trading_screen_says_who_trades_and_a_personal_key_stays_personal(env, fake_copy):
    env.handle_update(cb("bf:c"))
    env.handle_update(tmsg(f"{BFKEY} {BFSECRET} {BFPASS}", mid=981))
    env.handle_update(cb("xf"))
    body = last_edit(env)[2]
    assert "Copy Trading (лид-трейдер)" in body and "копируют подписчики" in body and "cdf" in kb_data(last_edit(env)[3])
    env.handle_update(cb("dxf"))
    env.handle_update(cb("bf:m"))                                                            # потом подключили личный боевой ключ — это уже обычный адаптер, без флага copy
    env.handle_update(tmsg(f"{BFKEY} {BFSECRET} {BFPASS}", mid=982))
    assert fake_copy[-1].get("copy") is False
    from app.blofin import BlofinAdapter, unpack_copy
    from app.blofin_copy import BlofinCopyAdapter
    from app.secrets_store import decrypt
    from app.trading import adapter_for
    assert unpack_copy(decrypt(env.db.get_exchange_account(env.alice["id"], "blofin")["key_enc"], env.db.path)) is False
    ad = adapter_for(env.db, env.alice["id"], "blofin")
    assert isinstance(ad, BlofinAdapter) and not isinstance(ad, BlofinCopyAdapter) and not ad.copy
    env.handle_update(cb("xf"))
    assert "Copy Trading (лид-трейдер)" not in last_edit(env)[2]


def test_a_key_of_a_non_leader_account_is_refused_and_nothing_is_saved(env, fake_copy):
    env.handle_update(cb("bf:c"))
    env.handle_update(tmsg(f"{BFKEY} {BFSECRET} {BFPASS}NOLEAD", mid=983))
    assert "лидер-трейдер" in env.tg.texts(CHAT)[-1] and env.db.get_exchange_account(env.alice["id"], "blofin") is None
    assert env.ui.svc._bf[env.alice["id"]]["copy"] is True                                   # попытка остаётся «копи»: поправьте ключ и пришлите снова


def test_the_test_position_confirmation_warns_that_followers_copy_it(env, fake_copy):
    env.handle_update(cb("bf:c"))
    env.handle_update(tmsg(f"{BFKEY} {BFSECRET} {BFPASS}", mid=990))
    env.handle_update(cb("cty:long:f"))
    assert "подписчики скопируют" in last_edit(env)[2] and "tgo:long:f" in kb_data(last_edit(env)[3])
    env.handle_update(cb("dxf"))                                                             # у личного счёта предупреждения нет
    env.handle_update(cb("bf:m"))
    env.handle_update(tmsg(f"{BFKEY} {BFSECRET} {BFPASS}", mid=991))
    env.handle_update(cb("cty:long:f"))
    assert "подписчики" not in last_edit(env)[2]
