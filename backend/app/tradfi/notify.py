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

from ..db import TRADFI_EXCHANGES, DbError, is_hl
from ..schemas import BacktestParams
from ..timing import timings
from ..service import ParamError, effective_params
from . import autotrade, chart, messages, signals, tickers
from . import engine as E
from .schema import instrument_of
from .service import SOURCE_LABELS, fee_percent, saved_settings
from .telegram import TelegramError
from ..trading import EXCHANGE_LABELS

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
    return {"since": latest or now, "processed": latest or 0, "positions": [], "outbox": [], "sent": [], "turns": {}, "trades": [], "closed": 0, "wins": 0, "pnl": 0.0,
            "problem": None, "fault": None, "error": None, "retry_at": 0}


class TradfiNotifier:
    def __init__(self, db, store, defaults, api, lock_path=None, render=chart.render, clock=time.time, pause=time.sleep, max_subs=10, period=PERIOD, auto=None):
        self.db, self.store, self.defaults, self.api = db, store, defaults, api
        self.auto = auto                                # автоторговля по сигналам (autotrade.AutoTrader); None — только сообщения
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
                    with timings.measure("tradfi.notify.process", config=sub["name"]):
                        self.process(sub, chat)
                    done += 1
                except Exception as e:         # сломанная подписка не мешает остальным
                    text = str(e.args[0] if isinstance(e, KeyError) and e.args else e) or type(e).__name__
                    if sub["state"].get("fault") != text:
                        log.warning("сигналы TradFi, «%s»: %s", sub["name"], text, exc_info=not isinstance(e, (ParamError, KeyError, FileNotFoundError)))
                    sub["state"]["fault"] = text
                    self.save(sub)
            with timings.measure("tradfi.notify.flush"):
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
        saved = saved_settings(eff, source)
        if any(E.parse_value((e or {}).get("breakevenMove")) not in (None, 0) for e in (saved["trade"].get("exits") or {}).values()):
            raise ParamError("«В безубыток после движения» пока работает только в бэктесте: сигналы в Telegram и автоторговля стоп по движению цены не переносят (только после 1-го тейка) — уберите это поле в выходах лонга и шорта")
        if any((c or {}).get("cross") not in (None, "level") for s in saved["signals"] for c in ((s or {}).get("conditions") or [])):
            raise ParamError("«При пересечении порога (вверх / вниз)» в условиях сигнала пока работает только в бэктесте: сигналы в Telegram и автоторговля входят по уровню, и вход шёл бы не там, где в расчёте — поставьте у всех условий «по уровню»")
        return instrument, source, saved, fee_percent(eff["fee"])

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
        managed = bool(autotrade.AutoTrader.live(st.get("trades") or []))              # по конфигу есть позиции на бирже: вести их надо и без Telegram, и на паузе
        if not chat:
            # писать некуда: новых входов нет, а когда чат появится, прошлые входы не нужны
            st["problem"] = NO_CHAT
            if not managed:
                st["since"], st["processed"] = latest or st["since"], latest or st["processed"]
                return self.save(sub)
        elif st.get("problem") == NO_CHAT:
            st["problem"] = None
        paused = sub["paused"] or not chat
        if paused and not st["positions"] and not managed:
            st["since"], st["processed"] = latest or st["since"], latest or st["processed"]
            return self.save(sub)
        new = latest is not None and minute >= latest and latest > st["processed"]
        with timings.measure("tradfi.notify.full" if new else "tradfi.notify.track", config=sub["name"]):
            news = self.full(sub, setup, minute, latest, paused) if new else self.track(sub, setup, minute, st["processed"])
        with timings.measure("tradfi.notify.auto", config=sub["name"]):                  # действия на биржах: чтение позиций и ордеров, отправка ордеров
            self.run_auto(sub, setup, news)
        self.save(sub)

    def run_auto(self, sub, setup, news):
        """Автоторговля: исполнения расчёта -> действия на биржах, входы по новым сигналам, сверка закрытых по расчёту позиций."""
        st = sub["state"]
        if self.auto is None or not (news or st.get("trades")):
            return
        m = self.store.minutes(setup[0])
        self.auto.step(sub, st, news or [], m.c[-1] if len(m) else None, self.coin(setup[0]), lambda text: self.queue(st, text), checkpoint=lambda: self.save(sub))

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
            return []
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
            trade = self.auto.new_trade(sub, position, signal, self.store.info(instrument)["max_leverage"], found["price"]) if self.auto else None
            if trade:
                st.setdefault("trades", []).append(trade)
        return self.track(sub, setup, minute, found["latest"] or latest)

    def track(self, sub, setup, minute, known):
        """Досчитывает позиции, о которых сообщено, по минутным свечам: исполнения превращаются в сообщения об итогах."""
        st = sub["state"]
        due = [p for p in st["positions"] if p["checked"] < minute]
        if not due:
            return []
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
            order = found.get("order")
            event = None                                  # ордер на вход лимиткой сменил состояние (исполнился, не исполнился за срок, снят обратным сигналом)
            if order and order["state"] != position.get("order"):
                position["order"] = order["state"]
                event = order if order["state"] != "pending" else None
                if order["state"] == "filled":
                    position["entry"], position["opened"] = order["price"], order["time"]          # дальше позиция ведётся от цены исполнения
            fresh = found["fills"][position["sent"]:]
            if not fresh and not event:
                continue
            position["sent"] = len(found["fills"])
            news.append({"position": position, "fills": fresh, "all": found["fills"], "closed": found["closed"], "ambiguous": found["ambiguous"], **({"order": event} if event else {})})
        for item in news:
            if item["closed"]:
                st["positions"].remove(item["position"])
                if (item.get("order") or {}).get("state") in ("expired", "cancelled"):
                    continue                              # ордер не исполнился: позиции не было, в итоги конфига это не идёт
                realized = sum(fill["pnl"] for fill in item["all"])
                st["closed"] += 1
                st["wins"] += realized > 0
                st["pnl"] += realized
        news.sort(key=lambda item: item["fills"][-1]["time"] if item["fills"] else (item.get("order") or {}).get("time") or self.clock())
        coin = self.coin(setup[0])
        for item in news:
            if item.get("order"):
                self.queue(st, messages.limit_event(item, coin, sub["name"]), position=item["position"]["id"])
        with_fills = [item for item in news if item["fills"]]
        if len(with_fills) > messages.DETAILED:
            self.queue(st, messages.summary(with_fills, coin, sub["name"], st))
        else:
            for item in with_fills:
                self.queue(st, messages.result(item, coin, sub["name"], st), position=item["position"]["id"])
        return news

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
                    # опоздавший вход не присылается, а значит, и итогов по нему не будет; если по позиции торгуют на бирже, её расчёт ведётся дальше (безубыток, закрытие по развороту)
                    if any(t["id"] == item["position"] for t in autotrade.AutoTrader.live(st.get("trades") or [])):
                        st["outbox"] = [o for o in st["outbox"] if o["id"] != item["id"]]
                        self.save(sub)
                        continue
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
        found = signals.evaluate(self.store, instrument, saved, source, fee, since=float("inf"))       # заодно проверка настроек и сводка для приветствия; описывать входы прошлого не нужно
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

    # ---------- автоторговля: настройки и проверки со страницы ----------
    def exchanges_of(self, user):
        """Биржи для страницы: подключён ли счёт (без него автоторговля — симуляция в журнале), боевой он или тестовый. Дополнительные счета Hyperliquid — только подключённые."""
        accounts = {a["exchange"]: a for a in self.db.list_exchange_accounts(user["id"])}
        out = []
        for name in TRADFI_EXCHANGES:
            acc = accounts.get(name)
            if acc is None and is_hl(name) and name != "hyperliquid":
                continue
            out.append({"name": name, "label": EXCHANGE_LABELS.get(name, name), "connected": acc is not None, "testnet": bool(acc and acc.get("testnet")), "net": (acc or {}).get("net"),
                        "copy": name == "blofin" and self._is_copy(acc)})
        return out

    def _is_copy(self, acc):
        """Подключён ключ счёта лид-трейдера BloFin (Copy Trading): флаг лежит внутри зашифрованного ключа."""
        if not acc:
            return False
        from ..blofin import unpack_copy
        from ..secrets_store import SecretError, decrypt
        try:
            return unpack_copy(decrypt(acc["key_enc"], self.db.path))
        except SecretError:
            return False

    def trades_of(self, sub):
        """Открытые по конфигу сделки на биржах: что сейчас происходит с позицией на каждой бирже."""
        return [{"time": t["time"], "side": t["side"], "ex": {ex: r["status"] for ex, r in t["ex"].items()}, "closed": t["closed_at"] is not None}
                for t in autotrade.AutoTrader.live(sub["state"].get("trades") or [])]

    def set_auto(self, user, sub_id, exchange, patch):
        """Настройки автоторговли конфига на одной бирже: open (открывать по сигналам), base ('config' | 'account'), trade_pct и leverage (своё для биржи; None — как в конфиге), stack (позиций конфига по одному тикеру на бирже; 1 — одна),
        foreign (игнорировать позиции по тикеру, которые бот не вёл, и входить рядом с ними в ту же сторону)."""
        sub = self.sub_of(user, sub_id)
        if exchange not in TRADFI_EXCHANGES:
            raise Refused(422, "Неизвестная биржа")
        clean = {}
        if "base" in patch:
            if patch["base"] not in self.db.AUTO_BASES:
                raise Refused(422, "База размера: «config» (депозит конфига) или «account» (капитал счёта)")
            clean["base"] = patch["base"]
        for key, top in (("trade_pct", 100.0), ("leverage", 100.0)):
            if key in patch:
                v = patch[key]
                if v is not None and not (isinstance(v, (int, float)) and 0 < v <= top):
                    raise Refused(422, f"{'Доля сделки' if key == 'trade_pct' else 'Плечо'}: число больше 0 и не больше {top:g} (пусто — как в конфиге)")
                clean[key] = v
        if "stack" in patch:
            cap = autotrade.stack_cap()
            v = patch["stack"]
            if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= cap:
                raise Refused(422, f"Позиций по тикеру: целое число от 1 до {cap} (1 — одна, как раньше; предел задаёт TRADFI_AUTO_MAX_STACK)")
            clean["stack"] = v
        if "foreign" in patch:
            if not isinstance(patch["foreign"], bool):
                raise Refused(422, "Игнорировать чужие позиции: да или нет")
            clean["foreign"] = patch["foreign"]
        if patch.get("open"):
            if not autotrade.enabled():
                raise Refused(409, "Автоторговля TradFi выключена на сервере (TRADFI_AUTOTRADE=false)")
            if not self.db.get_user(user["id"]).get("telegram_id"):
                raise Refused(409, "Автоторговля присылает сообщения о каждом действии в Telegram: " + NO_CHAT)
            try:
                tickers.trade_symbol(sub["instrument"], exchange)
            except tickers.NoTicker as e:
                raise Refused(422, f"{e}: на {EXCHANGE_LABELS.get(exchange, exchange)} торговать этим инструментом нельзя")
            clean["open"] = True
        elif "open" in patch:
            clean["open"] = False
        new = self.db.set_tradfi_auto(user["id"], sub_id, exchange, **clean)
        log.info("автоторговля TradFi: пользователь %s, конфиг «%s», %s: %s", user["id"], sub["name"], exchange, new)
        return new

    def removal_blocker(self, user, sub_id):
        """Почему конфиг нельзя убрать без подтверждения: по нему открыты позиции или стоят лимитные входы на биржах, и без конфига их некому вести (безубыток, закрытие по развороту
        и перед выходными; снятие и защита исполнившегося ордера)."""
        sub = self.sub_of(user, sub_id)
        live = [(ex, r["status"]) for t in autotrade.AutoTrader.live(sub["state"].get("trades") or []) for ex, r in t["ex"].items() if r["status"] in ("open", "closing", "opening", "working")]
        if not live:
            return None
        names = ", ".join(sorted({EXCHANGE_LABELS.get(ex, ex) for ex, _ in live}))
        orders = any(status == "working" for _, status in live)
        return (f"По конфигу открыты позиции или стоят лимитные ордера на биржах ({names}): без конфига бот перестанет вести их — переносить стоп в безубыток и закрывать по развороту и перед выходными"
                + ("; лимитный ордер не будет снят по сроку, а исполнившись, останется без стопа и тейков" if orders else "")
                + ". Стоп и тейки открытых позиций на бирже останутся.")

    def drop_orders(self, user, sub_id):
        """Перед удалением конфига: снимает ждущие лимитные входы на биржах (исполнившись без конфига, они остались бы без стопа и тейков). Не снялся — остаётся в списке, о нём сообщат."""
        sub = self.sub_of(user, sub_id)
        if self.auto is None:
            return 0
        chat = (self.db.get_user(user["id"]) or user).get("telegram_id")
        coin = self.coin(sub["instrument"])
        trades = sub["state"].get("trades") or []
        sent = []

        def say(text):
            sent.append(text)
        for t in trades:
            for ex, rec in t["ex"].items():
                if rec["status"] == "working":
                    self.auto.drop_order(sub, t, ex, rec, "конфиг удалён", coin, say)
        if chat:
            for text in sent:
                try:
                    self.api.send(chat, text)
                except TelegramError as e:
                    self.fail("отправка", e)
        return len(sent)

    def tickers_report(self, user, check=False):
        """Таблица тикеров инструментов по биржам; check=True — ещё и спрашивает рынки у подключённых счетов (есть ли контракт, цена, максимум плеча)."""
        exchanges = [e for e in self.exchanges_of(user) if e["connected"] or e["name"] in ("hyperliquid", "bybit", "upscale", "blofin", "risex")]
        table = tickers.table()
        rows = []
        for name in table:
            try:
                coin = self.coin(name)
            except (KeyError, FileNotFoundError):
                coin = name
            row = {"instrument": name, "coin": coin, "ex": {}}
            for e in exchanges:
                ex = e["name"]
                try:
                    shown, symbol = tickers.label(name, ex), tickers.trade_symbol(name, ex)
                except tickers.NoTicker:
                    row["ex"][ex] = {"ticker": None, "check": None}
                    continue
                result = None
                if check and e["connected"] and self.auto is not None:
                    try:
                        result = self.auto.adapter_for(user["id"], ex).check_symbol(symbol)
                    except Exception as err:                          # одна биржа не отвечает — остальные проверяются
                        result = {"ok": None, "note": str(err)[:200]}
                row["ex"][ex] = {"ticker": shown, "check": result}
            rows.append(row)
        return {"exchanges": exchanges, "rows": rows}

    def status(self, user):
        subs = []
        for sub in self.db.tradfi_subs(user["id"]):
            st = sub["state"]
            try:
                coin = self.coin(sub["instrument"])
            except (KeyError, FileNotFoundError):
                coin = sub["instrument"]
            subs.append({"id": sub["id"], "name": sub["name"], "instrument": sub["instrument"], "coin": coin, "paused": sub["paused"], "closed": st["closed"], "wins": st["wins"],
                         "pnl": st["pnl"], "open": len(st["positions"]), "queued": len(st["outbox"]), "problem": st.get("fault") or st.get("problem"), "error": st.get("error"), "created": sub["created"],
                         "auto": sub["auto"], "trades": self.trades_of(sub), "tickers": {ex: self._ticker(sub["instrument"], ex) for ex in TRADFI_EXCHANGES}})
        return {"enabled": not self.off, "problem": self.off or None, "bot": None if self.off else self.bot[0], "telegram": bool((self.db.get_user(user["id"]) or user).get("telegram_id")), "max": self.max_subs,
                "errors": list(dict.fromkeys(self.errors.values())), "subs": subs, "auto_enabled": self.auto is not None and autotrade.enabled(), "exchanges": self.exchanges_of(user)}

    @staticmethod
    def _ticker(instrument, exchange):
        try:
            return tickers.label(instrument, exchange)
        except tickers.NoTicker:
            return None
