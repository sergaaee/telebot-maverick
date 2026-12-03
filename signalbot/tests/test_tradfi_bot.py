"""Конфиги TradFi в боте: /list, /positions [tradfi] и экран «Мониторинг» показывают отслеживаемые на сайте конфиги, их позиции по сигналам и биржи автоторговли."""
from conftest import *  # noqa: F401,F403
from test_monitor_ui import CHAT, tmsg  # noqa: F401
from test_signalbot import env  # noqa: F401

POSITION = {"id": "p1", "instrument": "gold", "preset": "золото", "source": "average", "side": 1, "time": 1767600000, "entry_end": 1767600060, "entry": 4021.55,
            "takes": [{"pct": 1.0, "share": 0.5}, {"pct": 2.0, "share": 0.5}], "stop_pct": 1.0, "liquidation_pct": 9.5, "breakeven": True, "reverse": False, "weekend_close": False,
            "fee": 0.1, "margin": 100.0, "size": 1000.0, "sent": 1, "checked": 0}


def add_sub(env, owner=None, name="золото", **state):
    base = {"since": 1, "processed": 1, "positions": [], "outbox": [], "sent": [], "turns": {}, "trades": [], "closed": 3, "wins": 2, "pnl": 12.5, "problem": None, "fault": None, "error": None, "retry_at": 0}
    params = {"entry_mode": "tradfi", "symbol": "tradfi:gold"}
    return env.db.add_tradfi_sub((owner or env.alice)["id"], name, "gold", params, {**base, **state})


def texts(env, chat=CHAT):
    return env.tg.texts(chat)


def test_list_shows_tradfi_configs_with_stats_and_auto_exchanges(env):
    sub_id = add_sub(env, positions=[POSITION])
    env.db.set_tradfi_auto(env.alice["id"], sub_id, "bybit", open=True)
    env.db.set_tradfi_auto(env.alice["id"], sub_id, "upscale", open=True)
    env.handle_update(tmsg("/list"))
    out = texts(env)[-1]
    assert out.startswith("📈 <b>Конфиги TradFi</b>") and "<b>золото</b> · GOLD — 🔔 активен" in out
    assert "Позиций по сигналам: 1; закрыто 3, в плюс 2, итого " in out and "12" in out.split("итого ")[1].splitlines()[0]
    assert "🤖 Автоторговля: Bybit, Upscale" in out


def test_list_marks_paused_and_broken_tradfi_configs(env):
    a = add_sub(env, name="на паузе")
    add_sub(env, name="сломан", fault="в базе нет свечей")
    env.db.pause_tradfi_sub(env.alice["id"], a, True)
    env.handle_update(tmsg("/list"))
    out = texts(env)[-1]
    assert "<b>на паузе</b> · GOLD — ⏸ пауза" in out and "<b>сломан</b> · GOLD — ⚠️ не считается" in out and "в базе нет свечей" in out and "🤖 Автоторговля: выключена" in out


def test_positions_show_tradfi_positions_and_what_happens_on_exchanges(env):
    trade = {"id": "p1", "instrument": "gold", "name": "золото", "side": "long", "time": 1, "closed_at": None, "ex": {"bybit": {"status": "open"}, "upscale": {"status": "pending"}, "hyperliquid": {"status": "skipped"}}}
    add_sub(env, positions=[POSITION], trades=[trade])
    env.handle_update(tmsg("/positions"))
    out = "\n".join(texts(env))
    assert "TradFi · золото" in out and "🟢 ЛОНГ вход 4021.55" in out and "стоп 1% · тейки 1% (50%) / 2% (50%)" in out and "безубыток после тейка 1" in out and "исполнений: 1" in out
    assert "🤖 На биржах: Bybit — открыта; Upscale — ждёт входа" in out and "Hyperliquid" not in out.split("На биржах:")[1].splitlines()[0]
    env.handle_update(tmsg("/positions tradfi", mid=701))
    assert "TradFi · золото" in texts(env)[-1]


def test_positions_without_any_config_still_says_so_and_tradfi_alone_is_enough(env):
    env.handle_update(tmsg("/positions"))
    assert "Нет посчитанных конфигов" in texts(env)[-1]
    add_sub(env)
    env.handle_update(tmsg("/positions", mid=702))
    assert "Открытых позиций по сигналам нет." in texts(env)[-1]
    env.handle_update(tmsg("/positions tradfi", mid=703, chat=CHAT))
    assert "Открытых позиций по сигналам нет." in texts(env)[-1]


def test_tradfi_configs_are_private_to_their_owner(env):
    from test_signalbot import BOB
    add_sub(env, name="алисин")
    env.handle_update(tmsg("/list", chat=BOB))
    assert not any("алисин" in t for t in env.tg.texts(BOB))
    env.handle_update(tmsg("/positions tradfi", mid=704, chat=BOB))
    assert "Конфигов TradFi нет" in env.tg.texts(BOB)[-1]


def test_the_monitor_screen_has_a_tradfi_block_even_without_crypto_configs(env):
    add_sub(env, positions=[POSITION])
    env.handle_update(tmsg("/monitor"))
    assert "Конфиги TradFi" in texts(env)[-1] and "<b>золото</b> · GOLD" in texts(env)[-1] and "У вас пока нет конфигов" not in texts(env)[-1]
