"""Бот работает только в личных чатах: в группе не выполняет команды и кнопки, не показывает данные, а присланный туда код привязки гасит."""
import pytest
from aiogram.types import CallbackQuery, Message

from conftest import *  # noqa: F401,F403
from sigbot.transport import to_incoming, to_incoming_callback
from test_monitor_ui import add_cfg, cb, tmsg  # noqa: F401
from test_signalbot import BOB, CHAT, UI_CONFIG, env, msg  # noqa: F401

GROUP = -100123


def group(text=None, uid=CHAT, kind="supergroup", **extra):
    u = msg(text, chat=uid, **extra)
    u["message"]["chat"] = {"id": GROUP, "type": kind}
    return u


@pytest.mark.parametrize("kind", ["group", "supergroup", "channel"])
@pytest.mark.parametrize("command", ["/positions", "/report", "/list", "/monitor", "/start", "/help@MavBot", "/panic"])
def test_commands_in_a_group_show_nothing(env, kind, command):
    add_cfg(env, "Секретная")
    env.handle_update(group(command, kind=kind))
    assert env.tg.sent == [(GROUP, "🔒 Я работаю только в личных сообщениях — напишите мне напрямую.")]
    assert env.tg.docs == [] and all(k is None for _, k in env.tg.keyboards)


def test_plain_messages_and_files_in_a_group_are_ignored(env, monkeypatch):
    monkeypatch.setattr(env.tg, "download", lambda fid: pytest.fail("файл из группы не скачиваем"))
    env.handle_update(group("привет"))
    env.handle_update(group(None, doc={"file_id": "f", "file_name": "config.json"}))
    env.handle_update(group(None))                                                     # служебное сообщение (вошёл участник и т.п.)
    env.handle_update(group(__import__("json").dumps(UI_CONFIG)))
    assert env.tg.sent == [] and env.db.list_configs(env.alice["id"]) == []


def test_buttons_under_group_messages_do_nothing(env):
    cid = add_cfg(env, "Кнопки")
    u = cb(f"cd:{cid}", chat=GROUP, uid=CHAT)
    u["callback_query"]["message"]["chat"]["type"] = "supergroup"
    env.handle_update(u)
    y = cb(f"dy:{cid}", chat=GROUP, uid=CHAT)
    y["callback_query"]["message"]["chat"]["type"] = "group"
    env.handle_update(y)
    assert env.tg.edits == [] and env.db.get_config(cid) is not None
    assert [a[1:] for a in env.tg.answers] == [("Только в личном чате с ботом", True)] * 2


def test_link_code_posted_in_a_group_is_burned(env):
    carol = env.db.get_user("carol")
    code = env.db.create_link_code(carol["id"])
    env.handle_update(group(f"/link@MavBot {code.lower()}", uid=333))
    assert env.db.get_user("carol")["telegram_id"] is None
    assert env.tg.sent[-1][0] == GROUP and "больше не действует" in env.tg.sent[-1][1]
    env.handle_update(msg(f"/link {code}", chat=444))                                  # кто-то из участников подсмотрел код
    assert env.db.get_user("carol")["telegram_id"] is None and "Код не подошёл" in env.tg.texts(444)[-1]


def test_private_chat_still_works(env):
    u = tmsg("/list")
    u["message"]["chat"]["type"] = "private"
    env.handle_update(u)
    assert env.tg.texts(CHAT) and "только в личных" not in env.tg.texts(CHAT)[-1]
    code = env.db.create_link_code(env.db.get_user("carol")["id"])
    env.handle_update(msg(f"/link {code}", chat=333))
    assert env.db.get_user("carol")["telegram_id"] == 333


@pytest.mark.parametrize("kind", ["private", "group", "supergroup"])
def test_transport_passes_the_chat_type_to_the_core(kind):
    m = Message.model_validate({"message_id": 1, "date": 1700000000, "chat": {"id": 5, "type": kind}, "from": {"id": 7, "is_bot": False, "first_name": "T"}, "text": "/list"})
    assert to_incoming(m)["chat"] == {"id": 5, "type": kind}
    c = CallbackQuery.model_validate({"id": "1", "chat_instance": "x", "from": {"id": 7, "is_bot": False, "first_name": "T"}, "data": "m", "message": m.model_dump(mode="json", by_alias=True, exclude_none=True)})
    assert to_incoming_callback(c)["message"]["chat"] == {"id": 5, "type": kind}
