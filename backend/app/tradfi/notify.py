"""Сигналы режима TradFi в Telegram: входы, которые берёт бэктест по отмеченным конфигам, и чем они кончаются (порт dashboard/notify.py из tradfi_smart).

Работает потоком внутри backend и сам ничего не скачивает: читает базу marketdata.db, которую дописывает автообновление (sync.py), поэтому кредиты 0xArchive на это не тратятся.
Расчёт — тем же движком, что и страница бэктеста (engine.py через signals.py).

Пришёл новый получасовой снимок стакана и минутные свечи дошли до него — полный расчёт конфига: новые входы и позиции по ним. Пришли только новые минутные свечи —
досчитываются позиции, о которых уже сообщено (по уровням из сигнала, правки конфига на них не влияют). Подписка (таблица tradfi_subs) — копия настроек бэктеста на момент
включения; в её состоянии лежат: с какого момента слать входы, открытые позиции, неотправленные сообщения и итоги. Сообщения уходят в чат Telegram пользователя (привязка
командой /link бота), токен бота — SIGNALBOT_TOKEN, тот же, что у бота сигналов и сторожа.
"""
import fcntl
import logging
import re
import threading
import time
import uuid

from ..db import DbError
from ..schemas import BacktestParams
from ..service import ParamError, effective_params
from . import chart, messages, signals
from .schema import instrument_of
from .service import SOURCE_LABELS, fee_percent, saved_settings
from .telegram import TelegramError

log = logging.getLogger("tradfi.signals")
PERIOD = 10             # сек между проходами
FRESH_ENTRY = 45 * 60   # сек: вход старше этого не присылается — открывать по нему уже поздно (позиция по нему не ведётся)
CAPTION = 1024          # предел подписи к картинке в Telegram
REMEMBERED = 500        # о стольких последних входах помнится, что они уже отправлены
QUEUE = 100             # неотправленных сообщений по подписке хранится не больше
BLOCKED_PAUSE = 300     # сек: бот не может писать в чат — повторять не чаще, чем раз в 5 минут
MISSING_DAYS = 14       # позиция, свечи входа которой так и не нашлись в базе, через столько дней забывается
NO_CHAT = "Telegram не привязан: напишите боту /link, он пришлёт код, и введите его в профиле"


class Refused(Exception):
    """Отказ на действие со страницы: статус ответа и понятный текст."""

    def __init__(self, status, text):
        super().__init__(text)
        self.status = status


def new_state(latest, now):
    """Начальное состояние подписки: входы присылаются только после включения."""
    return {"since": latest or now, "processed": latest or 0, "positions": [], "outbox": [], "sent": [], "turns": {}, "closed": 0, "wins": 0, "pnl": 0.0,
            "problem": None, "fault": None, "error": None, "retry_at": 0}


class TradfiNotifier:
    def __init__(self, db, store, defaults, api, lock_path=None, render=chart.render, clock=time.time, pause=time.sleep, max_subs=10, period=PERIOD):
        self.db, self.store, self.defaults, self.api = db, store, defaults, api
        self.lock_path, self.render, self.clock, self.pause = lock_path, render, clock, pause
        self.max_subs, self.period = max_subs, period
        self.lock = threading.RLock()
        self.wake, self.halt = threading.Event(), threading.Event()
        self.off = "отправка сигналов не запущена"      # почему не работает; пусто — работает
        self.errors = {}                                # где -> что не так (общее для всех: токен, связь); пропадает после удачной попытки
        self.resume_at = 0                              # до этого времени Telegram просит не писать
        self.bot = (None, 0)                            # имя бота и до какого времени не спрашивать снова
        self.thread = self.lock_file = None
        self.states = {}

    # ---------- запуск ----------
    def start(self, background=True):
        if not self.api.token():
            self.off = "в окружении backend не задан SIGNALBOT_TOKEN (токен бота, который привязывает Telegram командой /link)"
            return False
        if self.lock_path:
            try:
                self.lock_file = open(self.lock_path, "w")
                fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.off = "сигналы уже отправляет другой запущенный сервер"
                return False
        self.off = ""
        if background:
            self.thread = threading.Thread(target=self.loop, daemon=True, name="tradfi-signals")
            self.thread.start()
        return True

    def stop(self):
        self.halt.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=5)
        if self.lock_file:
            self.lock_file.close()
            self.lock_file = None

    def loop(self):
        while not self.halt.is_set():
            try:
                self.run_once()
            except Exception as e:             # один неудачный проход не должен останавливать отправку
                self.fail("проход", e)
            self.wake.wait(self.period)
            self.wake.clear()

    def fail(self, where, error):
        text = str(error) or type(error).__name__
        if self.errors.get(where) != text:
            log.warning("сигналы TradFi, %s: %s", where, text)
        self.errors[where] = text

    # ---------- проход ----------
    def run_once(self):
        """Один проход: расчёт по каждой подписке и отправка очереди. Возвращает число подписок, по которым считали."""
        done = 0
        with self.lock:
            self.states = {}                    # состояние данных инструмента читается один раз за проход, сколько бы конфигов по нему ни отслеживалось
            self.refresh_bot()
            for sub, chat, off in self.db.tradfi_subs_all():
                if off:
                    continue
                try:
                    self.process(sub, chat)
                    done += 1
                except Exception as e:         # сломанная подписка не мешает остальным
                    text = str(e.args[0] if isinstance(e, KeyError) and e.args else e) or type(e).__name__
                    if sub["state"].get("fault") != text:
                        log.warning("сигналы TradFi, «%s»: %s", sub["name"], text, exc_info=not isinstance(e, (ParamError, KeyError, FileNotFoundError)))
                    sub["state"]["fault"] = text
                    self.save(sub)
            self.flush()
        return done

    def save(self, sub):
        self.db.save_tradfi_state(sub["id"], sub["state"])

    def coin(self, instrument):
        return self.store.info(instrument)["coin"]

    def setup_of(self, params):
        """(инструмент, стакан, настройки движка, комиссия в % за вход и выход) по сохранённым настройкам бэктеста; ParamError с понятным текстом, если по ним считать нельзя."""
        try:
            eff = effective_params(self.defaults, BacktestParams(**params))
        except ValueError as e:
            raise ParamError(f"настройки не читаются: {e}") from None
        if eff.get("entry_mode") != "tradfi":
            raise ParamError("сигналы в Telegram есть только у режима входа «TradFi»")
        instrument = instrument_of(eff.get("symbol"))
        if not instrument:
            raise ParamError("выберите инструмент TradFi: XYZ100, SP500, SILVER, CL или GOLD")
        info = self.store.info(instrument)
        if not info["ready"]:
            raise ParamError(f"по инструменту {instrument} в базе нет данных: нужны минутные свечи и стакан")
        tf = eff.get("tradfi")
        source = (tf.get("source") if isinstance(tf, dict) else None) or self.store.default_source(instrument)
        if source not in info["sources"]:
            raise ParamError(f"нет данных стакана «{SOURCE_LABELS.get(source, source)}»: доступны {', '.join(info['sources'])}")
        return instrument, source, saved_settings(eff, source), fee_percent(eff["fee"])

    def process(self, sub, chat):
        st = sub["state"]
        setup = self.setup_of(sub["params"])
        st["fault"] = None
        instrument, source = setup[0], setup[1]
        if instrument not in self.states:
            self.states[instrument] = self.store.status(instrument)
        status = self.states[instrument]
        minute, latest = status["candles_until"], status["book_until"].get(source)
        if minute is None:
            return
        if not chat:
            # писать некуда: считать нечего, а когда чат появится, прошлые входы не нужны
            st["problem"] = NO_CHAT
            st["since"], st["processed"] = latest or st["since"], latest or st["processed"]
            return self.save(sub)
        if st.get("problem") == NO_CHAT:
            st["problem"] = None
        paused = sub["paused"]
        if paused and not st["positions"]:
            st["since"], st["processed"] = latest or st["since"], latest or st["processed"]
            return self.save(sub)
        new = latest is not None and minute >= latest and latest > st["processed"]
        if new:
            self.full(sub, setup, minute, latest, paused)
        else:
            self.track(sub, setup, minute, st["processed"])
        self.save(sub)

    def full(self, sub, setup, minute, latest, paused):
        """Новый снимок стакана: полный расчёт конфига — новые входы и позиции по ним, свежие моменты разворотов для открытых позиций."""
        st = sub["state"]
        instrument, source, saved, fee = setup
        # на паузе новые входы не нужны: пересчёт идёт ради разворотов у открытых позиций
        since = latest if paused else st["since"]
        found = signals.evaluate(self.store, instrument, saved, source, fee, since=since)
        coin = self.coin(instrument)
        st["problem"] = found["problem"]
        st["processed"] = latest
        if paused:
            st["since"] = latest
        if found["problem"]:
            return
        st["turns"] = found["turns"]
        for signal in found["signals"]:
            key = f"{signal['side']}|{signal['time']}"
            # минутные свечи ещё не дошли до времени сигнала — цена входа может быть не та
            if signal["time"] <= since or signal["time"] > found["now"] or key in st["sent"] or self.clock() - signal["time"] > FRESH_ENTRY:
                continue
            position = signals.position_of(signal, instrument, sub["name"], source)
            st["positions"].append(position)
            st["sent"] = [*st["sent"], key][-REMEMBERED:]
            spec = {"coin": coin, **{k: signal[k] for k in ("side", "entry", "takes", "stop", "candles")}}
            self.queue(st, messages.entry({**signal, "source": source}, coin, sub["name"], current=found["price"]), chart=spec,
                       expires=signal["time"] + FRESH_ENTRY, position=position["id"])
        self.track(sub, setup, minute, found["latest"] or latest)

    def track(self, sub, setup, minute, known):
        """Досчитывает позиции, о которых сообщено, по минутным свечам: исполнения превращаются в сообщения об итогах."""
        st = sub["state"]
        due = [p for p in st["positions"] if p["checked"] < minute]
        if not due:
            return
        m = self.store.minutes(setup[0])
        results = [signals.follow(m, p, st["turns"], self.clock(), known) for p in due]
        by_id = {p["id"]: p for p in st["positions"]}
        news = []
        for found in results:
            position = by_id[found["id"]]
            if found.get("missing"):
                if minute - position["entry_end"] > MISSING_DAYS * 86400:       # свечей входа в базе так и нет — позиция не досчитается никогда
                    st["positions"].remove(position)
                continue
            position["checked"] = minute
            fresh = found["fills"][position["sent"]:]
            if not fresh:
                continue
            position["sent"] = len(found["fills"])
            news.append({"position": position, "fills": fresh, "all": found["fills"], "closed": found["closed"], "ambiguous": found["ambiguous"]})
        for item in news:
            if item["closed"]:
                realized = sum(fill["pnl"] for fill in item["all"])
                st["closed"] += 1
                st["wins"] += realized > 0
                st["pnl"] += realized
                st["positions"].remove(item["position"])
        news.sort(key=lambda item: item["fills"][-1]["time"])
        coin = self.coin(setup[0])
        if len(news) > messages.DETAILED:
            self.queue(st, messages.summary(news, coin, sub["name"], st))
        else:
            for item in news:
                self.queue(st, messages.result(item, coin, sub["name"], st), position=item["position"]["id"])

    # ---------- очередь ----------
    def queue(self, st, text, chart=None, expires=None, position=None):
        st["outbox"] = [*st["outbox"], {"id": uuid.uuid4().hex[:12], "text": text, "chart": chart, "expires": expires, "position": position}][-QUEUE:]

    def flush(self):
        """Отправляет очереди по порядку; при отказе сообщение остаётся ждать следующего прохода."""
        for sub, chat, off in self.db.tradfi_subs_all():
            st = sub["state"]
            if off or not chat or not st["outbox"] or self.clock() < st.get("retry_at", 0):
                continue
            while st["outbox"]:
                if self.clock() < self.resume_at:
                    return
                item = st["outbox"][0]
                if item["expires"] and self.clock() > item["expires"]:
                    # опоздавший вход не присылается, а значит, и итогов по нему не будет
                    st["positions"] = [p for p in st["positions"] if p["id"] != item["position"]]
                    st["outbox"] = [o for o in st["outbox"] if o["id"] != item["id"] and o["position"] != item["position"]]
                    self.save(sub)
                    continue
                photo = None
                if item["chart"] and len(re.sub(r"<[^>]+>", "", item["text"])) <= CAPTION:
                    try:
                        photo = self.render(item["chart"])
                        self.errors.pop("картинка", None)
                    except Exception as e:      # без картинки сигнал всё равно нужен
                        self.fail("картинка", e)
                try:
                    self.api.send(chat, item["text"], photo)
                    self.errors.pop("отправка", None)
                    st["error"] = None
                except TelegramError as e:
                    if e.drop and photo:
                        item["chart"] = None    # не приняли с картинкой — уйдёт текстом
                        self.save(sub)
                        continue
                    if e.blocked:
                        st["error"], st["retry_at"] = str(e), self.clock() + BLOCKED_PAUSE
                        self.save(sub)
                        break
                    self.fail("отправка", e)
                    if not e.drop:
                        self.resume_at = self.clock() + e.retry_after
                        return
                    st["error"] = f"сообщение не принято Telegram и пропущено: {e}"
                st["outbox"].pop(0)
                self.save(sub)
                self.pause(1)                   # не чаще сообщения в секунду

    def refresh_bot(self):
        name, retry = self.bot
        if self.off or name is not None or self.clock() < retry:
            return
        try:
            name = self.api.call("getMe").get("username")
            self.errors.pop("бот", None)
        except TelegramError as e:
            self.errors["бот"] = str(e)
        self.bot = (name, self.clock() + 60)

    # ---------- действия со страницы ----------
    def require(self):
        if self.off:
            raise Refused(409, self.off)

    def chat_of(self, user):
        chat = (self.db.get_user(user["id"]) or user).get("telegram_id")       # свежее значение: в сессии могли привязать или отвязать Telegram
        if not chat:
            raise Refused(409, NO_CHAT)
        return chat

    def sub_of(self, user, sub_id):
        sub = self.db.tradfi_sub(user["id"], sub_id)
        if sub is None:
            raise Refused(404, "Такого конфига в списке нет")
        return sub

    def subscribe(self, user, name, params):
        """Включает сигналы по настройкам бэктеста TradFi; присылаются только входы после включения. Возвращает id подписки."""
        self.require()
        chat = self.chat_of(user)
        try:
            parsed = BacktestParams(**params).model_dump(mode="json", exclude_unset=True)
            setup = self.setup_of(parsed)
        except (ParamError, ValueError, TypeError) as e:
            raise Refused(422, str(e)) from None
        except KeyError as e:
            raise Refused(422, str(e.args[0])) from None
        except FileNotFoundError as e:
            raise Refused(409, f"База TradFi недоступна: {e}") from None
        instrument, source, saved, fee = setup
        found = signals.evaluate(self.store, instrument, saved, source, fee)       # заодно проверка, что по настройкам вообще бывают входы
        if found["problem"]:
            raise Refused(422, found["problem"])
        latest = self.store.status(instrument)["book_until"].get(source)
        state = new_state(latest, self.clock())
        self.queue(state, messages.welcome({**found, "source": source}, self.coin(instrument), name.strip()))
        try:
            sub_id = self.db.add_tradfi_sub(user["id"], name, instrument, parsed, state, self.max_subs)
        except DbError as e:
            raise Refused(409, str(e)) from None
        log.info("сигналы TradFi: пользователь %s включил «%s» (%s), чат %s", user["id"], name, instrument, chat)
        self.wake.set()
        return sub_id

    def example(self, user, sub_id):
        """Сразу присылает последний вход конфига и его итог, чтобы увидеть, как это выглядит."""
        self.require()
        chat = self.chat_of(user)
        sub = self.sub_of(user, sub_id)
        try:
            instrument, source, saved, fee = self.setup_of(sub["params"])
        except (ParamError, KeyError, FileNotFoundError) as e:
            raise Refused(422, str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e)) from None
        found = signals.evaluate(self.store, instrument, saved, source, fee, example=True)
        if not found["signals"]:
            raise Refused(404, found["problem"] or "По этому конфигу не было ни одного входа")
        signal, coin = found["signals"][-1], self.coin(instrument)
        try:
            photo = self.render({"coin": coin, **{k: signal[k] for k in ("side", "entry", "takes", "stop", "candles")}})
        except Exception as e:
            self.fail("картинка", e)
            photo = None
        self.api.send(chat, messages.entry({**signal, "source": source}, coin, sub["name"], example=True), photo)
        sent = 1
        if signal["fills"]:
            item = {"position": signals.position_of(signal, instrument, sub["name"], source), "fills": signal["fills"], "all": signal["fills"], "closed": signal["closed"],
                    "ambiguous": False}
            self.api.send(chat, messages.result(item, coin, sub["name"], {}, example=True))
            sent += 1
        self.errors.pop("отправка", None)
        return sent

    def test(self, user):
        self.require()
        self.api.send(self.chat_of(user), messages.hello())
        self.errors.pop("отправка", None)

    def status(self, user):
        subs = []
        for sub in self.db.tradfi_subs(user["id"]):
            st = sub["state"]
            try:
                coin = self.coin(sub["instrument"])
            except (KeyError, FileNotFoundError):
                coin = sub["instrument"]
            subs.append({"id": sub["id"], "name": sub["name"], "instrument": sub["instrument"], "coin": coin, "paused": sub["paused"], "closed": st["closed"], "wins": st["wins"],
                         "pnl": st["pnl"], "open": len(st["positions"]), "queued": len(st["outbox"]), "problem": st.get("fault") or st.get("problem"), "error": st.get("error"), "created": sub["created"]})
        return {"enabled": not self.off, "problem": self.off or None, "bot": None if self.off else self.bot[0], "telegram": bool((self.db.get_user(user["id"]) or user).get("telegram_id")), "max": self.max_subs,
                "errors": list(dict.fromkeys(self.errors.values())), "subs": subs}
