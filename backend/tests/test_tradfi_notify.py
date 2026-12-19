"""Сигналы режима TradFi в Telegram: подписка, входы с картинкой, слежение за позициями и итоги, очередь отправки (повторы, срок годности), пауза, перезапуск.
Telegram подменён записывающей заглушкой; база растёт по ходу теста — как при автообновлении, а часы управляются тестом."""
from types import SimpleNamespace

import httpx
import pytest

from app.config import load_settings
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.service import effective_params
from app.schemas import BacktestParams
from app.tradfi import messages, notify
from app.tradfi.service import run_tradfi
from app.tradfi.store import TradfiStore
from app.tradfi.telegram import Telegram, TelegramError
from test_tradfi_api import MINUTES, S0, SNAP, book_rows, gold_closes, make_client, params
from tradfi_fixture import add_book, add_candles, add_instrument, connect

PNG = b"\x89PNG\r\n\x1a\n"


class FakeApi:
    """Вместо Telegram: запоминает отправленное; failures — ошибки, которые надо выдать по очереди."""

    def __init__(self):
        self.sent, self.failures, self.calls = [], [], 0

    def token(self):
        return "123:SECRET"

    def send(self, chat, text, photo=None):
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append({"chat": chat, "text": text, "photo": photo})

    def call(self, method, params=None, photo=None):
        return {"username": "signal_bot"}

    @property
    def texts(self):
        return [m["text"] for m in self.sent]


class World:
    """Растущая база gold (свечи и стакан «average») и всё для уведомителя; feed(minute, k) дописывает данные, как это делает автообновление.
    wiggle — размах минутной свечи вокруг цены закрытия (доля): с нулевым у ровных минут нет диапазона, а значит и ATR."""
    wiggle = 0.0

    def __init__(self, tmp_path, monkeypatch, send_chat=777):
        for key, value in dict(TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="", COOLDOWN_H="0", FEE="0", SLIPPAGE="0").items():
            monkeypatch.setenv(key, value)
        self.path, self.closes, self.rows = tmp_path / "marketdata.db", gold_closes(), book_rows()
        self.fed, self.snaps = 0, 0
        self.clock_value = S0
        con = connect(self.path)
        add_instrument(con, "gold")
        con.commit()
        con.close()
        self.feed(101, 3)
        self.db, self.store, self.api = Database(tmp_path / "x.db"), TradfiStore(str(self.path)), FakeApi()
        self.db.add_user("alice", "password123")
        self.db.link_telegram("alice", send_chat)
        self.defaults = load_settings().defaults
        self.notifier = self.make()

    def make(self, **kw):
        n = notify.TradfiNotifier(self.db, self.store, self.defaults, self.api, clock=lambda: self.clock_value, pause=lambda seconds: None, **kw)
        assert n.start(background=False) is True
        return n

    @property
    def user(self):
        return self.db.get_user("alice")

    def feed(self, minutes, snaps):
        """База доходит до minutes минутных свечей и snaps снимков стакана; часы — на конец последней свечи."""
        con = connect(self.path)
        if minutes > self.fed:
            add_candles(con, "gold", "1m", S0 + self.fed * 60, minutes - self.fed, 60, price=self.closes[self.fed - 1] if self.fed else 100.0, closes=self.closes[self.fed:minutes], wiggle=self.wiggle)
            self.fed = minutes
        if snaps > self.snaps:
            add_book(con, "gold", "30m_avg", self.rows[self.snaps:snaps])
            self.snaps = snaps
        con.commit()
        con.close()
        self.clock_value = S0 + minutes * 60

    def subscribe(self, name="золото", **kw):
        return self.notifier.subscribe(self.user, name, params(**kw))

    def state(self, sub_id=1):
        return self.db.tradfi_sub(self.user["id"], sub_id)["state"]


@pytest.fixture()
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def titles(api):
    return [text.split("\n")[0] for text in api.texts]


# ---------- подписка ----------
def test_subscribing_sends_the_welcome_and_remembers_only_entries_after_it(world):
    sub_id = world.subscribe()
    status = world.notifier.status(world.user)
    assert status["enabled"] and status["telegram"] and status["subs"][0]["name"] == "золото" and status["subs"][0]["queued"] == 1
    world.notifier.run_once()
    assert len(world.api.sent) == 1 and world.api.sent[0]["chat"] == 777 and world.api.sent[0]["photo"] is None
    text = world.api.texts[0]
    assert text.startswith("🔔 <b>Сигналы включены</b>") and "xyz:GOLD · конфиг «золото»" in text and "Лонг" in text and "Шорт" in text
    assert world.state(sub_id)["since"] == S0 + SNAP * 3 and world.notifier.status(world.user)["subs"][0]["queued"] == 0


def test_subscription_is_refused_with_a_clear_reason(world):
    with pytest.raises(notify.Refused) as e:
        world.notifier.subscribe(world.user, "x", params(entry_mode="deep"))
    assert e.value.status == 422 and "режима входа" in str(e.value)
    with pytest.raises(notify.Refused) as e:
        world.notifier.subscribe(world.user, "x", params(symbol="BTC/USDT:USDT"))
    assert e.value.status == 422 and "TradFi" in str(e.value)
    with pytest.raises(notify.Refused) as e:
        world.notifier.subscribe(world.user, "x", params(tradfi={"signals": []}))
    assert e.value.status == 422
    world.db.add_user("bob", "password123")
    with pytest.raises(notify.Refused) as e:
        world.notifier.subscribe(world.db.get_user("bob"), "x", params())
    assert e.value.status == 409 and "Telegram не привязан" in str(e.value)
    world.subscribe("один")
    with pytest.raises(notify.Refused) as e:
        world.subscribe("один")
    assert e.value.status == 409 and "уже отслеживается" in str(e.value)
    world.notifier.max_subs = 1
    with pytest.raises(notify.Refused) as e:
        world.subscribe("два")
    assert e.value.status == 409 and "Лимит сигналов TradFi: 1" in str(e.value)


def test_nothing_is_started_without_a_bot_token(world):
    class NoToken(FakeApi):
        def token(self):
            return ""
    n = notify.TradfiNotifier(world.db, world.store, world.defaults, NoToken())
    assert n.start(background=False) is False and "SIGNALBOT_TOKEN" in n.off
    with pytest.raises(notify.Refused) as e:
        n.subscribe(world.user, "x", params())
    assert e.value.status == 409 and "SIGNALBOT_TOKEN" in str(e.value)
    assert n.status(world.user)["enabled"] is False


# ---------- что и когда пересчитывается ----------
def test_the_whole_config_is_recalculated_only_with_a_new_half_hour_but_positions_follow_every_minute(world, monkeypatch):
    world.subscribe()
    world.notifier.run_once()
    full, follow = [], []
    evaluate, track = notify.signals.evaluate, notify.signals.follow
    monkeypatch.setattr(notify.signals, "evaluate", lambda *a, **k: full.append(1) or evaluate(*a, **k))
    monkeypatch.setattr(notify.signals, "follow", lambda *a, **k: follow.append(1) or track(*a, **k))
    world.feed(121, 4)                                                         # новый снимок стакана (4-й): полный расчёт, вход по нему
    world.notifier.run_once()
    assert len(full) == 1
    full.clear()
    for minute in range(122, 130):                                              # дальше только минутные свечи: стратегия не пересчитывается
        world.feed(minute, 4)
        world.notifier.run_once()
        world.notifier.run_once()
    assert full == []
    assert 1 <= len(follow) <= 6                                              # открытая позиция досчитывается по минутным свечам (дёшево) и только пока она открыта; закрылась на 125-й минуте — дальше следить не за чем
    world.feed(310, 10)                                                         # новая получасовка — снова полный расчёт, один на получасовку
    world.notifier.run_once()
    world.notifier.run_once()
    assert len(full) == 1


# ---------- вход, слежение, итоги ----------
def test_entries_are_sent_with_a_picture_and_results_follow_until_totals(world):
    sub_id = world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.feed(130, 4)                                               # стрелка вверх на 4-м снимке, лонг; тейк +1 % достигнут на 125-й минуте
    world.notifier.run_once()
    assert len(world.api.sent) == 2
    entry, result = world.api.sent
    assert entry["photo"].startswith(PNG) and entry["text"].startswith("🟢 <b>ЛОНГ · xyz:GOLD</b>\nконфиг «золото»") and "📍 <b>Вход:</b> <code>100.00</code>" in entry["text"]
    assert result["photo"] is None and result["text"].startswith("✅ <b>ТЕЙК · ЛОНГ xyz:GOLD</b>") and "Итог сделки" in result["text"] and "По сигналам конфига: 1 сделка" in result["text"]
    state = world.state(sub_id)
    assert (state["closed"], state["wins"]) == (1, 1) and state["pnl"] > 0 and state["positions"] == []
    world.api.sent.clear()
    world.feed(310, 10)                                              # снимок 10 — стрелка вниз: шорт, тейк 2 % достигнут сразу
    world.notifier.run_once()
    assert titles(world.api)[0].startswith("🔴 <b>ШОРТ") and world.api.sent[0]["photo"].startswith(PNG) and titles(world.api)[1].startswith("✅ <b>ТЕЙК · ШОРТ")
    world.api.sent.clear()
    world.feed(490, 16)                                              # снимок 16 — лонг, цена падает на 3,5 %: стоп
    world.notifier.run_once()
    assert titles(world.api)[0].startswith("🟢 <b>ЛОНГ") and titles(world.api)[1].startswith("🛑 <b>СТОП-ЛОСС · ЛОНГ")
    state = world.state(sub_id)
    assert (state["closed"], state["wins"]) == (3, 2) and state["positions"] == [] and "По сигналам конфига: 3 сделки, в плюс 2" in world.api.texts[-1]
    status = world.notifier.status(world.user)["subs"][0]
    assert (status["closed"], status["wins"], status["open"], status["queued"], status["problem"]) == (3, 2, 0, 0, None)


def test_totals_equal_the_backtest_of_the_same_settings(world):
    """Итог по подписке совпадает с суммой сделок бэктеста (тот же движок): ни входов, ни исполнений не потеряно и не добавлено."""
    sub_id = world.subscribe(compound=True, tradfi={"exits": params()["tradfi"]["exits"]})
    for minutes, snaps in ((130, 4), (200, 6), (310, 10), (400, 13), (490, 16), (700, 24)):
        world.feed(minutes, snaps)
        world.notifier.run_once()
    world.feed(MINUTES, 144)
    world.notifier.run_once()
    eff = effective_params(world.defaults, BacktestParams(**world.db.tradfi_sub(world.user["id"], sub_id)["params"]))
    taken = [t for t in run_tradfi(SimpleNamespace(tradfi=world.store), eff)["trades"] if t["signal_ts"] // 1000 > S0 + SNAP * 3 and t["reason"] != "OPEN"]
    state = world.state(sub_id)
    assert len(taken) == 3 and state["closed"] == len(taken)
    assert state["pnl"] == pytest.approx(sum(t["pnl_usd"] for t in taken), rel=1e-9)
    assert state["wins"] == sum(t["pnl_usd"] > 0 for t in taken)


def test_partial_takes_report_each_fill_and_the_remainder(world):
    exits = params()["tradfi"]["exits"]
    exits["long"] = {**exits["long"], "takeCount": "2", "take": "0.5", "take2": "1", "stop": "2"}
    world.subscribe(tradfi={"exits": exits})
    world.notifier.run_once()
    world.api.sent.clear()
    world.feed(130, 4)
    world.notifier.run_once()
    entry, result = world.api.texts
    assert "<b>Тейк 1:</b>" in entry and "<b>Тейк 2:</b>" in entry
    assert result.startswith("✅ <b>ТЕЙК 1 ИЗ 2 · ЛОНГ") or result.startswith("✅ <b>ТЕЙК 2 ИЗ 2 · ЛОНГ")
    assert "Тейк 1 из 2" in result and "Тейк 2 из 2" in result and "Итог сделки" in result


def test_an_old_entry_is_not_sent_and_has_no_results(world):
    world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.feed(130, 4)
    world.clock_value = S0 + SNAP * 4 + notify.FRESH_ENTRY + 60              # сервер проснулся, когда входить уже поздно
    world.notifier.run_once()
    assert world.api.sent == [] and world.state()["positions"] == [] and world.state()["outbox"] == []


# ---------- очередь отправки ----------
def test_telegram_asks_to_wait_and_nothing_is_lost_or_reordered(world):
    world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.api.failures = [TelegramError("Telegram просит подождать", retry_after=30)]
    world.feed(130, 4)
    world.notifier.run_once()
    assert world.api.sent == [] and len(world.state()["outbox"]) == 2 and "Telegram просит подождать" in world.notifier.status(world.user)["errors"]
    world.clock_value += 10
    world.notifier.run_once()
    assert world.api.sent == []                                              # ещё рано: просили подождать 30 секунд
    world.clock_value += 25
    world.notifier.run_once()
    assert titles(world.api)[0].startswith("🟢 <b>ЛОНГ") and titles(world.api)[1].startswith("✅ <b>ТЕЙК") and world.state()["outbox"] == []
    assert world.notifier.status(world.user)["errors"] == []


def test_a_picture_that_telegram_refuses_goes_out_as_text(world):
    world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.api.failures = [TelegramError("Telegram: 400 bad", drop=True)]
    world.feed(130, 4)
    world.notifier.run_once()
    assert world.api.sent[0]["photo"] is None and world.api.sent[0]["text"].startswith("🟢") and len(world.api.sent) == 2


def test_a_broken_renderer_does_not_stop_the_signal(world):
    world.notifier.render = lambda spec: 1 / 0
    world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.feed(130, 4)
    world.notifier.run_once()
    assert world.api.sent[0]["photo"] is None and world.api.sent[0]["text"].startswith("🟢") and "картинка" in world.notifier.errors


def test_an_entry_that_could_not_be_delivered_in_time_expires_with_its_results(world):
    world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.api.failures = [TelegramError("нет связи с Telegram (ConnectError)")] * 3
    world.feed(130, 4)
    world.notifier.run_once()
    assert world.api.sent == [] and len(world.state()["positions"]) == 0 and len(world.state()["outbox"]) == 2         # позиция уже закрыта тейком, сообщения ждут
    world.clock_value += notify.FRESH_ENTRY + 600
    world.notifier.run_once()
    assert world.api.sent == [] and world.state()["outbox"] == []                                            # вход опоздал — сообщать о его итогах тоже нечего
    assert world.state()["closed"] == 1                                                                     # итог в счётчиках остаётся: бэктест эту сделку брал


def test_the_chat_is_closed_to_the_bot(world):
    world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.api.failures = [TelegramError("бот не может написать в этот чат: откройте бота в Telegram и нажмите Start", blocked=True)]
    world.feed(130, 4)
    world.notifier.run_once()
    sub = world.notifier.status(world.user)["subs"][0]
    assert "нажмите Start" in sub["error"] and sub["queued"] == 2 and world.api.sent == []
    calls = world.api.calls
    world.clock_value += 60
    world.notifier.run_once()
    assert world.api.calls == calls                                           # не долбится в закрытый чат каждые десять секунд
    world.clock_value += notify.BLOCKED_PAUSE
    world.notifier.run_once()
    assert len(world.api.sent) == 2 and world.notifier.status(world.user)["subs"][0]["error"] is None


def test_many_news_at_once_come_as_one_summary(world):
    world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    st = world.state()
    world.api.failures = []
    # четыре закрывшиеся позиции за один проход: сводка вместо четырёх сообщений
    positions = []
    for i in range(4):
        positions.append({"id": f"p{i}", "instrument": "gold", "preset": "золото", "source": "average", "side": 1, "time": S0 + 7200, "entry_end": S0 + 7200, "entry": 100.0,
                          "takes": [{"pct": 1.0, "share": 1.0}], "stop_pct": 1.0, "liquidation_pct": 10.0, "breakeven": False, "reverse": False, "weekend_close": False,
                          "fee": 0.1, "margin": 100.0, "size": 1000.0, "sent": 0, "checked": 0})
    state = {**st, "positions": positions}
    world.db.save_tradfi_state(1, state)
    world.feed(130, 4)
    world.notifier.run_once()
    summaries = [t for t in world.api.texts if t.startswith("📋")]
    assert len(summaries) == 1 and "Закрыто позиций: 5" in summaries[0]                 # четыре подставленные и одна настоящая, вошедшая по снимку 4
    assert not any(t.startswith("✅") for t in world.api.texts)


# ---------- пауза, перезапуск, пользователи ----------
def test_pause_stops_new_entries_but_open_positions_are_still_followed(world):
    sub_id = world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.feed(120, 3)
    world.db.pause_tradfi_sub(world.user["id"], sub_id, True)
    world.feed(130, 4)
    world.notifier.run_once()
    assert world.api.sent == []                                              # вход на паузе не присылается
    world.db.pause_tradfi_sub(world.user["id"], sub_id, False)
    world.feed(310, 10)
    world.notifier.run_once()
    assert titles(world.api)[0].startswith("🔴 <b>ШОРТ")                      # после снятия с паузы — только то, что появилось позже
    assert not any("ЛОНГ" in t for t in titles(world.api))


def test_open_positions_are_followed_through_a_pause(world):
    exits = params()["tradfi"]["exits"]
    exits["long"] = {**exits["long"], "take": "5", "stop": "3"}               # позиция живёт долго: тейк далеко, стоп сработает на падении до 96,5
    sub_id = world.subscribe(tradfi={"exits": exits})
    world.notifier.run_once()
    world.api.sent.clear()
    world.feed(130, 4)
    world.notifier.run_once()
    assert len(world.state(sub_id)["positions"]) == 1 and len(world.api.sent) == 1
    world.db.pause_tradfi_sub(world.user["id"], sub_id, True)
    world.feed(490, 16)                                                      # на паузе: новый лонг по снимку 16 не приходит, а итог открытой позиции — приходит
    world.notifier.run_once()
    assert len(world.api.sent) == 2 and world.api.texts[1].startswith("🛑 <b>СТОП-ЛОСС · ЛОНГ") and world.state(sub_id)["positions"] == []


def test_a_restarted_server_continues_without_repeats(world):
    sub_id = world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.feed(130, 4)
    world.notifier.run_once()
    sent = list(world.api.texts)
    again = world.make()                                                     # новый процесс: всё помнится в базе
    again.run_once()
    assert world.api.texts == sent
    world.feed(310, 10)
    again.run_once()
    assert len(world.api.texts) == len(sent) + 2 and world.state(sub_id)["closed"] == 2


def test_without_telegram_nothing_is_sent_and_old_entries_do_not_arrive_later(world):
    world.subscribe()
    world.notifier.run_once()
    world.api.sent.clear()
    world.db.unlink_telegram(world.user["id"])
    world.feed(130, 4)
    world.notifier.run_once()
    assert world.api.sent == [] and "Telegram не привязан" in world.notifier.status(world.user)["subs"][0]["problem"]
    world.db.link_telegram("alice", 777)
    world.clock_value += 60
    world.notifier.run_once()
    assert world.api.sent == [] and world.notifier.status(world.user)["subs"][0]["problem"] is None


def test_disabled_users_get_nothing_and_removing_the_user_removes_the_subscriptions(world):
    world.subscribe()
    world.db.set_disabled("alice", True)
    world.feed(130, 4)
    world.notifier.run_once()
    assert len(world.api.sent) == 0
    world.db.set_disabled("alice", False)
    uid = world.user["id"]
    assert world.db.remove_tradfi_sub(uid, 1) and world.db.tradfi_subs(uid) == []
    world.subscribe("ещё")
    with world.db.conn() as c:
        c.execute("DELETE FROM users WHERE id=?", (uid,))
        assert c.execute("SELECT COUNT(*) FROM tradfi_subs").fetchone()[0] == 0


def test_subscriptions_are_private_to_their_owner(world):
    sub_id = world.subscribe()
    world.db.add_user("bob", "password123")
    bob = world.db.get_user("bob")
    assert world.db.tradfi_subs(bob["id"]) == [] and world.db.tradfi_sub(bob["id"], sub_id) is None
    assert world.db.remove_tradfi_sub(bob["id"], sub_id) is False and world.db.pause_tradfi_sub(bob["id"], sub_id, True) is False
    with pytest.raises(notify.Refused) as e:
        world.notifier.example(bob, sub_id)
    assert e.value.status in (404, 409)
    assert world.db.unique_tradfi_name(world.user["id"], "золото") == "золото 2"


def test_a_problem_in_one_subscription_does_not_stop_the_others(world, monkeypatch):
    world.subscribe("первый")
    world.subscribe("второй")
    world.notifier.run_once()
    world.api.sent.clear()
    world.feed(130, 4)
    original = notify.signals.evaluate

    def flaky(store, instrument, saved, source, fee, since=None, example=False):
        if world.db.tradfi_subs(world.user["id"])[0]["state"]["since"] == since and not getattr(flaky, "done", False):
            flaky.done = True
            raise RuntimeError("сбой расчёта")
        return original(store, instrument, saved, source, fee, since=since, example=example)
    monkeypatch.setattr(notify.signals, "evaluate", flaky)
    world.notifier.run_once()
    subs = {s["name"]: s for s in world.notifier.status(world.user)["subs"]}
    assert subs["первый"]["problem"] == "сбой расчёта" and subs["второй"]["closed"] == 1
    world.notifier.run_once()                                                # следующий проход: подписка починилась сама
    assert world.notifier.status(world.user)["subs"][0]["problem"] is None and world.notifier.status(world.user)["subs"][0]["closed"] == 1


# ---------- пример и проверка связи ----------
def test_the_example_shows_the_last_entry_and_its_result(world):
    world.feed(MINUTES, 144)
    sub_id = world.subscribe()
    world.api.sent.clear()
    assert world.notifier.example(world.user, sub_id) == 2
    entry, result = world.api.sent
    assert entry["photo"].startswith(PNG) and entry["text"].startswith("🧪 <b>ПРИМЕР</b>: прошлый сигнал, не открывать") and "ЛОНГ" in entry["text"]
    assert result["text"].startswith("🧪 <b>ПРИМЕР</b>: итог прошлого сигнала") and "СТОП-ЛОСС" in result["text"] and "По сигналам конфига" not in result["text"]
    assert world.state(sub_id)["positions"] == [] and world.state(sub_id)["closed"] == 0                  # пример не создаёт позиций и не меняет итогов


def test_the_test_message_goes_to_the_users_chat(world):
    world.notifier.test(world.user)
    assert world.api.sent == [{"chat": 777, "text": messages.hello(), "photo": None}]
    world.db.unlink_telegram(world.user["id"])
    with pytest.raises(notify.Refused) as e:
        world.notifier.test(world.user)
    assert e.value.status == 409


def test_one_process_holds_the_lock(tmp_path, world):
    lock = tmp_path / "signals.lock"
    first = world.make(lock_path=str(lock))
    second = notify.TradfiNotifier(world.db, world.store, world.defaults, world.api, lock_path=str(lock))
    assert second.start(background=False) is False and "другой запущенный сервер" in second.off
    first.stop()
    third = notify.TradfiNotifier(world.db, world.store, world.defaults, world.api, lock_path=str(lock))
    assert third.start(background=False) is True
    third.stop()


# ---------- клиент Telegram ----------
def client_for(handler):
    return Telegram(lambda: "123:SECRET", httpx.Client(transport=httpx.MockTransport(handler)))


def test_the_client_sends_messages_and_pictures_and_never_shows_the_token():
    seen = []

    def handler(request):
        seen.append((request.url.path, request.read()))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    api = client_for(handler)
    api.send(5, "<b>привет</b>")
    api.send(5, "подпись", b"\x89PNG-bytes")
    assert seen[0][0] == "/bot123:SECRET/sendMessage" and b"parse_mode" in seen[0][1] and b"is_disabled" in seen[0][1]
    assert seen[1][0] == "/bot123:SECRET/sendPhoto" and b"signal.png" in seen[1][1] and b"PNG-bytes" in seen[1][1]


@pytest.mark.parametrize("status, body, check", [
    (429, {"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 17}}, lambda e: e.retry_after == 17 and not e.drop),
    (403, {"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}, lambda e: e.blocked),
    (400, {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}, lambda e: e.blocked),
    (400, {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"}, lambda e: e.drop and not e.blocked),
    (401, {"ok": False, "error_code": 401, "description": "Unauthorized 123:SECRET"}, lambda e: "SIGNALBOT_TOKEN" in str(e) and "SECRET" not in str(e)),
    (500, {"ok": False, "error_code": 500, "description": "oops 123:SECRET"}, lambda e: "SECRET" not in str(e) and not e.drop)])
def test_the_client_maps_telegram_errors(status, body, check):
    api = client_for(lambda request: httpx.Response(status, json=body))
    with pytest.raises(TelegramError) as e:
        api.send(5, "x")
    assert check(e.value)


def test_a_network_failure_does_not_leak_the_token():
    def handler(request):
        raise httpx.ConnectError("boom https://api.telegram.org/bot123:SECRET/sendMessage", request=request)
    with pytest.raises(TelegramError) as e:
        client_for(handler).send(5, "x")
    assert "SECRET" not in str(e.value) and "ConnectError" in str(e.value)


def test_no_token_is_a_readable_error():
    with pytest.raises(TelegramError) as e:
        Telegram(lambda: "").send(5, "x")
    assert "SIGNALBOT_TOKEN" in str(e.value)


# ---------- адреса API ----------
@pytest.fixture()
def web(tmp_path, monkeypatch):
    make_client(tmp_path, monkeypatch)                                       # окружение и база TradFi; своё приложение — с заглушкой Telegram
    settings = load_settings()
    db = Database(settings.db_file)
    db.add_user("local", "local-password-123")                               # без входа (AUTH_ENABLED=false) все запросы идут от этого пользователя
    db.link_telegram("local", 555)
    api = FakeApi()
    notifier = notify.TradfiNotifier(db, TradfiStore(str(settings.tradfi_db)), settings.defaults, api, pause=lambda seconds: None)
    assert notifier.start(background=False)
    return TestClient(create_app(settings, tradfi_notifier=notifier)), notifier, api, db


def test_api_subscribe_pause_example_test_and_delete(web):
    client, notifier, api, db = web
    status = client.get("/api/tradfi/signals").json()
    assert status["enabled"] is True and status["telegram"] is True and status["subs"] == [] and status["max"] == 10
    r = client.post("/api/tradfi/signals", json={"name": "золото", "params": params()})
    assert r.status_code == 200 and r.json()["id"] == 1 and r.json()["subs"][0]["queued"] == 1
    notifier.run_once()
    assert api.sent[0]["chat"] == 555 and api.sent[0]["text"].startswith("🔔 <b>Сигналы включены</b>")
    assert client.post("/api/tradfi/signals", json={"name": "золото", "params": params()}).status_code == 409
    r = client.post("/api/tradfi/signals", json={"name": "другое", "params": params(entry_mode="deep")})
    assert r.status_code == 422 and "TradFi" in r.json()["detail"]
    assert client.post("/api/tradfi/signals", json={"name": "", "params": params()}).status_code == 422
    r = client.put("/api/tradfi/signals/1", json={"paused": True})
    assert r.status_code == 200 and r.json()["subs"][0]["paused"] is True
    assert client.put("/api/tradfi/signals/99", json={"paused": True}).status_code == 404
    api.sent.clear()
    r = client.post("/api/tradfi/signals/1/example")
    assert r.status_code == 200 and r.json()["sent"] == 2 and api.sent[0]["photo"].startswith(PNG) and api.sent[0]["text"].startswith("🧪")
    assert client.post("/api/tradfi/signals/99/example").status_code == 404
    api.sent.clear()
    assert client.post("/api/tradfi/signals/test").status_code == 200 and api.texts == [messages.hello()]
    assert client.delete("/api/tradfi/signals/1").json()["subs"] == []
    assert client.delete("/api/tradfi/signals/1").status_code == 404


def test_api_reports_telegram_failures_and_a_stopped_notifier(web, tmp_path, monkeypatch):
    client, notifier, api, db = web
    api.failures = [TelegramError("Telegram не принял SIGNALBOT_TOKEN: проверьте его в .env")]
    r = client.post("/api/tradfi/signals/test")
    assert r.status_code == 502 and "SIGNALBOT_TOKEN" in r.json()["detail"]
    db.unlink_telegram(db.get_user("local")["id"])
    r = client.post("/api/tradfi/signals", json={"name": "золото", "params": params()})
    assert r.status_code == 409 and "Telegram не привязан" in r.json()["detail"]
    assert client.get("/api/tradfi/signals").json()["telegram"] is False
    stopped = TestClient(create_app(load_settings()))                          # уведомитель не запущен (нет токена или сервер только поднимается)
    r = stopped.post("/api/tradfi/signals", json={"name": "золото", "params": params()})
    assert r.status_code == 409 and "не запущена" in r.json()["detail"]
    status = stopped.get("/api/tradfi/signals").json()
    assert status["enabled"] is False and status["problem"]
