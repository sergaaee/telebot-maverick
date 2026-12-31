"""Ядро бота (без привязки к aiogram): пользователи, их конфиги, команды, цикл проверки новых сигналов и рассылка.

Многопользовательская модель: Telegram-аккаунт привязывается к пользователю сайта по одноразовому коду (/link КОД). У каждого
пользователя свои конфиги (таблица configs в SQLite), сигналы по ним приходят только владельцу. Данные рынка (история отчётов,
свечи) общие: одинаковые расчёты в одном цикле выполняются один раз."""
import json
import logging
import os
import threading
import time
from html import escape as esc

from app import portfolio_guards
from app.db import EXCHANGES, HL_SLOTS, DbError, hl_slot, is_hl

from . import formatting as fm
from .configs import ConfigError, import_configs
from . import legs
from app.core import backtest
from app import digest as digest_mod, exporter, manage, report as report_mod
from app.monitor import cached_result
from app.service import ParamError
from app.secrets_store import SecretError, encrypt
from app.tradelog import read_tail, trade_error, trade_log
from app.trading import EXCHANGE_LABELS, adapter_for, adapters_for, forget_adapter, mask_address, verify_bybit, verify_hyperliquid
from app.blofin import KEY_RE as BLOFIN_KEY, PASS_RE as BLOFIN_PASS, SECRET_RE as BLOFIN_SECRET, NETS as BF_NETS, pack_secret, verify_blofin
from app.risex import verify_risex
from app.upscale import ACCOUNT_TYPES as UP_TYPES, verify_upscale

from app.trading import BYBIT_KEY

from .engine import AtrUnavailable, Cancelled, EvalError, fingerprint
from .ui import EXC_CODE, MonitorUI
from .transport import TelegramError

log = logging.getLogger("signalbot")
FILL_CHECK_SEC = 300

LINK_TRIES, LINK_WINDOW = 5, 600.0


def entry_kw(ad, entry):
    """У бирж с позициями «по ордеру» (BloFin copy trading) позиция — это ордер входа: стоп и тейки лимитного входа ставятся именно ей. У остальных — без параметра."""
    return {"entry": entry} if getattr(ad, "by_order", False) and entry else {}


class SignalService:
    def __init__(self, settings, tg, db, engine, bsettings, sync=None, clock=time.time):
        self.s, self.tg, self.db, self.engine, self.b, self.sync, self.clock = settings, tg, db, engine, bsettings, sync, clock
        self._fp = {}                       # id конфига -> отпечаток файлов истории на момент последнего расчёта
        self._cycle_lock = threading.Lock()
        self._link_tries = {}
        self._cancel = set()                # пользователи, нажавшие /cancel: их текущий подсчёт прерывается
        self._force = set()                 # пользователи, запросившие /check
        self._wake = threading.Event()
        self._stop = threading.Event()
        self.last_cycle = None
        self.ui = MonitorUI(self)
        self._retry_ids = {(r["config_id"], r["exchange"]) for r in db.list_retries()}      # входы, которые не удались до перезапуска: повторяются при первой проверке конфига
        self._hl = {}                       # user_id -> шаг подключения Hyperliquid (ждём адрес кошелька / ключ API-кошелька)
        self._by = {}                       # user_id -> шаг подключения Bybit (ждём API-ключ / секрет)
        self._up = {}                       # user_id -> шаг подключения Upscale (ждём API-ключ, затем выбор счёта); ключ живёт только в памяти до выбора счёта
        self._rx = {}                       # user_id -> шаг подключения RISEx (ждём адрес аккаунта, затем ключ API-кошелька); только для TradFi
        self._bf = {}                       # user_id -> шаг подключения BloFin (ждём API-ключ, секрет, passphrase)
        self._sl_err = {}                   # (конфиг, биржа) -> (текст, время) последней ошибки синхронизации стопа: не повторять сообщение каждые 5 минут
        self._gone = {}                     # (конфиг, биржа, ордер) -> [с какого времени лимитки нет среди активных, а позиции не видно; предупредили ли]

    # ---------------- отправка ----------------
    def send(self, chat, text, keyboard=None):
        try:
            self.tg.send_message(chat, text, keyboard=keyboard) if keyboard else self.tg.send_message(chat, text)
        except TelegramError as e:
            log.warning("не удалось отправить в %s: %s", chat, e)

    reply = send

    # ---------------- входящие ----------------
    def adapter_for(self, user_id, exchange="hyperliquid"):
        """Адаптер биржи пользователя: его подключённый счёт (Hyperliquid по умолчанию, Bybit) или симуляция (ордера не отправляются)."""
        return adapter_for(self.db, user_id, exchange)

    def adapters_for(self, user_id):
        return adapters_for(self.db, user_id)

    def forget(self, cfg_id):
        self._fp.pop(cfg_id, None)                                  # следующий цикл пересчитает конфиг

    def refresh_live(self):
        self.ui.refresh_live()

    def handle_update(self, upd):
        cb = upd.get("callback_query")
        if cb:
            if not self._private((cb.get("message") or {}).get("chat")):             # кнопка под старым сообщением в группе: не выполняем
                try:
                    self.tg.answer_callback(cb["id"], "Только в личном чате с ботом", alert=True)
                except TelegramError as e:
                    log.warning("не удалось ответить на кнопку: %s", e)
                return
            try:
                self.ui.handle_callback(cb)
            except Exception:
                log.exception("ошибка обработки кнопки")
            return
        msg = upd.get("message")
        if not msg:
            return
        chat = msg["chat"]["id"]
        if not self._private(msg["chat"]):
            self._refuse_group(chat, (msg.get("text") or msg.get("caption") or "").split())
            return
        from_id = (msg.get("from") or {}).get("id", chat)
        try:
            self._handle_message(chat, from_id, (msg.get("from") or {}).get("username"), msg)
        except Exception as e:                               # одна плохая команда не должна ронять бота
            log.exception("ошибка обработки сообщения")
            self.send(chat, f"⚠️ Ошибка: {esc(str(e) or type(e).__name__)}")

    @staticmethod
    def _private(chat):
        """Личный ли это чат. Бот работает только в личных: в группе его ответы (позиции, отчёты, настройки) увидели бы все участники."""
        return not chat or chat.get("type", "private") == "private"

    def _refuse_group(self, chat, words):
        """Группа или канал: команды не выполняются. На команду — короткий отказ, обычные сообщения и файлы молча пропускаются.
        Код привязки, отправленный в общий чат, гасим — иначе им мог бы воспользоваться любой участник."""
        if not words or not words[0].startswith("/"):
            return
        if words[0].split("@")[0].lower() == "/link" and len(words) > 1:
            for code in words[1:6]:
                self.db.revoke_link_code(code)
            self.send(chat, fm.GROUP_LINK_REVOKED)
            return
        self.send(chat, fm.GROUP_ONLY_PRIVATE)

    def _handle_message(self, chat, from_id, username, msg):
        text = (msg.get("text") or msg.get("caption") or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower() if text.startswith("/") else ""
        arg = arg.strip()
        if cmd in ("/start", "/help") or cmd == "/link":
            if cmd == "/link":
                self.cmd_link(chat, from_id, username, arg)
            else:
                user = self.db.user_by_telegram(from_id)
                self.send(chat, fm.HELP if user else fm.WELCOME)
            return
        user = self.db.user_by_telegram(from_id)
        if not user:
            self.send(chat, fm.NOT_LINKED)
            return
        if (self._hl_pending(chat, user, msg, text, cmd) or self._by_pending(chat, user, msg, text, cmd) or self._up_pending(chat, user, msg, text, cmd)
                or self._rx_pending(chat, user, msg, text, cmd) or self._bf_pending(chat, user, msg, text, cmd)):         # идёт подключение счёта: сообщение — адрес кошелька / ключ
            return
        doc = msg.get("document")
        if doc:
            name = doc.get("file_name") or ""
            if not name.lower().endswith((".json", ".txt")) and doc.get("mime_type") != "application/json":
                self.send(chat, "Пришлите конфиг файлом .json (кнопка «Скачать конфиг» в интерфейсе).")
                return
            try:
                body = self.tg.download(doc["file_id"]).decode("utf-8-sig")
            except (TelegramError, UnicodeDecodeError) as e:
                self.send(chat, f"Не удалось прочитать файл: {esc(str(e))}")
                return
            hint = text.split("\n")[0].strip() if text and not text.startswith("/") else (arg if cmd == "/add" else "")
            if not hint and not name.lower().startswith(("maverick-config", "config")):
                hint = name.rsplit(".", 1)[0]
            self.import_text(chat, user, body, hint or None)
            return
        if cmd:
            if cmd == "/add":
                name, _, rest = arg.partition("{")
                self.import_text(chat, user, ("{" + rest) if rest else arg, name.strip() or None)
                return
            handler = getattr(self, "cmd_" + cmd[1:].replace("-", "_"), None)
            if handler and cmd[1:] not in ("link",):
                handler(chat, user, arg)
            else:
                self.send(chat, "Не знаю такой команды. /help — список команд.")
            return
        if "{" in text or "[" in text:
            self.import_text(chat, user, text, None)
        elif text:
            self.send(chat, "Не понял. Пришлите конфиг (файл .json или текст JSON) или /help.")

    # ---------------- привязка аккаунта ----------------
    def cmd_link(self, chat, from_id, username, arg):
        now = self.clock()
        tries = [t for t in self._link_tries.get(from_id, []) if now - t < LINK_WINDOW]
        if len(tries) >= LINK_TRIES:
            self.send(chat, "Слишком много попыток. Подождите несколько минут.")
            return
        self._link_tries[from_id] = tries + [now]
        if not arg:
            self.send(chat, "Формат: <code>/link КОД</code>. Код — на сайте: меню пользователя → «Привязать Telegram».")
            return
        try:
            user = self.db.consume_link_code(arg, from_id, username)
        except DbError as e:
            self.send(chat, f"❌ {esc(str(e))}")
            return
        self.send(chat, f"✅ Telegram привязан к аккаунту <b>{esc(user['login'])}</b>.\nТеперь можно присылать конфиги и получать сигналы. /help")

    def cmd_unlink(self, chat, user, arg):
        self.db.unlink_telegram(user["id"])
        self.send(chat, "Telegram отвязан от аккаунта. Конфиги сохранены на сайте/в базе и вернутся после новой привязки, но сигналы приходить перестанут.")

    # ---------------- импорт конфигов ----------------
    def import_text(self, chat, user, text, name_hint):
        try:
            done, bad = import_configs(self.db, user["id"], text, self.s.defaults, self.s.sources, name_hint, replace=True)      # одноимённый конфиг заменяется («обновлён»)
        except ConfigError as e:
            self.send(chat, f"❌ {esc(str(e))}")
            return
        added = []
        for it in done:
            self._fp.pop(it["id"], None)
            added.append(f"{'➕' if it['created'] else '♻️ обновлён'} <b>#{it['id']} {esc(it['name'])}</b>"
                         + (f" <i>(пропущены поля: {esc(', '.join(it['ignored'][:6]))})</i>" if it["ignored"] else ""))
        errors = [f"{esc(x['name'])}: {esc(x['error'])}" for x in bad]
        out = []
        if added:
            out.append("Принято:\n" + "\n".join(added) + "\n\nСчитаю статистику и пришлю карточку конфига…")
        if errors:
            out.append("❌ Не принято:\n" + "\n".join(errors))
        self.send(chat, "\n\n".join(out))
        if added:
            self._wake.set()

    # ---------------- команды (все — только по конфигам самого пользователя) ----------------
    def _cfg(self, chat, user, ref):
        c = self.db.find_config(user["id"], ref)
        if not c:
            self.send(chat, "Конфиг не найден. /list — список." if ref else "Укажите номер или имя конфига: /list")
        return c

    def cmd_monitor(self, chat, user, arg):
        """Мониторинг в чате: список стратегий с позициями, карточки, автомод, пауза, live — то же, что страница мониторинга на сайте."""
        self.ui.open(chat, user, "m")

    cmd_m = cmd_monitor

    def cmd_panic(self, chat, user, arg):
        """Аварийная кнопка: подтверждение → автомод выкл. везде, все позиции закрыть, все ордера снять."""
        self.ui.open(chat, user, "cpn")

    def cmd_close(self, chat, user, arg):
        """Закрыть любую позицию на счёте по рынку (целиком или долей): /close — все счета, /close hl|hl2|bybit|upscale|blofin — один счёт."""
        want = (arg or "").strip().lower()
        if want:
            name = self.EX_ALIASES.get(want)
            if not name:
                self.send(chat, "Биржа: hl, hl2 …, bybit, upscale или blofin — например, /close bybit. Без названия — позиции на всех счетах.")
                return
            self.ui.open(chat, user, f"cl:{EXC_CODE[name]}")
            return
        self.ui.open(chat, user, "cl")

    def cmd_tradelog(self, chat, user, arg):
        """Последние записи лога автоторговли по вашему аккаунту (ошибки биржи, решения автомода, запросы/ответы). Полный файл — trading.log рядом с базой."""
        n = int(arg) if arg.strip().isdigit() else 40
        rows = read_tail(user["id"], min(max(n, 1), 200), self.db.path)
        if not rows:
            self.send(chat, "Лог автоторговли по вашему аккаунту пока пуст.")
            return
        self.tg.send_document(chat, "trading-log.jsonl", ("\n".join(rows) + "\n").encode("utf-8"), caption=f"Лог автоторговли: последние {len(rows)} записей (JSON по строке)")

    def cmd_size(self, chat, user, arg):
        """Размер входа конфига: /size 3 — экран с кнопками; /size 3 10 5 — 10% депозита с плечом 5×; /size 3 10 — только доля."""
        parts = arg.replace(",", ".").replace("%", " ").replace("x", " ").replace("×", " ").split()
        if not parts or not parts[0].lstrip("#").isdigit():
            self.send(chat, "Укажите конфиг: /size № [доля % [плечо]]\nПример: /size 3 10 5 — 10% депозита с плечом 5×. Экран с кнопками: /size 3")
            return
        c = self._cfg(chat, user, parts[0].lstrip("#"))
        if not c:
            return
        if len(parts) == 1:
            self.ui.open(chat, user, f"sz:{c['id']}")
            return
        try:
            vals = [float(x) for x in parts[1:3]]
        except ValueError:
            self.send(chat, "Доля и плечо — числа: /size 3 10 5")
            return
        new = {"trade_pct": vals[0]} | ({"leverage": vals[1]} if len(vals) > 1 else {})
        try:
            r = manage.set_sizing(self.db, self.adapter_for(user["id"]), user["id"], c["id"], **new)
        except manage.ManageError as e:
            self.send(chat, f"⚠️ {esc(str(e))}")
            return
        self.forget(c["id"])
        self.send(chat, f"✅ <b>#{c['id']} {esc(c['name'])}</b>: теперь {r['trade_pct']:g}% депозита × {r['leverage']:g}× (объём {r['trade_pct'] * r['leverage']:g}% депозита). Новые входы пойдут с этим размером; открытые позиции не меняются.")

    def cmd_catchup(self, chat, user, arg):
        """/catchup № on|off [минут [% движения]] — при включении автомода бот входит по свежему сигналу: не старше N минут, цена не ушла в прибыль больше чем на X %."""
        parts = arg.replace(",", ".").replace("%", " ").split()
        if len(parts) < 2 or parts[1].lower() not in ("on", "off", "вкл", "выкл"):
            self.send(chat, "Использование: /catchup № on|off [минут [%]]\nПример: /catchup 3 on 15 0.1 — догонять сигнал не старше 15 мин, если цена не ушла в прибыль больше чем на 0.1%.")
            return
        c = self._cfg(chat, user, parts[0].lstrip("#"))
        if not c:
            return
        on = parts[1].lower() in ("on", "вкл")
        try:
            age = float(parts[2]) if len(parts) > 2 else None
            mv = float(parts[3]) if len(parts) > 3 else None
            cu = manage.set_catchup(self.db, self.adapter_for(user["id"]), user["id"], c["id"], on, age, mv)
        except ValueError:
            self.send(chat, "Минуты и процент — числа: /catchup 3 on 15 0.1")
            return
        except manage.ManageError as e:
            self.send(chat, f"⚠️ {esc(str(e))}")
            return
        self.send(chat, f"⏩ <b>#{c['id']} {esc(c['name'])}</b>: догнать свежий сигнал — {'ВКЛ' if cu['on'] else 'выкл'} (не старше {cu['age_min']:g} мин, цена не дальше {cu['move_pct']:g}% в прибыль)."
                  + (" Автомод «открывать» включён — проверяю сигнал при ближайшей проверке." if cu["armed"] else (" Сработает при включении автомода «открывать»." if cu["on"] else "")))

    def cmd_report(self, chat, user, arg):
        """/report [1d|7d|30d] — тейк-профиты и ROI по инструментам за период; период переключается кнопками под отчётом."""
        a = arg.strip().lower().removesuffix("d") or "1"
        if a not in [str(d) for d in report_mod.PERIODS]:
            self.send(chat, "Период: /report 1d, /report 7d или /report 30d.")
            return
        self.ui.open(chat, user, f"rp:{a}")

    def report_text(self, user, days):
        until = self.clock() * 1000
        since = until - days * report_mod.DAY
        rows, errors = report_mod.collect(self.engine.store, self.s.defaults, self.db.list_configs(user["id"]), self.db.tradfi_subs(user["id"]), self.engine.available)
        return fm.period_report(days, report_mod.summarize(rows, since, until), errors, since, until)

    def cmd_digest(self, chat, user, arg):
        """Регулярная сводка: /digest daily — каждый день, /digest weekly — по понедельникам, /digest off — выключить, /digest now — прислать сейчас."""
        a = arg.strip().lower()
        if a == "now":
            mode = user.get("digest") if user.get("digest") in digest_mod.PERIOD_H else "daily"
            self.send(chat, digest_mod.build_digest(self.db, self.engine.store, self.s.defaults, user, self.adapters_for(user["id"]), self.engine.available, mode))
            return
        if a in ("off", "daily", "weekly"):
            self.db.set_digest(user["id"], a)
            hour = int(os.getenv("DIGEST_HOUR_UTC", "8") or 8)
            self.send(chat, {"off": "Сводка выключена.", "daily": f"Сводка включена: каждый день в {hour:02d}:00 UTC.", "weekly": f"Сводка включена: по понедельникам в {hour:02d}:00 UTC."}[a])
            return
        cur = user.get("digest") or "off"
        self.send(chat, f"Сводка сейчас: <b>{cur}</b>.\n/digest daily — каждый день\n/digest weekly — по понедельникам\n/digest off — выключить\n/digest now — прислать сейчас")

    def cmd_export(self, chat, user, arg):
        """Выгрузка в CSV: /export trades (сделки стратегий, расчёт), /export log (журнал автоторговли), /export fills (реальные исполнения на бирже)."""
        kind, _, which = arg.strip().lower().partition(" ")
        if kind == "trades":
            items = []
            for c in self.db.list_configs(user["id"]):
                try:
                    items.append((c["name"], cached_result(self.engine.store, self.s.defaults, c["params"], self.engine.available)))
                except (ParamError, FileNotFoundError, KeyError, ValueError):
                    continue
            body, name = exporter.trades_csv(items), "maverick-trades.csv"
        elif kind in ("log", "autolog"):
            body, name = exporter.autolog_csv(self.db.list_auto_log(user["id"], 500)), "maverick-autolog.csv"
        elif kind == "fills":
            exname = self.EX_ALIASES.get(which.strip() or "hl")
            if not exname:
                self.send(chat, "Биржа: hl (Hyperliquid), hl2 … (другие аккаунты Hyperliquid), bybit, upscale или blofin — например, /export fills bybit.")
                return
            ad = self.adapter_for(user["id"], exname)
            if not ad.real:
                self.send(chat, f"Счёт {EXCHANGE_LABELS[exname]} не подключён ({self.connect_cmd(exname)}) — реальных исполнений нет.")
                return
            try:
                body, name = exporter.fills_csv(ad.fills(500)), "maverick-fills.csv"
            except Exception as e:
                self.send(chat, f"⚠️ Не удалось получить исполнения: {esc(str(e)[:200])}")
                return
        else:
            self.send(chat, "Что выгрузить?\n/export trades — сделки стратегий (расчёт)\n/export log — журнал автоторговли\n/export fills [hl|bybit|upscale|blofin] — реальные исполнения на бирже")
            return
        self.tg.send_document(chat, name, body.encode("utf-8"), caption=name)

    def _send_digests(self):
        """Раз в цикл: кому пора — присылаем сводку (daily / weekly, час — DIGEST_HOUR_UTC)."""
        hour = int(os.getenv("DIGEST_HOUR_UTC", "8") or 8)
        now = self.clock()
        for u in self.db.list_users():
            if u["disabled"] or not u["telegram_id"] or not digest_mod.due(u["digest"], u["digest_ts"], now, hour):
                continue
            try:
                text = digest_mod.build_digest(self.db, self.engine.store, self.s.defaults, u, self.adapters_for(u["id"]), self.engine.available, u["digest"], now)
                self.send(u["telegram_id"], text)
            except Exception:
                log.exception("сводка для %s", u["login"])
            self.db.mark_digest_sent(u["id"], now)                   # и при сбое: не пытаться каждую минуту

    @staticmethod
    def connect_cmd(exname):
        """Команда подключения счёта биржи: /hl, /hl 2 …, /bybit, /upscale, /blofin, /risex."""
        return ("/bybit" if exname == "bybit" else "/upscale" if exname == "upscale" else "/blofin" if exname == "blofin" else "/risex" if exname == "risex"
                else "/hl" + (f" {hl_slot(exname)}" if hl_slot(exname) > 1 else ""))

    def cmd_hl(self, chat, user, arg):
        """Подключение счёта Hyperliquid (адрес кошелька + ключ API-кошелька) и состояние счёта. /hl — первый аккаунт, /hl 2, /hl 3 … — дополнительные (до HL_MAX_ACCOUNTS)."""
        n = (arg or "").strip().lstrip("#")
        if n and not (n.isdigit() and 1 <= int(n) <= len(HL_SLOTS)):
            self.send(chat, f"Аккаунт Hyperliquid — номер от 1 до {len(HL_SLOTS)}: /hl (первый), " + ", ".join(f"/hl {i}" for i in range(2, len(HL_SLOTS) + 1)) + "." if len(HL_SLOTS) > 1
                      else "Подключить можно один аккаунт Hyperliquid: /hl (число аккаунтов задаёт администратор: HL_MAX_ACCOUNTS).")
            return
        self.ui.open(chat, user, "x" if not n or int(n) == 1 else f"x:{int(n)}")

    # ---------------- подключение счёта Hyperliquid ----------------
    HL_TTL = 600

    def start_hl_connect(self, chat, user, testnet=True, slot="hyperliquid"):
        slot = slot if is_hl(slot) else "hyperliquid"
        self._by.pop(user["id"], None)
        self._up.pop(user["id"], None)
        self._rx.pop(user["id"], None)
        self._bf.pop(user["id"], None)
        self._hl[user["id"]] = {"step": "wallet", "testnet": bool(testnet), "until": time.time() + self.HL_TTL, "tries": 0, "slot": slot}
        net = "тестовая сеть" if testnet else "БОЕВАЯ сеть"
        label = EXCHANGE_LABELS[slot]
        self.tg.send_message(chat, f"🔌 <b>Подключение {label}</b> ({net})\n\nШаг 1 из 2: пришлите <b>адрес основного кошелька</b> Hyperliquid (0x… и 40 символов) — это счёт, на котором лежат средства.\n\n"
                                   "Дальше я попрошу <b>ключ API-кошелька</b>: он умеет торговать, но не выводить средства (Hyperliquid → More → API). Ключ ОСНОВНОГО кошелька присылать нельзя — я его не приму.\n"
                                   "Ваши сообщения с адресом и ключом я удалю из чата сразу после обработки; ключ хранится в базе зашифрованным. Отмена — кнопка ниже или /cancel.",
                             keyboard=[[("Отмена", self._hlx(slot))]])

    @staticmethod
    def _hlx(slot):
        return "hlx" if slot == "hyperliquid" else f"hlx:{hl_slot(slot)}"

    def cancel_hl(self, user):
        """Отменяет незавершённое подключение счёта (Hyperliquid или Bybit)."""
        gone = [d.pop(user["id"], None) for d in (self._hl, self._by, self._up, self._rx, self._bf)]
        return any(x is not None for x in gone)

    def _delete(self, chat, msg):
        mid = (msg or {}).get("message_id")
        try:
            return bool(mid) and bool(self.tg.delete_message(chat, mid))
        except (TelegramError, AttributeError):
            return False

    def _hl_pending(self, chat, user, msg, text, cmd):
        """Обрабатывает сообщение, если ждём данные счёта. True — сообщение съедено сценарием (команды сценарий отменяют)."""
        st = self._hl.get(user["id"])
        if not st:
            return False
        slot = st.get("slot", "hyperliquid")
        if time.time() > st["until"]:
            self._hl.pop(user["id"], None)
            self.send(chat, f"⌛ Время подключения вышло. Начните заново: {self.connect_cmd(st.get('slot', 'hyperliquid'))}")
            return False
        if cmd:
            self._hl.pop(user["id"], None)
            if cmd == "/cancel":
                self.send(chat, "Подключение счёта отменено.")
                return True
            return False
        tokens = text.split()
        if not tokens:
            return True
        secret_here = len(tokens) >= 2 or st["step"] == "key"
        deleted = self._delete(chat, msg) if secret_here or st["step"] == "wallet" else False          # ключ в чате не оставляем ни при каких условиях
        if st["step"] == "wallet" and len(tokens) == 1:
            wallet = tokens[0]
            if not wallet.startswith("0x") or len(wallet) != 42:
                self.send(chat, "Адрес должен быть вида <code>0x…</code> (42 символа). Пришлите ещё раз или нажмите «Отмена».")
                return True
            st.update(wallet=wallet, step="key")
            self.send(chat, "Шаг 2 из 2: пришлите <b>ключ API-кошелька</b> (64 символа, можно с 0x). Сообщение с ключом я удалю сразу.", keyboard=[[("Отмена", self._hlx(slot))]])
            return True
        wallet, key = (tokens[0], tokens[1]) if len(tokens) >= 2 else (st.get("wallet", ""), tokens[0])
        st["tries"] += 1
        other = next((a for a in self.db.list_exchange_accounts(user["id"]) if is_hl(a["exchange"]) and a["exchange"] != slot and a["testnet"] == st["testnet"] and a["wallet"].lower() == wallet.lower()), None)
        if other:                                                                  # один и тот же счёт в двух слотах — по сигналу открылись бы две одинаковые позиции подряд
            self._hl.pop(user["id"], None)
            self.send(chat, f"❌ Этот кошелёк уже подключён как <b>{EXCHANGE_LABELS[other['exchange']]}</b>. Для второго аккаунта нужен другой основной кошелёк; чтобы заменить счёт, сначала отключите тот (/monitor → 🏦 → 🔌 Отключить).")
            return True
        try:
            res = verify_hyperliquid(wallet, key, st["testnet"], user_id=user["id"])
        except ValueError as e:
            if st["tries"] >= 5:
                self._hl.pop(user["id"], None)
                self.send(chat, f"❌ {esc(str(e))}\n\nСлишком много попыток — подключение отменено. Начните заново: {self.connect_cmd(slot)}")
                return True
            st.update(wallet=wallet, step="key")
            self.send(chat, f"❌ {esc(str(e))}\n\nПришлите ключ ещё раз (или «Отмена»).", keyboard=[[("Отмена", self._hlx(slot))]])
            return True
        try:
            enc = encrypt(key if key.startswith("0x") else "0x" + key, self.db.path)
        except SecretError as e:
            self._hl.pop(user["id"], None)
            self.send(chat, f"⚠️ Не удалось сохранить ключ: {esc(str(e))}")
            return True
        self.db.set_exchange_account(user["id"], slot, wallet, enc, st["testnet"], res["agent"])
        forget_adapter(user["id"], slot)
        self._hl.pop(user["id"], None)
        self.db.add_auto_log(user["id"], None, "exchange_connected", None, None, "info", {"exchange": slot, "testnet": st["testnet"], "wallet": mask_address(wallet)})
        trade_log("account_connected", user=user["id"], exchange=slot, testnet=st["testnet"], wallet=wallet, agent=res["agent"], message_deleted=deleted)
        eq = res["account"].get("equity")
        self.send(chat, f"✅ <b>{EXCHANGE_LABELS[slot]} подключён</b> ({'тестовая сеть' if st['testnet'] else '<b>БОЕВАЯ сеть</b>'})\nКошелёк <code>{mask_address(wallet)}</code> · API-кошелёк <code>{mask_address(res['agent'])}</code>"
                        + (f"\nКапитал: {fm.num(eq, 2)} $" if eq is not None else "")
                        + ("\n🧹 Ваши сообщения с адресом и ключом удалены из чата." if deleted else "\n⚠️ Не удалось удалить ваше сообщение с ключом — удалите его вручную (у себя и «у всех»).")
                        + (f"\n\nАвтомод на этом аккаунте выключен у всех конфигов: включайте его в /monitor (карточка конфига → {EXCHANGE_LABELS[slot]}). Размер и лимитный вход для аккаунта: /ex."
                           if slot != "hyperliquid" else "\n\nАвтомод по-прежнему выключен у всех конфигов: включайте его в /monitor.") + " Счёт и позиции видны и на сайте (страница «Мониторинг»).",
                  )
        return True

    # ---------------- подключение счёта Bybit (только USDT-фьючерсы) ----------------
    BY_NETS = {"live": "БОЕВАЯ сеть", "testnet": "тестовая сеть (testnet.bybit.com)", "demo": "демо-торговля (виртуальные деньги на боевом аккаунте)"}

    def start_bybit_connect(self, chat, user, net="testnet"):
        net = net if net in self.BY_NETS else "testnet"
        self._hl.pop(user["id"], None)
        self._up.pop(user["id"], None)
        self._rx.pop(user["id"], None)
        self._bf.pop(user["id"], None)
        self._by[user["id"]] = {"step": "key", "net": net, "until": time.time() + self.HL_TTL, "tries": 0}
        keys = {"live": "Bybit → профиль → API → Create New Key", "testnet": "testnet.bybit.com → профиль → API → Create New Key",
                "demo": "на bybit.com переключитесь в Demo Trading → профиль → API → Create New Key"}[net]
        self.tg.send_message(chat, f"🔌 <b>Подключение Bybit</b> — {self.BY_NETS[net]}. Только <b>USDT-фьючерсы</b> (спот и прочее бот не трогает).\n\n"
                                   f"Создайте ключ: {keys}. Права: только торговля контрактами (<b>Orders, Positions</b>), <b>БЕЗ права вывода</b> (Withdraw) — ключ с выводом я не приму. Лучше ещё привязать ключ к IP сервера бота.\n\n"
                                   "Шаг 1 из 2: пришлите <b>API-ключ</b>. Дальше я попрошу секрет. Можно одним сообщением: ключ, пробел, секрет.\n"
                                   "Ваши сообщения я удалю из чата сразу после обработки; секрет хранится в базе зашифрованным. Отмена — кнопка ниже или /cancel.",
                             keyboard=[[("Отмена", "byx")]])

    def _by_pending(self, chat, user, msg, text, cmd):
        """Сообщение в сценарии подключения Bybit: API-ключ, затем секрет. True — сообщение съедено сценарием (команды сценарий отменяют)."""
        st = self._by.get(user["id"])
        if not st:
            return False
        if time.time() > st["until"]:
            self._by.pop(user["id"], None)
            self.send(chat, "⌛ Время подключения вышло. Начните заново: /bybit")
            return False
        if cmd:
            self._by.pop(user["id"], None)
            if cmd == "/cancel":
                self.send(chat, "Подключение счёта отменено.")
                return True
            return False
        tokens = text.split()
        if not tokens:
            return True
        deleted = self._delete(chat, msg)                                      # ни ключ, ни секрет в чате не оставляем
        if st["step"] == "key" and len(tokens) == 1:
            if not BYBIT_KEY.match(tokens[0]):
                self.send(chat, "API-ключ Bybit — 10–40 латинских букв и цифр. Пришлите ещё раз или нажмите «Отмена».", keyboard=[[("Отмена", "byx")]])
                return True
            st.update(key=tokens[0], step="secret")
            self.send(chat, "Шаг 2 из 2: пришлите <b>секрет</b> (API Secret). Сообщение с ним я удалю сразу.", keyboard=[[("Отмена", "byx")]])
            return True
        key, secret = (tokens[0], tokens[1]) if len(tokens) >= 2 else (st.get("key", ""), tokens[0])
        st["tries"] += 1
        try:
            res = verify_bybit(key, secret, st["net"], user_id=user["id"])
        except ValueError as e:
            if st["tries"] >= 5:
                self._by.pop(user["id"], None)
                self.send(chat, f"❌ {esc(str(e))}\n\nСлишком много попыток — подключение отменено. Начните заново: /bybit")
                return True
            st.update(key=key if BYBIT_KEY.match(key) else "", step="secret" if BYBIT_KEY.match(key) else "key")
            self.send(chat, f"❌ {esc(str(e))}\n\nПришлите " + ("секрет" if st["step"] == "secret" else "API-ключ и секрет") + " ещё раз (или «Отмена»).", keyboard=[[("Отмена", "byx")]])
            return True
        try:
            enc = encrypt(secret, self.db.path)
        except SecretError as e:
            self._by.pop(user["id"], None)
            self.send(chat, f"⚠️ Не удалось сохранить секрет: {esc(str(e))}")
            return True
        net = st["net"]
        self.db.set_exchange_account(user["id"], "bybit", key, enc, net != "live", None, net=net)
        forget_adapter(user["id"], "bybit")
        self._by.pop(user["id"], None)
        self.db.add_auto_log(user["id"], None, "exchange_connected", None, None, "info", {"exchange": "bybit", "net": net, "key": mask_address(key)})
        trade_log("account_connected", user=user["id"], exchange="bybit", net=net, api_key=mask_address(key), message_deleted=deleted)
        eq = res["account"].get("equity")
        self.send(chat, f"✅ <b>Bybit подключён</b> — {self.BY_NETS[net] if net != 'live' else '<b>БОЕВАЯ сеть</b>'}, USDT-фьючерсы\nAPI-ключ <code>{mask_address(key)}</code>"
                        + (f"\nКапитал: {fm.num(eq, 2)} $" if eq is not None else "")
                        + ("\n🧹 Ваши сообщения с ключом и секретом удалены из чата." if deleted else "\n⚠️ Не удалось удалить ваше сообщение с секретом — удалите его вручную (у себя и «у всех»).")
                        + "\n\nАвтомод на Bybit выключен у всех конфигов: включайте его в /monitor (карточка конфига → Bybit). Настройки размера и лимитного входа для биржи: /ex. "
                          "Код проверен только на имитации биржи — сначала прогоните его в тестовой сети или демо.")
        return True

    def cmd_bybit(self, chat, user, arg):
        """Подключение счёта Bybit (API-ключ и секрет) и состояние счёта."""
        self.ui.open(chat, user, "xb")

    # ---------------- подключение счёта Upscale (проп-трейдинг, личный API-ключ) ----------------
    def start_upscale_connect(self, chat, user):
        self._hl.pop(user["id"], None)
        self._by.pop(user["id"], None)
        self._rx.pop(user["id"], None)
        self._bf.pop(user["id"], None)
        self._up[user["id"]] = {"step": "key", "until": time.time() + self.HL_TTL, "tries": 0}
        self.tg.send_message(chat, "🔌 <b>Подключение Upscale</b> (проп-трейдинг)\n\nПришлите <b>личный API-ключ</b> — он начинается с <code>usk_</code> и показывается один раз при создании в приложении Upscale. "
                                   "Торговля по API должна быть включена у нужного счёта (в приложении, у каждого счёта отдельно). Этим ключом нельзя выводить средства.\n\n"
                                   "После проверки я покажу счета ключа, и вы выберете, на каком торговать. <b>Начните с демо-счёта</b>: правила платного счёта (лимиты просадки) действуют и для бота — серия убытков может его провалить.\n"
                                   "Ваше сообщение с ключом я удалю сразу; ключ хранится в базе зашифрованным. Отмена — кнопка ниже или /cancel.",
                             keyboard=[[("Отмена", "upx")]])

    def _up_pending(self, chat, user, msg, text, cmd):
        """Сообщение в сценарии подключения Upscale: API-ключ. True — сообщение съедено сценарием (команды сценарий отменяют)."""
        st = self._up.get(user["id"])
        if not st:
            return False
        if time.time() > st["until"]:
            self._up.pop(user["id"], None)
            self.send(chat, "⌛ Время подключения вышло. Начните заново: /upscale")
            return False
        if cmd:
            self._up.pop(user["id"], None)
            if cmd == "/cancel":
                self.send(chat, "Подключение счёта отменено.")
                return True
            return False
        tokens = text.split()
        if not tokens:
            return True
        if st["step"] != "key":                                                        # ждём выбор счёта кнопкой: сообщения не принимаем (и на всякий случай удаляем)
            self._delete(chat, msg)
            self.send(chat, "Выберите счёт кнопкой выше или отмените подключение: /cancel", keyboard=[[("Отмена", "upx")]])
            return True
        deleted = self._delete(chat, msg)                                              # ключ в чате не оставляем ни при каких условиях
        key = tokens[0]
        st["tries"] += 1
        try:
            res = verify_upscale(key, user_id=user["id"])
        except ValueError as e:
            if st["tries"] >= 5:
                self._up.pop(user["id"], None)
                self.send(chat, f"❌ {esc(str(e))}\n\nСлишком много попыток — подключение отменено. Начните заново: /upscale")
                return True
            self.send(chat, f"❌ {esc(str(e))}\n\nПришлите ключ ещё раз (или «Отмена»).", keyboard=[[("Отмена", "upx")]])
            return True
        st.update(step="pick", key=key, accounts=res["accounts"], deleted=deleted, until=time.time() + self.HL_TTL)
        rows = [f"{i + 1}. <b>{esc(UP_TYPES.get(a['type'], a['type']))}</b> · <code>{mask_address(a['accountId'])}</code> · капитал {fm.num(a['equity'], 2)} $ · фаза {esc(str(a['phase']))}" for i, a in enumerate(res["accounts"])]
        kb = [[(f"{i + 1}. {UP_TYPES.get(a['type'], a['type']).split(' (')[0]} · {fm.num(a['equity'], 0)} $", f"upa:{i}")] for i, a in enumerate(res["accounts"])] + [[("Отмена", "upx")]]
        self.send(chat, "✅ Ключ принят. Счета, на которых можно торговать по API:\n" + "\n".join(rows)
                  + ("\n🧹 Ваше сообщение с ключом удалено." if deleted else "\n⚠️ Не удалось удалить ваше сообщение с ключом — удалите его вручную (у себя и «у всех»).")
                  + "\n\nВыберите счёт кнопкой. Демо-счёт подключается сразу, платный и турнирный — после подтверждения.", keyboard=kb)
        return True

    def finish_upscale_connect(self, chat, user, idx):
        """Выбран счёт Upscale: ключ шифруется и сохраняется вместе со счётом. -> текст всплывающего сообщения."""
        st = self._up.get(user["id"])
        acc = ((st or {}).get("accounts") or [])
        if not st or st.get("step") != "pick" or not (0 <= idx < len(acc)):
            return "Выбор счёта устарел — начните заново: /upscale"
        a = acc[idx]
        try:
            enc = encrypt(st["key"], self.db.path)
        except SecretError as e:
            self._up.pop(user["id"], None)
            self.send(chat, f"⚠️ Не удалось сохранить ключ: {esc(str(e))}")
            return "Не удалось сохранить ключ"
        self.db.set_exchange_account(user["id"], "upscale", a["accountId"], enc, a["type"] == "demo", None, net=a["type"])
        forget_adapter(user["id"], "upscale")
        self._up.pop(user["id"], None)
        self.db.add_auto_log(user["id"], None, "exchange_connected", None, None, "info", {"exchange": "upscale", "account_type": a["type"], "account": mask_address(a["accountId"])})
        trade_log("account_connected", user=user["id"], exchange="upscale", account_type=a["type"], account=mask_address(a["accountId"]))
        self.send(chat, f"✅ <b>Upscale подключён</b> — {esc(UP_TYPES.get(a['type'], a['type']))}\nСчёт <code>{mask_address(a['accountId'])}</code> · капитал {fm.num(a['equity'], 2)} $"
                        + ("" if a["type"] == "demo" else "\n⚠️ Это не демо-счёт: правила просадки счёта действуют и при торговле ботом.")
                        + "\n\nАвтомод на Upscale выключен у всех конфигов: включайте его в /monitor (карточка конфига → Upscale). Размер и лимитный вход для биржи: /ex. "
                          "Код проверен только на имитации API — сначала прогоните его на демо-счёте (тестовая позиция в /monitor → Upscale → Тест).")
        return "Upscale подключён"

    def cmd_upscale(self, chat, user, arg):
        """Подключение счёта Upscale (личный API-ключ и выбор счёта) и состояние счёта."""
        self.ui.open(chat, user, "xu")

    # ---------------- подключение счёта RISEx (только для TradFi: адрес аккаунта + ключ API-кошелька) ----------------
    RX_NETS = {"testnet": "тестовая сеть", "mainnet": "БОЕВАЯ сеть"}

    def start_risex_connect(self, chat, user, net="testnet"):
        net = net if net in self.RX_NETS else "testnet"
        self._hl.pop(user["id"], None)
        self._by.pop(user["id"], None)
        self._up.pop(user["id"], None)
        self._bf.pop(user["id"], None)
        self._rx[user["id"]] = {"step": "account", "net": net, "until": time.time() + self.HL_TTL, "tries": 0}
        self.tg.send_message(chat, f"🔌 <b>Подключение RISEx</b> ({self.RX_NETS[net]}) — только для автоторговли <b>TradFi</b> (золото, серебро, нефть, SPY, QQQ).\n\n"
                                   "Шаг 1 из 2: пришлите <b>адрес аккаунта RISEx</b> — адрес основного кошелька (0x… и 40 символов), под которым вы входите на RISEx.\n\n"
                                   "Шаг 2: <b>приватный ключ API-кошелька</b>. Создайте его на сайте RISEx в разделе API: он умеет торговать, но не выводить средства. Ключ ОСНОВНОГО кошелька присылать нельзя — я его не приму.\n"
                                   "Ваши сообщения с адресом и ключом я удалю из чата сразу после обработки; ключ хранится в базе зашифрованным. Отмена — кнопка ниже или /cancel.",
                             keyboard=[[("Отмена", "rxx")]])

    def _rx_pending(self, chat, user, msg, text, cmd):
        """Сообщение в сценарии подключения RISEx: адрес аккаунта, затем ключ API-кошелька. True — сообщение съедено сценарием (команды сценарий отменяют)."""
        st = self._rx.get(user["id"])
        if not st:
            return False
        if time.time() > st["until"]:
            self._rx.pop(user["id"], None)
            self.send(chat, "⌛ Время подключения вышло. Начните заново: /risex")
            return False
        if cmd:
            self._rx.pop(user["id"], None)
            if cmd == "/cancel":
                self.send(chat, "Подключение счёта отменено.")
                return True
            return False
        tokens = text.split()
        if not tokens:
            return True
        deleted = self._delete(chat, msg)                                              # адрес и ключ в чате не оставляем
        if st["step"] == "account" and len(tokens) == 1:
            account = tokens[0]
            if not (account.startswith("0x") and len(account) == 42):
                self.send(chat, "Адрес должен быть вида <code>0x…</code> (42 символа). Пришлите ещё раз или нажмите «Отмена».", keyboard=[[("Отмена", "rxx")]])
                return True
            st.update(account=account, step="key")
            self.send(chat, "Шаг 2 из 2: пришлите <b>приватный ключ API-кошелька</b> (64 символа, можно с 0x). Сообщение с ключом я удалю сразу.", keyboard=[[("Отмена", "rxx")]])
            return True
        account, key = (tokens[0], tokens[1]) if len(tokens) >= 2 else (st.get("account", ""), tokens[0])
        st["tries"] += 1
        try:
            res = verify_risex(account, key, st["net"], user_id=user["id"])
        except ValueError as e:
            if st["tries"] >= 5:
                self._rx.pop(user["id"], None)
                self.send(chat, f"❌ {esc(str(e))}\n\nСлишком много попыток — подключение отменено. Начните заново: /risex")
                return True
            st.update(account=account, step="key")
            self.send(chat, f"❌ {esc(str(e))}\n\nПришлите ключ ещё раз (или «Отмена»).", keyboard=[[("Отмена", "rxx")]])
            return True
        try:
            enc = encrypt(key if key.startswith("0x") else "0x" + key, self.db.path)
        except SecretError as e:
            self._rx.pop(user["id"], None)
            self.send(chat, f"⚠️ Не удалось сохранить ключ: {esc(str(e))}")
            return True
        testnet = st["net"] == "testnet"
        self.db.set_exchange_account(user["id"], "risex", res["account"], enc, testnet, res["signer"], net=st["net"])
        forget_adapter(user["id"], "risex")
        self._rx.pop(user["id"], None)
        self.db.add_auto_log(user["id"], None, "exchange_connected", None, None, "info", {"exchange": "risex", "net": st["net"], "account": mask_address(res["account"])})
        trade_log("account_connected", user=user["id"], exchange="risex", net=st["net"], account=mask_address(res["account"]), signer=mask_address(res["signer"]), message_deleted=deleted)
        eq = res.get("equity")
        self.send(chat, f"✅ <b>RISEx подключён</b> ({'тестовая сеть' if testnet else '<b>БОЕВАЯ сеть</b>'})\nАккаунт <code>{mask_address(res['account'])}</code> · API-кошелёк <code>{mask_address(res['signer'])}</code>"
                        + (f"\nКапитал: {fm.num(eq, 2)} $" if eq is not None else "")
                        + ("\n🧹 Ваши сообщения с адресом и ключом удалены из чата." if deleted else "\n⚠️ Не удалось удалить ваше сообщение с ключом — удалите его вручную (у себя и «у всех»).")
                        + "\n\nАвтоторговля TradFi на RISEx выключена у всех конфигов: включайте её на сайте (TradFi → «Сигналы в Telegram» → конфиг → RISEx). "
                          "Код проверен на тестовой сети RISEx; на боевой начните с малой доли сделки.")
        return True

    def cmd_risex(self, chat, user, arg):
        """Подключение счёта RISEx (адрес аккаунта и ключ API-кошелька; только для TradFi) и состояние счёта."""
        self.ui.open(chat, user, "xr")

    # ---------------- подключение счёта BloFin (USDT-фьючерсы: API-ключ, секрет и passphrase) ----------------
    def start_blofin_connect(self, chat, user, net="demo", copy=False):
        """copy=True — ключ счёта лидера Copy Trading (только боевая сеть): сделки бота копируют подписчики лидера."""
        copy = bool(copy)
        net = "live" if copy else (net if net in BF_NETS else "demo")
        for d in (self._hl, self._by, self._up, self._rx):
            d.pop(user["id"], None)
        self._bf[user["id"]] = {"step": "key", "net": net, "copy": copy, "until": time.time() + self.HL_TTL, "tries": 0}
        if copy:
            keys = ("BloFin → профиль → API → Create API Key — <b>ключ от аккаунта BloFin, который является <b>лид-трейдером Copy Trading</b> (нужен ли для этого отдельный ключ, зависит от BloFin: бот это не определяет — если ключ не подойдёт, он скажет об этом при проверке)")
            head = ("🔌 <b>Подключение BloFin Copy Trading</b> — <b>БОЕВАЯ сеть</b>, счёт лид-трейдера. Все сделки бота (и тестовая позиция тоже) <b>копируют ваши подписчики</b>: "
                    "их позиции открываются и закрываются вслед за вашими. Для крипто-конфигов и TradFi доступны только контракты из списка Copy Trading (его определяет BloFin).\n\n")
        else:
            keys = "BloFin → профиль → API → Create API Key" if net == "live" else "демо-режим BloFin (Demo Trading) → профиль → API → Create API Key (ключи демо и боевой сети — разные)"
            head = f"🔌 <b>Подключение BloFin</b> — {BF_NETS[net]}. Только <b>USDT-фьючерсы</b>; работает и для крипто-конфигов, и для TradFi (золото, серебро, нефть, SPY, QQQ).\n\n"
        self.tg.send_message(chat, head +
                                   f"Создайте ключ: {keys}. Тип — <b>Transaction / API trading</b> с правом торговли (Trade) и <b>БЕЗ права вывода и переводов</b> — такой ключ я не приму. Лучше привязать ключ к IP сервера бота. "
                                   "Режим позиций (Position mode) подойдёт любой: <b>Net</b> — одна нетто-позиция на контракт; <b>Long/Short</b> («multi-mode») — лонг и шорт по одному тикеру живут независимо, так что конфиги с разными направлениями не закрывают друг друга. Бот сам определит режим.\n\n"
                                   "Шаг 1 из 3: пришлите <b>API-ключ</b>. Дальше я попрошу секрет и passphrase. Можно одним сообщением: ключ, секрет и passphrase через пробел.\n"
                                   "Ваши сообщения я удалю из чата сразу после обработки; секрет и passphrase хранятся в базе зашифрованными. Отмена — кнопка ниже или /cancel.",
                             keyboard=[[("Отмена", "bfx")]])

    def _bf_pending(self, chat, user, msg, text, cmd):
        """Сообщение в сценарии подключения BloFin: API-ключ, секрет, passphrase (по одному или все сразу). True — сообщение съедено сценарием (команды сценарий отменяют)."""
        st = self._bf.get(user["id"])
        if not st:
            return False
        if time.time() > st["until"]:
            self._bf.pop(user["id"], None)
            self.send(chat, "⌛ Время подключения вышло. Начните заново: /blofin")
            return False
        if cmd:
            self._bf.pop(user["id"], None)
            if cmd == "/cancel":
                self.send(chat, "Подключение счёта отменено.")
                return True
            return False
        tokens = text.split()
        if not tokens:
            return True
        deleted = self._delete(chat, msg)                                      # ни ключ, ни секрет, ни passphrase в чате не оставляем
        cancel = [[("Отмена", "bfx")]]
        if len(tokens) > 3:
            self.send(chat, "Слишком много слов: пришлите API-ключ, секрет и passphrase через пробел (passphrase — одно слово без пробелов). Или по одному.", keyboard=cancel)
            return True
        step, n = st["step"], len(tokens)
        if n == 3:                                                             # всё сразу: ключ, секрет, passphrase (то, что было принято раньше, не учитывается)
            key, secret, passphrase = tokens
        elif n == 2 and step == "pass":
            self.send(chat, "Passphrase — одно слово без пробелов. Пришлите только его или нажмите «Отмена».", keyboard=cancel)
            return True
        elif n == 2:
            key, secret, passphrase = (st.get("key"), tokens[0], tokens[1]) if step == "secret" else (tokens[0], tokens[1], None)
        else:
            key, secret, passphrase = {"key": (tokens[0], None, None), "secret": (st.get("key"), tokens[0], None), "pass": (st.get("key"), st.get("secret"), tokens[0])}[step]
        if not BLOFIN_KEY.match(key or ""):
            self.send(chat, "API-ключ BloFin — 16–64 латинские буквы, цифры и дефисы. Пришлите ещё раз или нажмите «Отмена».", keyboard=cancel)
            st.update(key="", secret="", step="key")
            return True
        if secret is None:
            st.update(key=key, secret="", step="secret")
            self.send(chat, "Шаг 2 из 3: пришлите <b>секрет</b> (Secret Key). Сообщение с ним я удалю сразу.", keyboard=cancel)
            return True
        if not BLOFIN_SECRET.match(secret):
            self.send(chat, "Секрет BloFin (Secret Key) — 16–128 латинских букв и цифр. Пришлите секрет ещё раз или нажмите «Отмена».", keyboard=cancel)
            st.update(key=key, secret="", step="secret")
            return True
        if passphrase is None:
            st.update(key=key, secret=secret, step="pass")
            self.send(chat, "Шаг 3 из 3: пришлите <b>passphrase</b> — слово, которое вы задали при создании ключа. Сообщение с ним я удалю сразу.", keyboard=cancel)
            return True
        st["tries"] += 1
        try:
            res = verify_blofin(key, secret, passphrase, st["net"], user_id=user["id"], copy=st.get("copy", False))
        except ValueError as e:
            if st["tries"] >= 5:
                self._bf.pop(user["id"], None)
                self.send(chat, f"❌ {esc(str(e))}\n\nСлишком много попыток — подключение отменено. Начните заново: /blofin")
                return True
            st.update(key=key if BLOFIN_KEY.match(key) else "", secret="", step="secret" if BLOFIN_KEY.match(key) else "key")
            self.send(chat, f"❌ {esc(str(e))}\n\nПришлите " + ("секрет и passphrase" if st["step"] == "secret" else "API-ключ, секрет и passphrase") + " ещё раз (или «Отмена»).", keyboard=cancel)
            return True
        try:
            enc = encrypt(pack_secret(secret, passphrase, copy=st.get("copy", False)), self.db.path)
        except SecretError as e:
            self._bf.pop(user["id"], None)
            self.send(chat, f"⚠️ Не удалось сохранить секрет: {esc(str(e))}")
            return True
        net, copy = st["net"], bool(st.get("copy"))
        self.db.set_exchange_account(user["id"], "blofin", key, enc, net != "live", None, net=net)
        forget_adapter(user["id"], "blofin")
        self._bf.pop(user["id"], None)
        self.db.add_auto_log(user["id"], None, "exchange_connected", None, None, "info", {"exchange": "blofin", "net": net, "copy": copy, "key": mask_address(key)})
        trade_log("account_connected", user=user["id"], exchange="blofin", net=net, copy=copy, api_key=mask_address(key), message_deleted=deleted)
        eq = res["account"].get("equity")
        self.send(chat, (f"✅ <b>BloFin Copy Trading подключён</b> — <b>БОЕВАЯ сеть</b>, счёт лид-трейдера" + (f" «{esc(res['nick'])}»" if res.get("nick") else "")
                         + "\n⚠️ Каждая сделка бота копируется вашими подписчиками." if copy else f"✅ <b>BloFin подключён</b> — {BF_NETS[net] if net != 'live' else '<b>БОЕВАЯ сеть</b>'}, USDT-фьючерсы")
                        + f"\nAPI-ключ <code>{mask_address(key)}</code>"
                        + (f"\nКапитал: {fm.num(eq, 2)} $" if eq is not None else "")
                        + ("\nРежим позиций: <b>Long/Short</b> (multi-mode) — лонг и шорт по одному тикеру независимы" if res.get("position_mode") == "hedge" else "\nРежим позиций: <b>Net</b> — по тикеру одна нетто-позиция (чтобы держать лонг и шорт одновременно, включите Long/Short в настройках фьючерсов BloFin)")
                        + ("\n🧹 Ваши сообщения с ключом, секретом и passphrase удалены из чата." if deleted else "\n⚠️ Не удалось удалить ваше сообщение с секретом — удалите его вручную (у себя и «у всех»).")
                        + "\n\nАвтомод на BloFin выключен у всех конфигов: включайте его в /monitor (карточка конфига → BloFin); для TradFi — на сайте (TradFi → «Сигналы в Telegram» → конфиг → BloFin). "
                          "Настройки размера и лимитного входа для биржи: /ex. Приватная часть кода проверена только на имитации API — "
                        + ("у Copy Trading нет демо-режима, поэтому начните с минимального размера и следите за позицией в BloFin (тестовая позиция в /monitor → BloFin → Тест; её тоже скопируют подписчики)." if copy
                           else "сначала прогоните её на демо-счёте (тестовая позиция в /monitor → BloFin → Тест)."))
        return True

    def cmd_blofin(self, chat, user, arg):
        """Подключение счёта BloFin (API-ключ, секрет и passphrase) и состояние счёта."""
        self.ui.open(chat, user, "xf")

    EX_ALIASES = {"hl": "hyperliquid", "hyper": "hyperliquid", "by": "bybit", "bb": "bybit", "bybit": "bybit", "up": "upscale", "upscale": "upscale", "bf": "blofin", "blofin": "blofin"} | {
        alias: name for name in HL_SLOTS for alias in (name, f"hl{hl_slot(name)}", f"hyper{hl_slot(name)}")}                    # hl, hl2, hl3 … = аккаунты Hyperliquid
    EX_KEYS = ("trade_pct", "leverage", "pyramid_pct", "pyramid_leverage", "entry_limit_pct", "entry_limit_dir", "entry_limit_ttl_h")

    def cmd_ex(self, chat, user, arg):
        """/ex № [hl|bybit [ключ=значение …| reset]] — настройки конфига отдельно для биржи (поверх параметров конфига): trade_pct, leverage, pyramid_pct, pyramid_leverage,
        entry_limit_pct, entry_limit_dir (pullback|breakout), entry_limit_ttl_h; «-» вместо значения убирает настройку (брать из конфига), reset — убирает все."""
        parts = arg.replace(",", ".").split()
        if not parts or not parts[0].lstrip("#").isdigit():
            self.send(chat, "Настройки конфига отдельно для биржи:\n/ex № — показать\n/ex № bybit trade_pct=10 leverage=5 — 10% депозита с плечом 5× только на Bybit\n"
                            "/ex № hl entry_limit_pct=0.3 entry_limit_dir=pullback entry_limit_ttl_h=4 — вход лимиткой на Hyperliquid (hl2, hl3 … — другие аккаунты)\n"
                            "/ex № bybit trade_pct=- — убрать настройку (брать из конфига); /ex № bybit reset — убрать все\n"
                            f"Ключи: {', '.join(self.EX_KEYS)}.\nСигналы и правила выхода (стоп, тейки, БУ) общие — из конфига.")
            return
        c = self._cfg(chat, user, parts[0].lstrip("#"))
        if not c:
            return
        if len(parts) == 1:
            self.ui.open(chat, user, f"cx:{c['id']}")
            return
        name = self.EX_ALIASES.get(parts[1].lower())
        if not name:
            self.send(chat, "Биржа: hl (Hyperliquid)" + ("".join(f", hl{i}" for i in range(2, len(HL_SLOTS) + 1)) + " (другие аккаунты Hyperliquid)" if len(HL_SLOTS) > 1 else "") + ", bybit, upscale или blofin.")
            return
        patch = {}
        for tok in parts[2:]:
            if tok.lower() == "reset":
                patch = {k: None for k in self.EX_KEYS}
                break
            k, sep, v = tok.partition("=")
            if not sep or k not in self.EX_KEYS:
                self.send(chat, f"Не понял «{esc(tok)}». Формат: ключ=значение, ключи: {', '.join(self.EX_KEYS)}.")
                return
            if v in ("-", "none", "default"):
                patch[k] = None
            elif k == "entry_limit_dir":
                patch[k] = v
            else:
                try:
                    patch[k] = float(v)
                except ValueError:
                    self.send(chat, f"{esc(k)}: нужно число.")
                    return
        if not patch:
            self.ui.open(chat, user, f"cx:{c['id']}")
            return
        try:
            over = manage.set_ex_over(self.db, self.adapter_for(user["id"], name), user["id"], c["id"], name, **patch)
        except manage.ManageError as e:
            self.send(chat, f"⚠️ {esc(str(e))}")
            return
        self.send(chat, f"✅ <b>#{c['id']} {esc(c['name'])}</b> на {EXCHANGE_LABELS[name]}: " + (fm.over_line(over) if over else "настройки биржи убраны — берётся из конфига") + ". Действует на новые входы на этой бирже; открытые позиции не меняются.")

    def cmd_list(self, chat, user, arg):
        self.send(chat, fm.list_message(self.db.list_configs(user["id"])))
        subs = self.db.tradfi_subs(user["id"])                                       # конфиги TradFi включаются на сайте; здесь только показываются
        if subs:
            self.send(chat, fm.tradfi_list(subs))

    def cmd_remove(self, chat, user, arg):
        c = self._cfg(chat, user, arg)
        if c:
            try:
                manage.remove_config(self.db, user["id"], c["id"], self.adapters_for(user["id"]))
            except manage.ManageError as e:
                self.send(chat, f"⚠️ {esc(str(e))}")
                return
            self._fp.pop(c["id"], None)
            self.send(chat, f"🗑 Конфиг <b>{esc(c['name'])}</b> удалён. Открытая на бирже позиция (если была) осталась со своими стопом и тейками — бот её больше не ведёт.")

    def cmd_pause(self, chat, user, arg):
        c = self._cfg(chat, user, arg)
        if c:
            self.db.update_config(c["id"], paused=True)
            self.send(chat, f"⏸ <b>{esc(c['name'])}</b> на паузе — сигналы не приходят. /resume {c['id']}")

    def cmd_resume(self, chat, user, arg):
        c = self._cfg(chat, user, arg)
        if c:
            self.db.update_config(c["id"], paused=False, baseline=False, last_ts=0)      # за время паузы сигналы не накапливаем
            self._fp.pop(c["id"], None)
            self.send(chat, f"▶️ <b>{esc(c['name'])}</b> снова активен. Сигналы, пропущенные на паузе, не присылаются.")
            self._wake.set()

    def cmd_rename(self, chat, user, arg):
        ref, _, new = arg.partition(" ")
        c = self._cfg(chat, user, ref)
        if not c:
            return
        new = new.strip()
        if not new:
            self.send(chat, "Формат: /rename &lt;№|имя&gt; &lt;новое имя&gt;")
            return
        try:
            self.db.update_config(c["id"], name=new[:60])
        except DbError:
            self.send(chat, "Такое имя уже занято.")
            return
        self.send(chat, f"✏️ Теперь: <b>#{c['id']} {esc(new[:60])}</b>")

    def cmd_get(self, chat, user, arg):
        c = self._cfg(chat, user, arg)
        if c:
            body = json.dumps({"format": "maverick-config", "version": 1, "name": c["name"], "tf": c["tf"], "params": c["params"]}, ensure_ascii=False, indent=2)
            try:
                self.tg.send_document(chat, f"maverick-config_{c['id']}.json", body.encode("utf-8"), caption=c["name"])
            except TelegramError as e:
                self.send(chat, f"Не удалось отправить файл: {esc(str(e))}")

    def cmd_stats(self, chat, user, arg):
        c = self._cfg(chat, user, arg)
        if not c:
            return
        try:
            res = self.engine.evaluate(c["params"])
        except EvalError as e:
            self.send(chat, f"⚠️ {esc(str(e))}")
            return
        parts = [f"📋 <b>#{c['id']} {esc(c['name'])}</b>\n{esc(fm.config_summary(c))}", fm.stats_block(res["stats"]["total"], c["params"], res["range"]), fm.sizing_line(res)]
        top = res.get("top") or {}
        if top.get("enabled"):
            parts.append(fm.stats_block(top["stats"], c["params"], None, title="🪙 <b>Топ-коины</b>")
                         + (f"\n<i>Окон свечей без данных: {top['pending']['windows']}</i>" if top["pending"]["windows"] else ""))
        self.send(chat, "\n\n".join(parts))

    def cmd_positions(self, chat, user, arg):
        """Открытые позиции по конфигам (без номера — по всем непаузным) и их результат на текущий момент по расчёту бэктеста."""
        subs = self.db.tradfi_subs(user["id"])
        if arg.strip().lower() == "tradfi":
            for sub in subs:
                self.send(chat, fm.tradfi_positions(sub))
            if not subs:
                self.send(chat, "Конфигов TradFi нет: включите их на сайте (панель TradFi → «Сигналы в Telegram»).")
            return
        if arg.strip():
            c = self._cfg(chat, user, arg.strip())
            cfgs = [c] if c else []
        else:
            cfgs = [c for c in self.db.list_configs(user["id"]) if not c["paused"] and c["baseline"]]
            if not cfgs and not subs:
                self.send(chat, "Нет посчитанных конфигов. /list — список.")
                return
            for sub in subs:
                self.send(chat, fm.tradfi_positions(sub))
        for c in cfgs:
            try:
                res = self.engine.evaluate(c["params"])
            except EvalError as e:
                self.send(chat, f"⚠️ <b>#{c['id']} {esc(c['name'])}</b>: {esc(str(e))}")
                continue
            sym = c["params"]["symbol"]
            last_ts = res["range"]["candles_last_ts"]
            price_now = None
            try:
                price_now = self.engine.price_fn(sym) if self.b.live_price else None
                if not price_now:
                    price_now = self.engine.store.candles(sym)[-1][4]
            except (KeyError, IndexError, FileNotFoundError):
                pass
            self.send(chat, fm.positions_message(c, res, price_now, last_ts))

    cmd_pos = cmd_positions

    def cmd_check(self, chat, user, arg):
        self._force.add(user["id"])
        self._wake.set()
        self.send(chat, "🔎 Проверка запущена — новые сигналы (если есть) придут отдельными сообщениями. Если идёт долгий подсчёт, он сначала завершится: остановить — /cancel.")

    def cmd_cancel(self, chat, user, arg):
        """Останавливает текущий подсчёт/загрузку свечей. Конфиги, которые ещё не были посчитаны до конца, ставятся на паузу (вернуть: /resume)."""
        if self._cycle_lock.locked():                       # прерывать есть что, только если подсчёт сейчас идёт
            self._cancel.add(user["id"])
        paused = []
        for c in self.db.list_configs(user["id"]):
            if not c["baseline"] and not c["paused"]:
                self.db.update_config(c["id"], paused=True)
                paused.append(f"#{c['id']} {esc(c['name'])}")
        self.send(chat, "⛔ Остановил подсчёт." + (f"\nНа паузе (ещё не посчитаны): {', '.join(paused)}. Вернуть по одному: /resume &lt;№&gt;." if paused else ""))

    def cmd_status(self, chat, user, arg):
        rows = ["📡 <b>Состояние</b>", f"Аккаунт: <b>{esc(user['login'])}</b>"]
        for src in self.s.sources.values():
            try:
                last = self.engine.store.latest(src.id)
            except (FileNotFoundError, KeyError):
                last = None
            rows.append(f"{esc(src.label)}: " + (f"последний отчёт {fm.ts_str(last['ts'])} (DG {fm.num(last['dg'])} · DL {last['dl']:.2f} · DS {last['ds']:.2f})" if last else "нет данных"))
        if self.sync:
            snap = self.sync.snapshot()
            if snap["enabled"]:
                for x in snap["sources"]:
                    rows.append(f"Подгрузка {esc(x['label'])}: {x['status']}" + (f" — {esc(str(x['error'])[:150])}" if x["error"] else ""))
            else:
                rows.append(f"Подгрузка сообщений выключена: {esc(snap['reason'] or '')}")
        else:
            rows.append("Подгрузка сообщений: за неё отвечает backend (или файлы истории обновляются вручную).")
        rows.append(f"Ваших конфигов: {len(self.db.list_configs(user['id']))} · цикл каждые {self.b.poll_sec:g} с"
                    + (f" · последний цикл {fm.ts_str(self.last_cycle * 1000)}" if self.last_cycle else ""))
        self.send(chat, "\n".join(rows))

    # ---------------- цикл проверки сигналов ----------------
    def cycle(self, force=False, only_user=None):
        """Проходит по конфигам всех привязанных пользователей. Одинаковые параметры считаются один раз за цикл.
        Сначала уже посчитанные конфиги (их сигналы не ждут чужих долгих загрузок), потом новые. Перед каждым конфигом он читается из базы
        заново, поэтому /pause, /remove и /cancel действуют до того, как до конфига дойдёт очередь."""
        with self._cycle_lock:
            self._beat("bot_cycle_start")
            try:
                self._tick_legs()
            except Exception:
                log.exception("ордера ног пирамидинга")
            try:
                self._tick_pending()
            except Exception:
                log.exception("ожидающие входы")
            forced, self._force = self._force, set()
            users = {u["id"]: u for u in self.db.list_users() if u["telegram_id"] and not u["disabled"]}
            memo = {"eval": {}, "candles": {}, "top": {}}
            todo = sorted(self.db.list_configs(), key=lambda c: (not c["baseline"], c["id"]))
            for stale in todo:
                cfg = self.db.get_config(stale["id"])
                user = users.get(stale["user_id"])
                if not cfg or not user or cfg["paused"] or (only_user and cfg["user_id"] != only_user):
                    continue
                if user["id"] in self._cancel:
                    continue
                try:
                    self._process(cfg, user, force or user["id"] in forced, memo)
                except Cancelled:
                    log.info("подсчёт %s отменён пользователем %s", cfg["name"], user["login"])
                except Exception as e:                       # сбой одного конфига не останавливает остальные
                    log.exception("конфиг %s (%s)", cfg["name"], user["login"])
                    err = (str(e) or type(e).__name__)[:300]
                    if err != cfg["error"]:                  # о новой ошибке сообщаем один раз, а не каждый цикл
                        self.send(user["telegram_id"], f"⚠️ <b>#{cfg['id']} {esc(cfg['name'])}</b>: {esc(err)}\nПовторю автоматически; остановить — /cancel или /pause {cfg['id']}.")
                    self.db.update_config(cfg["id"], error=err)
            self._download_top(memo, users)
            self._cancel.clear()
        self.last_cycle = self.clock()
        self._beat("bot_cycle")
        try:
            self._send_digests()
        except Exception:
            log.exception("сводки")

    def _beat(self, key):
        """Пульс для сторожа (watchdog.py): время последнего цикла."""
        try:
            self.db.set_meta(key, self.clock())
        except Exception:
            log.warning("не записать пульс %s", key)

    def _evaluate(self, params, memo, user):
        """Свечи актива обновляются и расчёт делается один раз на одинаковые параметры, даже если они у разных пользователей."""
        key = json.dumps(params, sort_keys=True, default=str)
        if key not in memo["eval"]:
            sym = params["symbol"]
            if sym not in memo["candles"]:
                if not self.engine.store.has_candles(sym):
                    self.send(user["telegram_id"], f"⏳ Свечей <b>{esc(sym)}</b> ещё нет — скачиваю историю с первого отчёта. "
                                                   "Первый раз это занимает несколько минут (по одной загрузке на актив). Остановить: /cancel")

                def progress(count, ts):
                    if user["id"] in self._cancel:
                        raise Cancelled()

                memo["candles"][sym] = self.engine.refresh_candles(sym, progress)
            memo["eval"][key] = (self.engine.evaluate(params), memo["candles"][sym])
        return memo["eval"][key]

    def _process(self, cfg, user, force, memo):
        p, chat = cfg["params"], user["telegram_id"]
        fp = (fingerprint(self.s, p), int(self.clock() // FILL_CHECK_SEC))     # исполнения зависят от свечей, которые обновляются независимо от истории отчётов — пересчёт раз в 5 минут
        if not force and cfg["baseline"] and self._fp.get(cfg["id"]) == fp and not cfg["catchup"]["armed"]:
            return
        res, warn = self._evaluate(p, memo, user)
        if any(cid == cfg["id"] for cid, _ in self._retry_ids):  # вход, который не удался до перезапуска (на какой-то бирже)
            self._retry_ids = {x for x in self._retry_ids if x[0] != cfg["id"]}
            self._retry_open(cfg, res, chat)
        label = self.s.sources[p["source"]].label
        upd = {"error": None}
        if not cfg["baseline"]:
            # первый расчёт: фиксируем текущее состояние, чтобы не засыпать старыми сигналами, и присылаем карточку конфига
            upd.update(last_ts=max([s["ts"] for s in res["last_signals"] if not s["trend_blocked"]], default=0), baseline=True, ready=self._ready_key(res),
                       fill_ts=max([e["ts"] for e in self.engine.fill_events(res)], default=0))
            self.send(chat, fm.accepted_message(cfg, res))
        else:
            fresh = self.engine.new_signals(res, cfg["last_ts"], self.engine.price_fn(p["symbol"]) if self.b.live_price else None)
            seen = [s["ts"] for s in res["last_signals"] if not s["trend_blocked"]]
            if seen:
                upd["last_ts"] = max(cfg["last_ts"], max(seen))         # повторные подтверждения серии тоже «просмотрены»
            sent = 0
            for sig in fresh:
                age_min = (self.clock() * 1000 - sig["ts"]) / 60000
                if age_min > self.b.max_age_min:
                    log.info("сигнал %s по %s устарел (%.0f мин) — пропущен", sig["ts"], cfg["name"], age_min)
                    continue
                report = self.engine.report(p, sig["ts"])
                entry = self.engine.price_fn(p["symbol"]) if self.b.live_price else None
                plan = self._plan_now(cfg, p, sig["side"], entry, res)
                top = self.engine.top_plan(res, sig, report) if p.get("top_enabled") else None
                self.send(chat, fm.signal_message(cfg, res, sig, report, plan, entry, top, label, stale_note=warn))
                self._auto_open(cfg, res, sig, plan)
                sent += 1
            if sent:
                upd["alerts"] = cfg["alerts"] + sent
            try:
                self._adopt_legs(cfg, res)                           # позиция с доборами, открытая до учёта по ногам
            except Exception:
                log.exception("восстановление ног %s", cfg["name"])
            self._send_fills(cfg, res, chat, label, upd)             # исполнения в счётчик «сигналов» (alerts) не входят
            self._retry_stopped(cfg, chat)                           # закрытие по стопу из расчёта, которое не удалось, — повторить
            self._sync_stops(cfg, res, chat)                         # «не ставить SL, пока метрики сильны»: стоп на бирже — как в расчёте сейчас
            self._market_stop(cfg, res, chat)                        # «стоп-лосс по маркету»: на новом отчёте закрыть по рынку, если метрики ниже порогов, а цена за стопом
            self._send_ready(cfg, res, chat, label, upd, entered=sent > 0)
        self.db.update_config(cfg["id"], **upd)
        if cfg["catchup"]["armed"]:                                  # «догнать свежий сигнал»: один заход после включения автомода
            self.db.set_catchup(cfg["user_id"], cfg["id"], armed=False)
            if cfg["any_open"] and cfg["catchup"]["on"]:
                self._catch_up(cfg, res, chat)
        self._fp[cfg["id"]] = fp
        # окна свечей топ-коинов для статистики докачиваются в конце цикла, с ограничением по времени (карточка и сигналы от них не зависят)
        if p.get("top_enabled"):
            wins, _ = self.engine.pending_windows(res, self.b.top_windows)
            for w in wins:
                memo["top"].setdefault(w, set()).add(cfg["id"])

    @staticmethod
    def _ready_key(res):
        """Состояние «ждёт подтверждения»: 'long|cool,liq' (несколько сторон через ';'), пусто — ничего не ждёт."""
        return ";".join(f"{x['side']}|{','.join(x['waiting'])}{'|add' if x.get('add') else ''}" for x in res.get("ready_now") or [])

    def _send_ready(self, cfg, res, chat, label, upd, entered):
        """Сообщение, когда конфиг готов к входу и ждёт фильтр (откат / ликвидации / тренд), и когда набор ожидаемых условий меняется;
        при отмене (серия прервалась без входа) — короткое сообщение. Первое состояние у конфига без отметки фиксируется молча."""
        key = self._ready_key(res)
        prev = cfg.get("ready")
        if prev is None or key == prev:
            if prev is None:
                upd["ready"] = key
            return
        upd["ready"] = key
        if key:
            self.send(chat, fm.ready_message(cfg, res, res["ready_now"], label))
        elif prev and not entered:
            self.send(chat, fm.ready_cancelled_message(cfg, res, prev))

    # ---------------- автомод: действия ----------------
    def _name(self, cfg, ex):
        """Имя конфига в сообщениях; с биржей, если она не единственная (Bybit, либо у конфига включён автомод и на другой бирже)."""
        tag = ex != "hyperliquid" or any(cfg["ex"][x]["open"] or cfg["ex"][x]["manage"] for x in EXCHANGES if x != ex)
        return f"<b>#{cfg['id']} {esc(cfg['name'])}</b>" + (f" <i>[{EXCHANGE_LABELS.get(ex, ex)}]</i>" if tag else "")

    def _do(self, cfg, kind, symbol, side, fn, details, ad=None, ex="hyperliquid"):
        """Выполняет действие через адаптер биржи и пишет результат в журнал; ошибка адаптера не ломает цикл бота."""
        ad = ad or self.adapter_for(cfg["user_id"], ex)
        trade_log("auto_decision", user=cfg["user_id"], config=cfg["id"], name=cfg["name"], kind=kind, symbol=symbol, side=side, exchange=ad.name, target=ex, **details)
        try:
            res = fn()
            status = res.get("status", "sent")
            trade_log("auto_result", user=cfg["user_id"], config=cfg["id"], kind=kind, status=status, result=res, target=ex)
        except Exception as e:                                  # NotConfigured и ошибки биржи
            res, status = {"error": str(e)}, "error"
            log.warning("автомод %s по %s (%s): %s", kind, cfg["name"], ex, e)
            trade_error("auto_fail", e, user=cfg["user_id"], config=cfg["id"], name=cfg["name"], kind=kind, symbol=symbol, side=side, target=ex)
        self.db.add_auto_log(cfg["user_id"], cfg["id"], kind, symbol, side, status, {**details, **res, "exchange": ad.name, "target": ex})
        return status, res

    def _plan_now(self, cfg, p, side, entry, res=None):
        """План сделки от цены входа entry. В % — как раньше. Стоп / тейки в ATR — по ATR из расчёта конфига на последней свече (res['atr_now']; res нет — конфиг пересчитывается).
        None — нет цены входа или ATR недоступен (причина — в журнале): по такому плану позицию открывать нельзя."""
        if not entry:
            return None
        if not self.engine.uses_atr(p):
            return self.engine.plan(side, entry, p["tps"], p["sl_pct"])
        try:
            return self.engine.plan_for(p, side, entry, ((res if res is not None else self._eval_quiet(cfg)) or {}).get("atr_now"))
        except AtrUnavailable as e:
            trade_log("atr_unavailable", "warn", user=cfg["user_id"], config=cfg["id"], name=cfg["name"], side=side, reason=str(e))
            return None

    def _auto_open(self, cfg, res, sig, plan, only=None):
        """Автомод «открывать по сигналу»: вход или добор по новому сигналу на КАЖДОЙ бирже, где он включён (объём и лимитный вход — по настройкам конфига для этой биржи).
        only — только на этих биржах. Сбой одной биржи не мешает другой."""
        for name in EXCHANGES:
            if cfg["ex"][name]["open"] and (only is None or name in only):
                try:
                    self._open_on(cfg, res, sig, plan, name)
                except Exception as e:
                    log.exception("автомод %s: вход по %s", name, cfg["name"])
                    self.send(self.db.get_user(cfg["user_id"])["telegram_id"], f"⚠️ {self._name(cfg, name)}: вход не выполнен — {esc(str(e) or type(e).__name__)[:300]}")

    def _hold_stop(self, cfg, ex, res, side):
        """Опция конфига «не ставить SL, пока метрики сильны» на бирже: стоп при входе НЕ ставится, если метрики последнего отчёта всё ещё удовлетворяют условию входа (как в расчёте) и на этой
        бирже включено «управлять» (иначе потом стоп поставить некому — и он ставится сразу, как обычно). Не удалось определить — стоп ставится (безопасный вариант)."""
        p = (res or {}).get("params") or {}
        if not cfg["ex"][ex]["manage"]:
            return False
        if p.get("sl_market"):
            return True                                                              # «стоп-лосс по маркету»: стоп-ордера на бирже нет вообще, позицию по правилу закрывает бот (_market_stop)
        if not p.get("sl_hold_strong"):
            return False
        return bool(((res or {}).get("hold_now") or {}).get("long" if side == "long" else "short"))

    def _eval_quiet(self, cfg):
        try:
            return self.engine.evaluate(cfg["params"])
        except Exception:
            log.warning("не удалось пересчитать %s для проверки стопа", cfg["name"])
            return None

    # ---------------- пирамидинг: у каждого входа («ноги») свои стоп и тейки на свой объём ----------------
    def _by_leg(self, cfg, ex, ad, p, side, add):
        """Записывать ли этот вход отдельной ногой. Добор — только если так ведётся уже открытая позиция: открытую раньше (или не ботом) на ходу не перестраиваем.
        Свои стоп и тейки на объём входа (а не «на всю позицию») ставятся при пирамидинге в любом случае — см. legs.enabled."""
        if not legs.enabled(p, ad):
            return False
        if not add:
            return True
        book = legs.load(self.db, cfg["id"], ex, p["symbol"])
        return bool(book and any(x["side"] == side for x in book["legs"]))

    def _record_leg(self, cfg, ex, ad, symbol, side, n, amount, orders, entry_order=None, signal_ts=0):
        amount, n = float(amount or 0), int(n or 1)
        chat = self.db.get_user(cfg["user_id"])["telegram_id"]
        if amount <= 0:
            self.send(chat, f"🚨 {self._name(cfg, ex)}: биржа не сообщила объём {legs.title(n)} — вести его стоп отдельно не получится. Проверьте стоп и тейки на бирже!")
            return
        book = legs.load(self.db, cfg["id"], ex, symbol) or {"user": cfg["user_id"], "symbol": symbol, "legs": [], "size": {}}
        leg = legs.new_leg(n, side, self.clock(), amount, orders or [], entry_order)
        book["symbol"] = symbol
        if not any(x["side"] == side for x in book["legs"]):
            book.setdefault("since", {})[side] = signal_ts          # исполнения расчёта раньше этого сигнала — от прошлой позиции
        book["legs"].append(leg)
        prev = book.setdefault("size", {}).get(side)
        try:
            size = self._position_size(ad, symbol, side)
        except Exception as e:                                       # noqa: BLE001
            log.warning("позиция после входа %s (%s): %s", cfg["name"], ex, e)
            size = 0.0
        book["size"][side] = max(size, (prev or 0.0) + amount)      # биржа может показать новый объём позже
        try:
            legs.mark_seen(ad, leg, legs.live_ids(ad, symbol))
        except Exception as e:                                       # noqa: BLE001
            log.warning("ордера после входа %s (%s): %s", cfg["name"], ex, e)
        legs.save(self.db, cfg["id"], ex, symbol, book)

    @staticmethod
    def _position_size(ad, symbol, side):
        base = symbol.split("/")[0]
        return sum(float(x.get("size") or 0) for x in ad.positions() if (x.get("symbol") or "").split("/")[0] == base and x.get("side") == side)

    def _journal_entries(self, cfg, ex, side):
        """Входы открытой позиции по журналу бота: от последнего первого входа и его доборы (по порядку)."""
        out = []
        for row in self.db.list_auto_log(cfg["user_id"], 500, config_id=cfg["id"]):                # сначала новые
            d = row["details"]
            if row["kind"] not in ("open", "add", "protect") or row["status"] != "sent" or row["side"] != side or d.get("target") != ex \
                    or str(row["symbol"]).split("/")[0] != cfg["params"]["symbol"].split("/")[0]:
                continue
            out.append(row)
            if not (row["kind"] == "add" or d.get("add")):
                return out[::-1]
        return []

    def _adopt_legs(self, cfg, res):
        """Стоп ведёт сам бот («не ставить SL, пока метрики сильны», «стоп-лосс по маркету»), а позиция с доборами открыта до учёта по ногам: восстанавливаем её входы
        по журналу — иначе стоп одной ноги закрыл бы всю позицию."""
        p = res["params"]
        calc = [t for t in res["trades"] if t["reason"] == "OPEN"]
        if not calc or not (p.get("sl_hold_strong") or p.get("sl_market")):
            return
        side, sym = calc[0]["side"], p["symbol"]
        numbers = {t["signal_ts"]: t.get("leg", 1) for t in res["trades"] if t.get("group") == calc[0].get("group")}
        for ex in EXCHANGES:
            if not cfg["ex"][ex]["manage"] or legs.load(self.db, cfg["id"], ex, sym):
                continue
            ad = self.adapter_for(cfg["user_id"], ex)
            entries = self._journal_entries(cfg, ex, side) if legs.enabled(p, ad) else []
            if not any(e["details"].get("signal_ts") in numbers for e in entries):            # журнал не о той позиции, что открыта по расчёту
                continue
            book = {"user": cfg["user_id"], "symbol": sym, "legs": [], "size": {}, "since": {side: entries[0]["details"].get("signal_ts") or 0}}
            for e in entries:
                d = e["details"]
                amount = float(d.get("amount") or d.get("size") or 0)
                if amount <= 0:
                    continue
                n = numbers.get(d.get("signal_ts")) or d.get("leg") or (2 if d.get("add") else 1)
                takes = [o for o in d.get("orders") or [] if o.get("kind") == "take"]
                book["legs"].append(legs.new_leg(int(n), side, 0.0, amount, takes, d.get("entry_order")))
            try:
                if not book["legs"] or not self._position_size(ad, sym, side):
                    continue
                ad.clear_stops(sym, side)                        # стоп «на всю позицию» (безубыток) закрыл бы все ноги; свои стопы ног поставит _sync_stops
            except Exception as e:
                log.warning("восстановление ног %s (%s): %s", cfg["name"], ex, e)
                continue
            legs.save(self.db, cfg["id"], ex, sym, book)
            self.send(self.db.get_user(cfg["user_id"])["telegram_id"], f"🧩 {self._name(cfg, ex)}: восстановил по журналу входы открытой позиции — "
                      + ", ".join(f"{legs.name(x['leg'])}: {x['amount']:g}" for x in book["legs"])
                      + ". Теперь стоп каждого касается только его объёма. Проверьте позицию на бирже.")

    def _forget_legs(self, cfg, ex, ad, symbol, side):
        book = legs.load(self.db, cfg["id"], ex, symbol)
        if book and any(x["side"] == side for x in book["legs"]):
            legs.forget(ad, book, side)
            legs.save(self.db, cfg["id"], ex, symbol, book)

    def _tick_legs(self):
        """Раз в цикл: что исполнилось на бирже у ног — сработавший стоп снимает тейки своей ноги, исполнившийся тейк уменьшает её стоп."""
        for k, _ in self.db.meta_items(legs.PREFIX):
            try:
                _, cid, ex, coin = k.split(":", 3)
                self._sync_legs(int(cid), ex, coin)
            except Exception as e:
                log.warning("сверка ордеров ног %s: %s", k, e)

    def _sync_legs(self, cfg_id, ex, symbol):
        """Сверка ног конфига на бирже и отложенные закрытия ног по расчёту. -> учёт после сверки (None — нечего вести)."""
        book = legs.load(self.db, cfg_id, ex, symbol)
        if not book:
            return None
        user = self.db.get_user(book["user"])
        if not user:
            legs.save(self.db, cfg_id, ex, symbol, None)
            return None
        ad = self.adapter_for(book["user"], ex)
        if not ad.real:
            return None
        events = legs.sync(ad, book, self.clock())
        legs.save(self.db, cfg_id, ex, symbol, book)
        cfg = self.db.get_config(cfg_id)
        chat = user["telegram_id"]
        name = self._name(cfg, ex) if cfg else f"<b>#{cfg_id}</b> <i>[{EXCHANGE_LABELS.get(ex, ex)}]</i> (конфиг удалён)"
        for kind, leg, info in events:
            what = legs.title(leg["leg"])
            if kind == "stopped":
                self.db.add_auto_log(book["user"], cfg_id, "leg_stop", book["symbol"], leg["side"], "info", {"leg": leg["leg"], "stop": info, "exchange": ad.name, "target": ex})
                self.send(chat, f"🛑 {name}: сработал стоп {what} ({fm.price(info)}) — закрылась только эта часть, её тейки снимаю. Остальные входы остаются со своими стопами.")
            elif kind == "stop_lost":
                self.send(chat, f"⚠️ {name}: стоп {what} ({fm.price(info)}) пропал с биржи, а позиция не уменьшилась — эта часть сейчас без стопа. Проверьте на бирже!")
            elif kind == "restop_failed":
                self._leg_alert((cfg_id, ex, kind, leg["leg"]), chat, f"⚠️ {name}: не удалось уменьшить стоп {what} после тейка: {esc(str(info)[:200])}. Повторю при следующей проверке.")
            else:
                self._leg_alert((cfg_id, ex, kind, leg["leg"]), chat, f"🚨 {name}: не удалось снять ордера закрытой части ({what}): {esc(str(info)[:200])}. Повторю; проверьте ордера на бирже — "
                                                  "оставшись, они закрыли бы часть других входов!")
        if cfg and cfg["ex"][ex]["manage"]:
            self._run_leg_closes(cfg, ex, ad, book, chat)
        return book

    def _leg_alert(self, key, chat, text):
        """Сбой по ногам — не чаще раза в час на одну причину (проверка идёт каждый цикл)."""
        prev = self._sl_err.get(key)
        if not prev or self.clock() - prev[1] > self.SL_SYNC_MSG_SEC:
            self._sl_err[key] = (text, self.clock())
            self.send(chat, text)

    def _run_leg_closes(self, cfg, ex, ad, book, chat):
        """Закрытия ног по расчёту (leg['close']): только остаток этой ноги. Стоп ноги пропал, а исполнение ещё не подтверждено, — ждём, иначе закрыли бы чужую часть."""
        for leg in book["legs"]:
            c = leg.get("close")
            if not c or leg["done"] or (leg["stop"] or {}).get("miss"):
                continue
            amount = leg["left"]
            st, r = self._do(cfg, c["kind"], book["symbol"], leg["side"], lambda: legs.close(ad, book["symbol"], leg),
                             {"ts": c["ts"], "leg": leg["leg"], "amount": amount, "reason": c["why"]}, ad=ad, ex=ex)
            if st == "error":
                self._leg_alert((cfg["id"], ex, "close", leg["leg"]), chat, f"🚨 {self._name(cfg, ex)}: не удалось закрыть {legs.name(leg['leg'])} ({c['why']}): {esc(str(r.get('error'))[:250])}. "
                                                     "Повторю при следующей проверке — проверьте позицию на бирже!")
                continue
            leg.pop("close", None)
            if st == "sent":
                self.send(chat, f"✂️ {self._name(cfg, ex)}: {c['why']} — закрыл по рынку только объём {legs.title(leg['leg'])} ({amount:g}).")
        legs.save(self.db, cfg["id"], ex, book["symbol"], book)

    def _close_leg(self, cfg, ex, symbol, side, n, kind, why, ts):
        """Помечает ногу к закрытию и сразу сверяет и закрывает. -> False — нога не ведётся."""
        book = legs.load(self.db, cfg["id"], ex, symbol)
        leg = legs.find(book, side, n)
        if not leg:
            return False
        if not leg["done"]:
            leg["close"] = {"kind": kind, "why": why, "ts": ts}
            legs.save(self.db, cfg["id"], ex, symbol, book)
            try:
                self._sync_legs(cfg["id"], ex, symbol)
            except Exception as e:
                log.warning("закрытие ноги %s (%s): %s", cfg["name"], ex, e)
                self._leg_alert((cfg["id"], ex, "close", n), self.db.get_user(cfg["user_id"])["telegram_id"],
                                f"⚠️ {self._name(cfg, ex)}: биржа не ответила — {why}; закрытие повторю при следующей проверке: {esc(str(e)[:200])}")
        return True

    def _leg_fill(self, cfg, res, ev, ex, ad):
        """Исполнение из расчёта для позиции, которую ведём по ногам: действие касается только ноги события. -> False — позиция по ногам не ведётся (обычное управление)."""
        side, n = ev["side"], ev.get("leg", 1)
        book = legs.load(self.db, cfg["id"], ex, res["params"]["symbol"])
        if not ad.real or not book or not any(x["side"] == side for x in book["legs"]):
            return False
        if ev["ts"] < (book.get("since") or {}).get(side, 0):        # случилось до сигнала этой позиции — это прошлая, её ног здесь нет
            return True
        p, sym = res["params"], res["params"]["symbol"]
        closing = ev["label"] in ("WKND", "REV", "DS") or (ev["label"] == "SL" and bool(p.get("sl_hold_strong") or p.get("sl_market")))
        if not (closing or ev.get("tp1_be")):
            return True                                              # TP и SL исполняет сама биржа своими ордерами ноги
        if legs.find(book, side, n) is None:                         # ногу этого события бот не открывал (добор не прошёл)
            if closing and not self._other_legs(res, ev):           # по расчёту не остаётся ничего — закрываем всё
                self._do(cfg, "close_reverse" if ev["label"] == "REV" else "close_all_legs", sym, side, lambda: ad.close_market(sym, side, 1.0), {"ts": ev["ts"], "share": 1.0}, ad=ad, ex=ex)
                self._forget_legs(cfg, ex, ad, sym, side)
            return True
        if ev.get("tp1_be"):
            try:
                self._sync_legs(cfg["id"], ex, sym)                  # сколько от ноги осталось после тейка 1
            except Exception as e:
                log.warning("сверка перед безубытком %s (%s): %s", cfg["name"], ex, e)
            book = legs.load(self.db, cfg["id"], ex, sym)
            leg = legs.find(book, side, n)
            if leg and not leg["done"]:
                st, r = self._do(cfg, "move_stop", sym, side, lambda: legs.move_stop(ad, sym, leg, ev["entry"]), {"to": "безубыток", "price": ev["entry"], "ts": ev["ts"], "leg": n}, ad=ad, ex=ex)
                legs.save(self.db, cfg["id"], ex, sym, book)
                if st == "error":
                    self.send(self.db.get_user(cfg["user_id"])["telegram_id"], f"⚠️ {self._name(cfg, ex)}: стоп {legs.title(n)} в безубыток не переставлен: {esc(str(r.get('error'))[:250])}. Прежний стоп остаётся.")
        if closing:
            kind = {"WKND": "close_weekend", "REV": "close_reverse", "DS": "close_ds", "SL": "close_sl"}[ev["label"]]
            why = {"WKND": "закрытие к концу недели", "REV": "разворот", "DS": "выход по deep scalp", "SL": "по расчёту сработал стоп"}[ev["label"]]
            self._close_leg(cfg, ex, sym, side, n, kind, why, ev["ts"])
        return True

    SL_SYNC_MSG_SEC = 3600

    def _sync_stops(self, cfg, res, chat):
        """«Не ставить SL, пока метрики сильны» на бирже. Каждую проверку конфига сверяем стоп на бирже с тем, что должно быть по расчёту СЕЙЧАС:
        метрики остыли — стоп ставится (цена уже за ним — позиция закрывается по рынку, как в расчёте закрылась бы по цене открытия); метрики снова сильны — стоп снимается;
        стоп в безубытке после TP1 от метрик не зависит. Состояния в базе нет — сверка идёт с самой биржей, поэтому после перезапуска бота всё восстанавливается.
        Работает на биржах, где включено «управлять» и счёт подключён."""
        p = res["params"]
        market = bool(p.get("sl_market"))
        if not (p.get("sl_hold_strong") or market) or not res.get("hold_now"):
            return
        legs_open = [t for t in res["trades"] if t["reason"] == "OPEN"]
        if not legs_open:
            return
        side = legs_open[0]["side"]
        d = 1 if side == "long" else -1
        hold = True if market else bool(res["hold_now"]["long" if side == "long" else "short"])          # по маркету SL-ордера нет никогда: остаётся только стоп в безубытке
        prices = [t["entry"] if (t["be"] and t["tp_hits"] >= 1) else t["sl"] for t in legs_open if (t["be"] and t["tp_hits"] >= 1) or not hold]        # действующие стопы: безубыток всегда, SL — когда метрики остыли
        want = None if not prices else (max(prices) if d == 1 else min(prices))          # одна позиция на бирже -> один стоп: самый близкий из действующих
        sym, base = p["symbol"], p["symbol"].split("/")[0]
        for ex in EXCHANGES:
            if not cfg["ex"][ex]["manage"]:
                continue
            ad = self.adapter_for(cfg["user_id"], ex)
            if not ad.real:
                continue
            try:
                if self._sync_leg_stops(cfg, ex, ad, sym, side, legs_open, hold, market, chat):
                    continue
                if not any((x.get("symbol") or "").split("/")[0] == base and x["side"] == side for x in ad.positions()):
                    continue                                                                # на бирже позиции нет — защищать нечего
                have = ad.stop_prices(sym, side)
                name = self._name(cfg, ex)
                if want is None:
                    if have:
                        st, r = self._do(cfg, "sl_sync", sym, side, lambda: {"status": "sent", "removed": ad.clear_stops(sym, side)}, {"action": "снять стоп", "reason": "стоп-лосс по маркету" if market else "метрики снова сильны"}, ad=ad, ex=ex)
                        self._sl_note(cfg, ex, st, r, chat, f"🔓 {name}: стоп-ордер снят — стоп-лосс работает по маркету, позицию по правилу закрывает бот." if market else f"🔓 {name}: метрики снова сильны — стоп снят (как в расчёте).")
                    continue
                if len(have) == 1 and abs(have[0] / want - 1) < 5e-4:
                    continue                                                                # уже стоит где нужно
                price = self.engine.price_fn(sym) if self.b.live_price else None
                if price and (d * (price / want - 1)) <= 0:                                  # цена уже за стопом: в расчёте выход по цене открытия
                    st, r = self._do(cfg, "sl_sync", sym, side, lambda: ad.close_market(sym, side, 1.0), {"action": "закрыть", "reason": "метрики остыли, цена уже за стопом", "stop": want, "price": price}, ad=ad, ex=ex)
                    self._sl_note(cfg, ex, st, r, chat, f"🛑 {name}: метрики остыли, а цена {fm.price(price)} уже за стопом {fm.price(want)} — позиция закрыта по рынку (как в расчёте).")
                    continue
                st, r = self._do(cfg, "sl_sync", sym, side, lambda: ad.set_stop(sym, side, want), {"action": "поставить стоп" if not have else "переставить стоп", "reason": "метрики остыли" if not hold else "безубыток", "stop": want}, ad=ad, ex=ex)
                self._sl_note(cfg, ex, st, r, chat, f"🛡 {name}: {'метрики остыли — ' if not hold else ''}{'поставил' if not have else 'переставил'} стоп {fm.price(want)} (как в расчёте).")
            except Exception as e:
                log.warning("стоп по метрикам %s (%s): %s", cfg["name"], ex, e)
                self._sl_note(cfg, ex, "error", {"error": str(e)}, chat, "")

    def _sync_leg_stops(self, cfg, ex, ad, sym, side, trades, hold, market, chat):
        """То же, что _sync_stops, но у каждой ноги свой стоп на свой объём. -> False — позиция по ногам не ведётся."""
        book = legs.load(self.db, cfg["id"], ex, sym)
        if not book or not any(x["side"] == side for x in book["legs"]):
            return False
        book = self._sync_legs(cfg["id"], ex, sym)
        if book is None:
            return True
        d = 1 if side == "long" else -1
        name = self._name(cfg, ex)
        for t in trades:
            leg = legs.find(book, side, t.get("leg", 1))
            if not leg or leg["done"] or leg.get("close"):
                continue
            be = t["be"] and t["tp_hits"] >= 1
            want = t["entry"] if be else (None if hold else t["sl"])
            have = leg["stop"]["price"] if leg["stop"] else None
            what = legs.title(leg["leg"])
            if want is None:
                if have:
                    st, r = self._do(cfg, "sl_sync", sym, side, lambda: legs.remove_stop(ad, sym, leg) or {"status": "sent"},
                                     {"action": "снять стоп", "leg": leg["leg"], "reason": "стоп-лосс по маркету" if market else "метрики снова сильны"}, ad=ad, ex=ex)
                    self._sl_note(cfg, ex, st, r, chat, f"🔓 {name}: стоп {what} снят — " + ("стоп-лосс работает по маркету." if market else "метрики снова сильны (как в расчёте)."))
                continue
            if have and abs(have / want - 1) < 5e-4:
                continue
            price = self.engine.price_fn(sym) if self.b.live_price else None
            if price and d * (price / want - 1) <= 0:
                self._close_leg(cfg, ex, sym, side, leg["leg"], "sl_sync", f"метрики остыли, а цена {fm.price(price)} уже за стопом {fm.price(want)}", t["entry_ts"])
                book = legs.load(self.db, cfg["id"], ex, sym) or {"symbol": sym, "legs": []}
                continue
            st, r = self._do(cfg, "sl_sync", sym, side, lambda: legs.move_stop(ad, sym, leg, want),
                             {"action": "поставить стоп" if not have else "переставить стоп", "leg": leg["leg"], "reason": "безубыток" if be else "метрики остыли", "stop": want}, ad=ad, ex=ex)
            legs.save(self.db, cfg["id"], ex, sym, book)
            self._sl_note(cfg, ex, st, r, chat, f"🛡 {name}: {'поставил' if not have else 'переставил'} стоп {what}: {fm.price(want)} (как в расчёте).")
        legs.save(self.db, cfg["id"], ex, sym, book)
        return True

    def _market_stop_legs(self, cfg, ex, sym, side, trades, price, strong, rep_ts, chat):
        """«Стоп-лосс по маркету» для позиции по ногам: закрывается только нога, за стоп которой ушла цена. -> False — позиция по ногам не ведётся."""
        book = legs.load(self.db, cfg["id"], ex, sym)
        if not book or not any(x["side"] == side for x in book["legs"]):
            return False
        d = 1 if side == "long" else -1
        hit = [t for t in trades if d * (price / t["sl"] - 1) <= 0]
        hit = [(t, legs.find(book, side, t.get("leg", 1))) for t in hit]
        hit = [(t, leg) for t, leg in hit if leg and not leg["done"]]
        if hit and strong:
            self.send(chat, f"⏳ {self._name(cfg, ex)}: цена {fm.price(price)} за стопом {', '.join(legs.title(x['leg']) for _, x in hit)}, но метрики отчёта {fm.ts_str(rep_ts)[11:]} "
                            "всё ещё выше порогов входа — не закрываю (стоп-лосс по маркету), жду следующего отчёта.")
            return True
        for t, leg in hit:
            self._close_leg(cfg, ex, sym, side, leg["leg"], "sl_market", f"отчёт {fm.ts_str(rep_ts)[11:]} ниже порогов входа, а цена {fm.price(price)} за стопом {fm.price(t['sl'])}", rep_ts)
        return True

    def _market_stop(self, cfg, res, chat):
        """«Стоп-лосс по маркету»: стоп-ордера на бирже нет, решает отчёт. Для каждого НОВОГО отчёта (его время хранится в базе по конфигу и бирже, поэтому после перезапуска он не обрабатывается дважды):
        цена за стопом и метрики ниже порогов входа — позиция закрывается по рынку; цена за стопом, но метрики сильны — ждём следующий отчёт; цена выше стопа — ничего.
        Работает на биржах, где включено «управлять» и счёт подключён. Стоп в безубытке после TP1 — обычный ордер, сюда не входит. Устаревший отчёт (бот не работал дольше SIGNALBOT_MAX_AGE_MIN) не применяется."""
        p = res["params"]
        hn = res.get("hold_now")
        if not p.get("sl_market") or not hn:
            return
        legs_open = [t for t in res["trades"] if t["reason"] == "OPEN" and not (t["be"] and t["tp_hits"] >= 1)]
        if not legs_open:
            return
        side = legs_open[0]["side"]
        d = 1 if side == "long" else -1
        stop = max(t["sl"] for t in legs_open) if d == 1 else min(t["sl"] for t in legs_open)          # одна позиция на бирже — самый близкий из стопов ног
        strong, rep_ts = bool(hn["long" if side == "long" else "short"]), hn["report_ts"]
        sym, base = p["symbol"], p["symbol"].split("/")[0]
        age = (self.clock() * 1000 - rep_ts) / 60000
        for ex in EXCHANGES:
            if not cfg["ex"][ex]["manage"]:
                continue
            ad = self.adapter_for(cfg["user_id"], ex)
            if not ad.real:
                continue
            key = f"slm:{cfg['id']}:{ex}"
            try:
                if rep_ts <= float(self.db.get_meta(key, 0) or 0):
                    continue                                                                  # этот отчёт уже учтён
                if not any((x.get("symbol") or "").split("/")[0] == base and x["side"] == side for x in ad.positions()):
                    self.db.set_meta(key, rep_ts)
                    continue
                if age > self.b.max_age_min:
                    self.db.set_meta(key, rep_ts)                                             # отчёт давно устарел (бот не работал): по нему не действуем, ждём следующий
                    continue
                price = self.engine.price_fn(sym) if self.b.live_price else None
                if not price:
                    continue                                                                  # цены нет — повторим при следующей проверке
                name = self._name(cfg, ex)
                if self._market_stop_legs(cfg, ex, sym, side, legs_open, price, strong, rep_ts, chat):
                    self.db.set_meta(key, rep_ts)
                    continue
                if d * (price / stop - 1) > 0:                                                # цена выше стопа (для лонга): ничего не делаем
                    self.db.set_meta(key, rep_ts)
                    continue
                if strong:
                    self.db.set_meta(key, rep_ts)
                    self.send(chat, f"⏳ {name}: цена {fm.price(price)} за стопом {fm.price(stop)}, но метрики отчёта {fm.ts_str(rep_ts)[11:]} всё ещё выше порогов входа — не закрываю (стоп-лосс по маркету), жду следующего отчёта.")
                    continue
                st, r = self._do(cfg, "sl_market", sym, side, lambda: ad.close_market(sym, side, 1.0), {"stop": stop, "price": price, "report_ts": rep_ts, "reason": "отчёт ниже порогов, цена за стопом"}, ad=ad, ex=ex)
                if st == "error":
                    self._sl_note(cfg, ex, st, r, chat, "")                                   # метка не ставится: повторим при следующей проверке
                    continue
                self.db.set_meta(key, rep_ts)
                self._sl_note(cfg, ex, st, r, chat, f"🛑 {name}: отчёт {fm.ts_str(rep_ts)[11:]} ниже порогов входа, а цена {fm.price(price)} всё ещё за стопом {fm.price(stop)} — позиция закрыта по рынку (стоп-лосс по маркету).")
            except Exception as e:
                log.warning("стоп по маркету %s (%s): %s", cfg["name"], ex, e)
                self._sl_note(cfg, ex, "error", {"error": str(e)}, chat, "")

    def _sl_note(self, cfg, ex, status, r, chat, ok_text):
        """Сообщение о синхронизации стопа; об ошибке — не чаще раза в час на одну биржу конфига (проверка идёт каждые 5 минут)."""
        key = (cfg["id"], ex)
        errs = self._sl_err
        if status == "error":
            msg = str(r.get("error") or "")
            prev = errs.get(key)
            if not prev or prev[0] != msg or self.clock() - prev[1] > self.SL_SYNC_MSG_SEC:
                errs[key] = (msg, self.clock())
                self.send(chat, f"⚠️ {self._name(cfg, ex)}: не удалось синхронизировать стоп с метриками: {esc(msg[:250])}. Повторю при следующей проверке; проверьте позицию на бирже!")
            return
        errs.pop(key, None)
        if status != "skipped" and ok_text:
            self.send(chat, ok_text)

    def _lev_note(self, cfg, ex, r):
        """Биржа ограничила плечо (Upscale: максимум зависит от счёта и фазы): вход выполнен с допустимым плечом и тем же объёмом — сообщаем, что маржи ушло больше (или меньше)."""
        if not isinstance(r, dict) or not r.get("leverage_clamped"):
            return
        m = r.get("margin")
        self.send(self.db.get_user(cfg["user_id"])["telegram_id"], f"ℹ️ {self._name(cfg, ex)}: плечо {r['leverage_requested']:g}× недоступно на {EXCHANGE_LABELS.get(ex, ex)} — вход выполнен с плечом {r['leverage']:g}× и тем же объёмом"
                  + (f", под него уходит больше маржи ({fm.num(m, 2)} $)." if r["leverage"] < r["leverage_requested"] else ".")
                  + " Своё плечо для биржи: /ex " + f"{cfg['id']} {ex} leverage=…")

    def _open_on(self, cfg, res, sig, plan, ex):
        """Вход или добор по новому сигналу на одной бирже. Перед ордером состояние сверяется с реальной биржей."""
        ecfg = cfg["ex"][ex]
        over = ecfg["over"]
        p = manage.effective_params(res["params"], over)                      # параметры конфига с настройками этой биржи поверх (размер, лимитный вход)
        add = bool(sig.get("pyramid"))
        ad = self.adapter_for(cfg["user_id"], ex)
        base = ecfg.get("base", "config")
        pend = self.db.get_pending(cfg["id"], ex)
        if pend:                                            # по конфигу уже ждёт вход или добор (лимитка / вход по ходу)
            if pend["side"] == sig["side"]:
                trade_log("auto_skipped", "info", user=cfg["user_id"], config=cfg["id"], symbol=p["symbol"], side=sig["side"], target=ex, reason=f"{'добор' if pend.get('pyramid') else 'вход'} по прошлому сигналу уже ждёт исполнения")
                return
            self._cancel_pending(pend, cfg, ad, "пришёл обратный сигнал")
        if plan is None and self.engine.uses_atr(p):                    # стоп и тейки в ATR, а плана нет (нет цены или ATR недоступен): без уровней позицию не открываем
            self._skip_open(cfg, p, sig, add, ad, "стоп и тейки заданы в ATR, а ATR или цена сейчас недоступны — вход без уровней не выполняется", retry=True, ex=ex)
            return
        pre = manage.preflight_open(ad, p["symbol"], sig["side"], add)
        if pre.get("skip"):
            self._skip_open(cfg, p, sig, add, ad, pre["skip"], retry=pre.get("retry", False), ex=ex)
            return
        acc = manage.account_quick(ad, cfg["user_id"], ttl=0) if ad.real else None            # свежий баланс: размер и свободная маржа решают, пройдёт ли ордер
        if acc and pre.get("close_first"):
            acc = {**acc, "free": None}                     # встречная позиция сейчас закроется и освободит маржу — свободную маржу до этого не сверяем
        sz = manage.size_order(self.engine.order_size, res, add, ad, base, acc, over)
        if sz.get("skip"):
            self._skip_open(cfg, p, sig, add, ad, sz["skip"], retry=sz.get("retry", False), ex=ex)
            return
        notional, margin = sz["notional"], sz["margin"]
        if pre.get("close_first"):                          # на бирже позиция в обратную сторону: по правилам стратегии это разворот — сначала закрываем её
            st, r = self._do(cfg, "close_reverse", p["symbol"], pre["close_first"], lambda: ad.close_market(p["symbol"], pre["close_first"], 1.0), {"signal_ts": sig["ts"], "note": "разворот перед входом"}, ad=ad, ex=ex)
            if st == "error":                               # встречная позиция не закрылась — открывать новую поверх неё нельзя
                self._open_failed(cfg, sig, add, f"не удалось закрыть встречную позицию: {r.get('error')}", ex)
                return
            self._forget_legs(cfg, ex, ad, p["symbol"], pre["close_first"])
        why = self._guard_reason(cfg, sig, add, ad, ex, margin)                         # защита портфеля: лимит занятой маржи и пауза стороны (настройки — страница «Портфель»)
        if why:
            self._skip_open(cfg, p, sig, add, ad, why, retry=False, ex=ex)
            return
        if p.get("entry_limit_pct") and (not add or p.get("entry_limit_adds")):       # вход (и, если включено, добор) — лимиткой / по ходу цены, а не по рынку
            self._place_entry_order(cfg, p, sig, ad, base, sz, notional, margin, ex, add=add)
            return
        held = self._hold_stop(cfg, ex, res, sig["side"])                           # «не ставить SL, пока метрики сильны»: вход только с тейками, стоп поставит синхронизация, когда метрики остынут
        own, by_leg = legs.enabled(p, ad), self._by_leg(cfg, ex, ad, p, sig["side"], add)      # пирамидинг: стоп и тейки этого входа — только на его объём
        if by_leg and not add:
            self._forget_legs(cfg, ex, ad, p["symbol"], sig["side"])                # новый первый вход: ордера прошлой позиции той же стороны его не касаются
        st, r = self._do(cfg, "add" if add else "open", p["symbol"], sig["side"],
                         lambda: (ad.open_own if own else ad.open_market)(p["symbol"], sig["side"], notional, (notional / margin) if margin else p["leverage"],
                                                                             None if held else (plan["sl"] if plan else None), [(l["price"], l["share"]) for l in plan["levels"]] if plan else None),
                         {"signal_ts": sig["ts"], "notional": notional, "margin": margin, "leg": sig.get("leg", 1), "size_base": base, "size_note": sz["note"], "stop": ("не ставится: стоп-лосс по маркету" if p.get("sl_market") else "не ставится: метрики сильны") if held else "поставлен"}, ad=ad, ex=ex)
        if st == "error":
            self._open_failed(cfg, sig, add, r.get("error"), ex)
        else:
            self.db.clear_retry(cfg["id"], ex)
            if by_leg and st != "dry_run":
                self._record_leg(cfg, ex, ad, p["symbol"], sig["side"], sig.get("leg", 1), r.get("amount"), r.get("orders"), r.get("entry_order"), sig["ts"])
            self._lev_note(cfg, ex, r)
            if held and st != "dry_run":
                self.send(self.db.get_user(cfg["user_id"])["telegram_id"], f"🔓 {self._name(cfg, ex)}: {'добор' if add else 'вход'} выполнен БЕЗ стоп-ордера — стоп-лосс по маркету (настройка конфига). Бот сам закроет позицию по рынку: "
                                                                           "когда цена дойдёт до стопа, на следующем отчёте с метриками ниже порогов входа и ценой всё ещё за стопом. Между отчётами убыток по позиции на бирже не ограничен."
                                                                           if p.get("sl_market") else
                                                                           f"🔓 {self._name(cfg, ex)}: {'добор' if add else 'вход'} выполнен БЕЗ стопа — метрики сильны (настройка «не ставить SL, пока метрики сильны»). "
                                                                           "Стоп встанет, когда метрики остынут; пока его нет, убыток по позиции на бирже не ограничен.")

    # ---------------- защита портфеля ----------------
    def _guard_reason(self, cfg, sig, add, ad, ex, margin):
        """Правила защиты портфеля (portfolio_guards; те же, что в расчёте на странице «Портфель») для нового входа / добора на бирже ex. -> причина отказа или None.
        Лимит занятой маржи: маржа открытых позиций счёта вместе с новым входом не больше заданной доли капитала на бирже (нет данных счёта — не блокируем). Пауза стороны: за последние
        window_h часов закрылось не меньше N убыточных позиций той же стороны (по расчёту стратегий портфеля, по всем активам) — новая позиция не открывается, сторона стоит pause_h часов;
        доборы к открытой позиции паузой не блокируются. Лимитка / «вход по ходу», поставленные раньше, не перепроверяются."""
        g = portfolio_guards.normalize(self.db.get_pref(cfg["user_id"], "portfolio", {}) or {})
        cap, rule = g["margin_cap_pct"], g["side_pause"]
        if rule and not add:
            why = self._side_pause_reason(cfg["user_id"], sig["side"], rule)
            if why:
                return why
        if cap and ad.real and margin:
            try:
                acc = ad.account()
            except Exception as e:
                log.warning("защита портфеля: не удалось получить счёт %s: %s", ex, e)
                return None
            eq, used = acc.get("equity"), acc.get("used")
            if eq and used is not None and used + margin > cap / 100 * eq + 1e-9:
                return (f"лимит занятой маржи портфеля: уже занято {fm.num(used, 2)} $ + новый {'добор' if add else 'вход'} {fm.num(margin, 2)} $ = {fm.num(used + margin, 2)} $ — "
                        f"это {100 * (used + margin) / eq:.0f}% капитала {fm.num(eq, 2)} $, лимит {cap:g}% (страница «Портфель» → защита портфеля)")
        return None

    def _side_pause_reason(self, uid, side, rule):
        key = f"pfpause:{uid}:{side}"
        now = self.clock()
        until = float(self.db.get_meta(key, 0) or 0)
        if now < until:
            return f"пауза {'лонгов' if side == 'long' else 'шортов'} после серии убытков — до {fm.ts_str(int(until * 1000))[11:]} UTC (страница «Портфель» → защита портфеля)"
        n = portfolio_guards.losing_closes(self._portfolio_closed(uid), side, now * 1000, rule["window_h"])
        if n >= rule["losses"]:
            self.db.set_meta(key, now + rule["pause_h"] * 3600)
            return (f"{n} убыточных закрытий {'лонга' if side == 'long' else 'шорта'} за {rule['window_h']:g} ч (порог {rule['losses']}) — новые {'лонги' if side == 'long' else 'шорты'} "
                    f"на паузе {rule['pause_h']:g} ч (страница «Портфель» → защита портфеля)")
        return None

    def _portfolio_closed(self, uid):
        """Закрытые позиции стратегий пользователя по расчёту: [(время закрытия мс, сторона, результат)]. Считаются стратегии с включённым автомодом «открывать» (где-либо),
        не на паузе и не отключённые из портфеля на странице «Портфель»; позиция закрыта, когда закрыты все её ноги."""
        excl = set((self.db.get_pref(uid, "portfolio", {}) or {}).get("exclude") or [])
        out = []
        for c in self.db.list_configs(uid):
            if c["paused"] or not c["any_open"] or c["id"] in excl:
                continue
            try:
                trades = self.engine.evaluate(c["params"])["trades"]
            except Exception:
                log.warning("защита портфеля: не удалось посчитать %s", c["name"])
                continue
            groups = {}
            for t in trades:
                groups.setdefault(t.get("group"), []).append(t)
            out += portfolio_guards.positions_closed(groups)
        return out

    def _catch_up(self, cfg, res, chat):
        """Автомод включён при включённой опции «догнать сигнал»: входим по ПОСЛЕДНЕМУ сигналу, если он свеж (не старше age_min минут), по расчёту позиция по нему ещё открыта
        и цена не ушла в сторону прибыли больше чем на move_pct % от цены сигнала — иначе вход был бы заметно хуже сигнального.
        Если последний сигнал — ДОБОР к уже открытой по расчёту позиции, догоняется вся позиция: сначала первая нога (по правилам конфига: по рынку или лимиткой), затем сам добор
        (при входе лимиткой добор не ставится — добирать можно только в уже открытую позицию). Цена сверяется с ценой сигнала добора, возраст — тоже по нему."""
        cu, p = cfg["catchup"], res["params"]
        name = f"<b>#{cfg['id']} {esc(cfg['name'])}</b>"
        pending_reason = backtest.LIMIT_PENDING if p.get("entry_limit_pct") else None            # лимитный вход: сигнал, по которому ордер в расчёте ещё ждёт исполнения, — тоже действующий
        taken = [x for x in res["last_signals"] if (x["taken"] or (pending_reason and x.get("reason") == pending_reason)) and not x["trend_blocked"]]
        if not taken:
            self.send(chat, f"⏩ {name}: догонять нечего — среди последних сигналов нет такого, по которому стратегия входила бы.")
            return
        sig = taken[-1]
        trades = res["trades"]
        trade = next((t for t in trades if t["signal_ts"] == sig["ts"]), None)
        avg_owner = next((t for t in trades if sig["ts"] in (t.get("add_signals") or [])), None)       # усреднённая позиция: сигнал добора лежит внутри сделки
        is_add = (trade is not None and trade.get("leg", 1) > 1) or (trade is None and avg_owner is not None)
        age = (self.clock() * 1000 - sig["ts"]) / 60000
        why, ref_px, first = None, None, None
        waiting = trade is None and avg_owner is None and pending_reason and sig.get("reason") == pending_reason
        if trade is None and avg_owner is None and not waiting:
            why = "по последнему сигналу в расчёте нет сделки"
        elif age > cu["age_min"]:
            why = f"последний сигнал {fm.ts_str(sig['ts'])} — {age:.0f} мин назад, а допустимо не больше {cu['age_min']:g}"
        elif is_add:
            held = [t for t in trades if t["reason"] == "OPEN" and t["side"] == sig["side"]]
            if not held:
                why = f"по расчёту стратегии позиция с добором от {fm.ts_str(sig['ts'])} уже закрыта"
            else:
                first = next((t for t in held if t.get("leg", 1) == 1), None)                        # первая нога ещё открыта в расчёте?
                if avg_owner is not None:
                    k = avg_owner["add_signals"].index(sig["ts"]) + 1
                    ref_px = (avg_owner.get("adds") or [{}] * (k + 1))[k].get("price") or avg_owner["entry"]
                else:
                    ref_px = trade["entry"]
        elif waiting:
            ref_px = self._signal_price(p["symbol"], sig["ts"])                                       # ордер ещё ждёт в расчёте: цена сигнала — open свечи входа
        elif trade["reason"] != "OPEN":
            why = f"по расчёту стратегии позиция по сигналу {fm.ts_str(sig['ts'])} уже закрыта ({trade['reason']})"
        else:
            ref_px = trade["entry"]
        price = self.engine.price_fn(p["symbol"]) if self.b.live_price else None
        move = None
        if not why and not ref_px:
            why = "не удалось определить цену сигнала"
        if not why:
            if not price:
                why = "не удалось получить текущую цену — не могу проверить, не ушла ли она"
            else:
                d = 1 if sig["side"] == "long" else -1
                move = d * (price / ref_px - 1) * 100                              # + — цена ушла в сторону прибыли, − — в сторону убытка (вход даже лучше сигнального)
                if move > cu["move_pct"] + 1e-9:
                    why = f"цена уже ушла в сторону прибыли на {move:.2f}% от цены сигнала ({ref_px:g} → {price:g}), допустимо не больше {cu['move_pct']:g}%"
        trade_log("auto_catchup", "warn", user=cfg["user_id"], config=cfg["id"], name=cfg["name"], signal_ts=sig["ts"], side=sig["side"], add=is_add, age_min=round(age, 1), move_pct=None if move is None else round(move, 3), skipped=why)
        if why:
            self.db.add_auto_log(cfg["user_id"], cfg["id"], "catchup", p["symbol"], sig["side"], "skipped", {"signal_ts": sig["ts"], "note": why})
            self.send(chat, f"⏩ {name}: вход по свежему сигналу не выполнен — {esc(why)}.")
            return
        plan = self._plan_now(cfg, p, sig["side"], price, res)
        if plan is None:                                                          # стоп / тейки в ATR, а ATR посчитать нельзя: входить без уровней нельзя
            why = "стоп и тейки заданы в ATR, а ATR сейчас недоступен (свечей меньше периода или рынок стоял) — вход без уровней не выполняю"
            self.db.add_auto_log(cfg["user_id"], cfg["id"], "catchup", p["symbol"], sig["side"], "skipped", {"signal_ts": sig["ts"], "note": why})
            self.send(chat, f"⏩ {name}: вход по свежему сигналу не выполнен — {esc(why)}.")
            return
        side_ru = "в лонг" if sig["side"] == "long" else "в шорт"
        if not is_add:
            self.send(chat, f"⏩ {name}: догоняю сигнал {side_ru} от {fm.ts_str(sig['ts'])} ({age:.0f} мин назад, цена {price:g}, от цены сигнала {fm.pct(move, 2)}).")
            self._auto_open(cfg, res, {"ts": sig["ts"], "side": sig["side"], "pyramid": False, "leg": 1}, plan)
            return
        first_ts = first["signal_ts"] if first is not None else sig["ts"]
        opens = [x for x in EXCHANGES if cfg["ex"][x]["open"]]
        limit_on = {x for x in opens if manage.effective_params(p, cfg["ex"][x]["over"]).get("entry_limit_pct")}      # на этих биржах первая нога — лимиткой, добор к ещё не открытой позиции не ставится
        self.send(chat, f"⏩ {name}: последний сигнал {side_ru} от {fm.ts_str(sig['ts'])} ({age:.0f} мин назад) — добор к позиции, которая по расчёту открыта. Догоняю позицию: сначала первую ногу"
                        + ("" if first is not None else " (первая нога по расчёту уже закрыта — вхожу текущей открытой частью)") + (", потом добор." if not limit_on else f", потом добор. Вход лимиткой{'' if len(opens) == 1 else ' (' + ', '.join(EXCHANGE_LABELS[x] for x in sorted(limit_on)) + ')'}: добор не ставлю — добирать можно только в открытую позицию."))
        self._auto_open(cfg, res, {"ts": first_ts, "side": sig["side"], "pyramid": False, "leg": 1 if first is not None else min(t.get("leg", 1) for t in held)}, plan)
        market = set(opens) - limit_on
        if first is None or not market:
            return
        self._auto_open(cfg, res, {"ts": sig["ts"], "side": sig["side"], "pyramid": True, "leg": (trade or {}).get("leg") or 2}, plan, only=market)

    def _signal_price(self, symbol, ts):
        """Цена сигнала по свечам: open первой свечи не раньше сигнала (или close последней, если свечи входа ещё нет)."""
        try:
            candles = self.engine.store.candles(symbol)
        except (KeyError, FileNotFoundError):
            return None
        if not candles:
            return None
        from bisect import bisect_left
        i = bisect_left([c[0] for c in candles], ts)
        return candles[i][1] if i < len(candles) else candles[-1][4]

    # ---------------- вход лимитным ордером / по ходу цены ----------------
    def _place_entry_order(self, cfg, p, sig, ad, base, sz, notional, margin, ex="hyperliquid", add=False):
        """Сигнал подтверждён, но вход не по рынку, а на X % движения цены от текущей: pullback — лимитный ордер на бирже (откат), breakout — ждём, пока цена дойдёт до уровня по ходу
        (проверяется каждый цикл), и тогда входим по рынку. Ордер живёт entry_limit_ttl_h часов. Стоп и тейки ставятся после исполнения — от цены исполнения.
        p — параметры с настройками этой биржи (entry_limit_*). add — это добор пирамидинга (опция entry_limit_adds): ордер такой же, стоп и тейки — только на добавленный объём."""
        d = 1 if sig["side"] == "long" else -1
        mode, pct, ttl = p.get("entry_limit_dir") or "pullback", p["entry_limit_pct"], p.get("entry_limit_ttl_h") or 4.0
        ref = self.engine.price_fn(p["symbol"]) if self.b.live_price else None
        chat = self.db.get_user(cfg["user_id"])["telegram_id"]
        name = self._name(cfg, ex)
        if not ref:
            self._skip_open(cfg, p, sig, add, ad, f"не удалось получить текущую цену — лимитный {'добор' if add else 'вход'} не поставлен", retry=True, ex=ex)
            return
        level = ref * (1 - d * pct / 100) if mode == "pullback" else ref * (1 + d * pct / 100)
        lev = (notional / margin) if margin else p["leverage"]
        side_ru = "лонг" if d == 1 else "шорт"
        what, sig_txt = ("добор", f"сигнал добора ({side_ru})") if add else ("вход", f"сигнал на {side_ru}")
        details = {"signal_ts": sig["ts"], "notional": notional, "margin": margin, "level": level, "ref": ref, "mode": mode, "pct": pct, "ttl_h": ttl, "size_base": base, "size_note": sz["note"], **({"leg": sig.get("leg")} if add else {})}
        order_id = None
        base_size = None
        if add:                                              # размер позиции сейчас: по нему потом видно, сколько добавилось, если биржа не отдаёт исполнение ордера
            try:
                coin = p["symbol"].split("/")[0]
                base_size = next((x["size"] for x in ad.positions() if (x.get("symbol") or "").split("/")[0] == coin and x["side"] == sig["side"]), None)
            except Exception:
                base_size = None
        if mode == "pullback":
            st, r = self._do(cfg, "limit_add" if add else "limit_entry", p["symbol"], sig["side"], lambda: ad.place_limit_entry(p["symbol"], sig["side"], notional, level, lev), details, ad=ad, ex=ex)
            if st == "error":
                self._open_failed(cfg, sig, add, r.get("error"), ex)
                return
            if st == "dry_run":                              # счёт не подключён: лимитку в симуляции не отслеживаем
                self.send(chat, f"🧪 {name}: симуляция — поставил бы лимитку {'добора ' if add else ''}на {side_ru} по {fm.price(level)} ({pct:g}% {'ниже' if d == 1 else 'выше'} цены {fm.price(ref)}), ордер не отправлялся.")
                return
            order_id = r.get("order_id")
            self._lev_note(cfg, ex, r)
        self.db.set_pending(cfg["id"], cfg["user_id"], sig["ts"], p["symbol"], sig["side"], mode, level, ref, notional, margin, lev, order_id, self.clock() + ttl * 3600, exchange=ex,
                            pyramid=add, leg=sig.get("leg") if add else None, base_size=base_size)
        self.db.clear_retry(cfg["id"], ex)
        if mode == "pullback":
            self.send(chat, f"⏳ {name}: {sig_txt} подтверждён — вместо рынка поставил <b>лимитку {'добора ' if add else ''}{fm.price(level)}</b> ({pct:g}% {'ниже' if d == 1 else 'выше'} цены {fm.price(ref)}), объём {fm.usd(notional).lstrip('+')}. "
                          f"Живёт {ttl:g} ч; стоп и тейки {'добавленного объёма ' if add else ''}встанут после исполнения.")
        else:
            self.send(chat, f"⏳ {name}: {sig_txt} подтверждён — жду движения цены {pct:g}% {'вверх' if d == 1 else 'вниз'} до <b>{fm.price(level)}</b> (от {fm.price(ref)}); тогда {'доберу' if add else 'войду'} по рынку. Ждать буду {ttl:g} ч.")

    def _cancel_pending(self, pend, cfg, ad, reason):
        """Снимает ожидающий вход: лимитку отменяем на бирже; если успела частично исполниться — защищаем то, что набралось."""
        ex = pend.get("exchange", "hyperliquid")
        self.db.clear_pending(pend["config_id"], ex)
        chat = self.db.get_user(pend["user_id"])["telegram_id"]
        name = self._name(cfg, ex) if cfg else f"<b>#{pend['config_id']} ?</b>"
        filled, full = False, False
        if pend["order_id"]:
            st, err = self._state_or_unknown(ad, pend), None
            if st["status"] not in ("filled", "canceled"):     # исполненный или снятый ордер не отменяем: биржа ответила бы ошибкой
                try:
                    ad.cancel_order_id(pend["order_id"], pend["symbol"])
                except Exception as e:
                    err = e
                st = self._state_or_unknown(ad, pend)
            full = st["status"] == "filled"
            if err and st["status"] == "unknown":              # отменить не вышло и судьба ордера неизвестна: возможно, он уже исполнился — смотрим позицию
                try:
                    full = self._fill_shows(pend, self._position_of(ad, pend))
                except Exception as e:
                    log.warning("позиции после неудачной отмены лимитки %s: %s", pend["order_id"], e)
            filled = full or (st.get("filled") or 0.0) > 0
            if err and not filled and st["status"] != "canceled":
                trade_error("auto_fail", err, user=pend["user_id"], config=pend["config_id"], kind="cancel_entry", symbol=pend["symbol"], side=pend["side"], target=ex)
                self.send(chat, f"⚠️ {name}: не удалось отменить лимитку #{pend['order_id']}: {esc(str(err)[:200])}. Проверьте ордера на бирже вручную.")
                return
        self.db.add_auto_log(pend["user_id"], pend["config_id"], "cancel_entry", pend["symbol"], pend["side"], "info" if full else "sent",
                             {"reason": f"{reason}, но ордер уже исполнился" if full else reason, "order_id": pend["order_id"], "level": pend["level"], "target": ex})
        what = "добор" if pend.get("pyramid") else "вход"
        self.send(chat, f"ℹ️ {name}: снимать лимитку ({esc(reason)}) было уже поздно — она исполнилась." if full else f"🚫 {name}: ожидающий {what} по {fm.price(pend['level'])} снят — {esc(reason)}.")
        if filled and cfg:
            self._protect_or_warn(pend, cfg, ad, chat, partial=not full)
        elif filled:
            self.send(chat, f"🚨 {name}: лимитка {pend['order_id']} успела исполниться, а конфига уже нет — стоп и тейки не ставлю. Проверьте позицию на бирже!")

    def _protect_added(self, pend, cfg, ad, chat, partial=False, pos=None):
        """Лимитка ДОБОРА исполнилась (полностью или частично): стоп и тейки ставятся только на добавленный объём, от цены исполнения добора (как у добора по рынку — своя пара стоп/тейки на ногу).
        Объём берём из состояния ордера; если биржа его не отдаёт (Upscale) — как прирост позиции от момента постановки ордера."""
        ex = pend.get("exchange", "hyperliquid")
        name = self._name(cfg, ex)
        side_ru = "лонг" if pend["side"] == "long" else "шорт"
        pos = pos or self._position_of(ad, pend)
        if not pos:
            self.send(chat, f"ℹ️ {name}: лимитка добора исполнена, но открытой позиции на бирже нет (уже закрыта?) — стоп и тейки не ставлю.")
            return
        st = {}
        if pend["order_id"]:
            try:
                st = ad.order_state(pend["order_id"], pend["symbol"]) or {}
            except Exception:
                st = {}
        filled = st.get("filled") or 0.0
        if not filled and pend.get("base_size") is not None:
            filled = max(0.0, pos["size"] - pend["base_size"])
        if filled <= 1e-12:
            self.send(chat, f"⚠️ {name}: лимитка добора исполнилась, но объём добора определить не удалось — стоп и тейки для него НЕ поставлены. Проверьте позицию на бирже!")
            return
        entry = st.get("avg") or pend["level"]
        p = cfg["params"]
        plan = self._plan_now(cfg, p, pend["side"], entry)
        if plan is None:
            self.send(chat, f"🚨 {name}: лимитка добора исполнена по {fm.price(entry)} (добавлено {filled:g}), но стоп и тейки в ATR НЕ поставлены — ATR недоступен. Проверьте позицию на бирже и поставьте уровни вручную!")
            return
        held = bool(p.get("sl_hold_strong") or p.get("sl_market")) and self._hold_stop(cfg, ex, self._eval_quiet(cfg), pend["side"])
        by_leg = self._by_leg(cfg, ex, ad, p, pend["side"], True)
        own = {"own": True} if legs.enabled(p, ad) else {}
        stt, r = self._do(cfg, "protect", pend["symbol"], pend["side"], lambda: ad.protect(pend["symbol"], pend["side"], filled, None if held else plan["sl"], [(l["price"], l["share"]) for l in plan["levels"]], **entry_kw(ad, pend.get("order_id")), **own),
                          {"signal_ts": pend["signal_ts"], "entry": entry, "size": filled, "partial": partial, "add": True, "leg": pend.get("leg"), "stop": "не ставится: метрики сильны" if held else "поставлен"}, ad=ad, ex=ex)
        if stt == "error":
            self.send(chat, f"🚨 {name}: лимитка добора исполнена по {fm.price(entry)}, но стоп/тейки добора НЕ встали: {esc(str(r.get('error'))[:300])}. Проверьте позицию на бирже!")
            return
        if by_leg and stt == "sent":
            self._record_leg(cfg, ex, ad, pend["symbol"], pend["side"], pend.get("leg") or 2, filled, r.get("orders"), pend.get("order_id"), pend["signal_ts"])
        self.send(chat, f"✅ {name}: {'лимитка добора исполнена частично' if partial else 'лимитка добора исполнена'} — к позиции ({side_ru}) добавлено {filled:g} по {fm.price(entry)}. "
                        + ("Стоп НЕ ставлю — метрики сильны (поставлю, когда остынут), " if held else "Стоп и тейки поставлены — ") + f"тейков: {len(plan['levels'])}, на добавленный объём.")

    def _protect_filled(self, pend, cfg, ad, chat, partial=False, pos=None):
        """Лимитка исполнилась (полностью или частично): берём реальную позицию, ставим стоп и тейки от цены исполнения."""
        if pend.get("pyramid"):
            return self._protect_added(pend, cfg, ad, chat, partial, pos=pos)
        ex = pend.get("exchange", "hyperliquid")
        name = self._name(cfg, ex)
        pos = pos or self._position_of(ad, pend)
        if not pos:
            self.send(chat, f"ℹ️ {name}: лимитка исполнена, но открытой позиции на бирже нет (уже закрыта?) — стоп и тейки не ставлю. Проверьте счёт.")
            return
        p = cfg["params"]
        entry = pos.get("entry") or pend["level"]
        plan = self._plan_now(cfg, p, pend["side"], entry)
        if plan is None:
            self.send(chat, f"🚨 {name}: лимитка исполнена по {fm.price(entry)}, но стоп и тейки в ATR НЕ поставлены — ATR недоступен. Проверьте позицию на бирже и поставьте уровни вручную!")
            return
        held = bool(p.get("sl_hold_strong") or p.get("sl_market")) and self._hold_stop(cfg, ex, self._eval_quiet(cfg), pend["side"])
        by_leg = self._by_leg(cfg, ex, ad, p, pend["side"], False)
        own = {"own": True} if legs.enabled(p, ad) else {}
        if by_leg:
            self._forget_legs(cfg, ex, ad, pend["symbol"], pend["side"])
        st, r = self._do(cfg, "protect", pend["symbol"], pend["side"], lambda: ad.protect(pend["symbol"], pend["side"], pos["size"], None if held else plan["sl"], [(l["price"], l["share"]) for l in plan["levels"]], **entry_kw(ad, pend.get("order_id")), **own),
                         {"signal_ts": pend["signal_ts"], "entry": entry, "size": pos["size"], "partial": partial, "stop": "не ставится: метрики сильны" if held else "поставлен"}, ad=ad, ex=ex)
        if st in ("error", "skipped"):
            self.send(chat, f"🚨 {name}: лимитка исполнена по {fm.price(entry)}, но стоп/тейки НЕ встали: {esc(str(r.get('error') or r.get('note'))[:300])}. Проверьте позицию на бирже!")
            return
        if by_leg and st == "sent":
            self._record_leg(cfg, ex, ad, pend["symbol"], pend["side"], 1, pos["size"], r.get("orders"), pend.get("order_id"), pend["signal_ts"])
        self.send(chat, f"✅ {name}: {'лимитка исполнена частично' if partial else 'лимитка исполнена'} — {'лонг' if pend['side'] == 'long' else 'шорт'} {pos['size']:g} по {fm.price(entry)}. "
                        + ((f"Стоп-ордер НЕ ставлю — стоп-лосс по маркету, тейков: {len(plan['levels'])}." if p.get("sl_market") else f"Стоп НЕ ставлю — метрики сильны (поставлю, когда остынут), тейков: {len(plan['levels'])}.") if held else f"Стоп {fm.price(plan['sl'])}, тейков: {len(plan['levels'])}."))

    GONE_WAIT_SEC = 180.0           # лимитки нет среди активных, а позиции ещё не видно: столько ждём, прежде чем делать выводы

    @staticmethod
    def _position_of(ad, pend):
        coin = pend["symbol"].split("/")[0]
        return next((x for x in ad.positions() if (x.get("symbol") or "").split("/")[0] == coin and x["side"] == pend["side"]), None)

    @staticmethod
    def _fill_shows(pend, pos):
        """Видно ли по позиции, что лимитка исполнилась: для входа — позиция есть, для добора — она выросла с момента постановки ордера."""
        if not pend.get("pyramid"):
            return pos is not None
        return pos is not None and pend.get("base_size") is not None and pos["size"] - pend["base_size"] > 1e-12

    @staticmethod
    def _state_or_unknown(ad, pend):
        try:
            return {"filled": 0.0, "status": "unknown", **(ad.order_state(pend["order_id"], pend["symbol"]) or {})}
        except Exception as e:
            log.warning("состояние ордера %s: %s", pend["order_id"], e)
            return {"filled": 0.0, "status": "unknown"}

    def _protect_or_warn(self, pend, cfg, ad, chat, partial=False, pos=None):
        """Защита исполненной лимитки, когда ожидающий вход уже снят с учёта: сбой по дороге не должен пройти молча."""
        try:
            self._protect_filled(pend, cfg, ad, chat, partial, pos=pos)
        except Exception as e:
            log.exception("защита исполненной лимитки %s", pend["order_id"])
            trade_error("auto_fail", e, user=pend["user_id"], config=pend["config_id"], kind="protect", symbol=pend["symbol"], side=pend["side"], target=pend.get("exchange", "hyperliquid"))
            self.send(chat, f"🚨 {self._name(cfg, pend.get('exchange', 'hyperliquid'))}: лимитка исполнена, но стоп и тейки НЕ поставлены: {esc(str(e) or type(e).__name__)[:300]}. Проверьте позицию на бирже!")

    def _limit_gone(self, row, cfg, ad, chat, st, cur):
        """Лимитки нет среди активных: исполнилась или снята. Пропажа из списка ещё не значит «не исполнилась» (позиция может появиться в ответах биржи позже), поэтому
        «вход не состоялся» говорим сразу, только если биржа сама сообщила об отмене; иначе ждём позицию. cur — позиция до добора, уже прочитанная на этом цикле."""
        ex, add = row.get("exchange", "hyperliquid"), bool(row.get("pyramid"))
        name, what = self._name(cfg, ex), "добор" if add else "вход"
        key = (row["config_id"], ex, row["order_id"])
        partly = (st.get("filled") or 0) > 0
        try:
            pos = cur if add else self._position_of(ad, row)
        except Exception as e:                          # позиции не прочитались: ожидающий вход не трогаем, повторим на следующем цикле
            log.warning("позиции после пропажи лимитки %s: %s", row["order_id"], e)
            return
        done = self._fill_shows(row, pos)
        if add:                                          # биржа сама отдала исполненный объём (или сравнить позицию не с чем) — тоже исполнение
            done = done or partly or (row.get("base_size") is None and st["status"] == "filled")

        def finish():
            self._gone.pop(key, None)
            self.db.clear_pending(row["config_id"], ex)

        def note(reason):
            self.db.add_auto_log(row["user_id"], row["config_id"], "cancel_entry", row["symbol"], row["side"], "info", {"reason": reason, "order_id": row["order_id"], "target": ex})

        if done:
            finish()
            self._protect_or_warn(row, cfg, ad, chat, pos=pos)
            return
        if st["status"] == "canceled" and not partly:
            finish()
            note("ордер добора снят на бирже" if add else "ордер снят на бирже")
            self.send(chat, f"🚫 {name}: лимитки добора {row['order_id']} на бирже больше нет, позиция не выросла — добор не состоялся." if add
                      else f"🚫 {name}: лимитки {row['order_id']} на бирже больше нет, позиции нет — вход не состоялся.")
            return
        now = self.clock()
        since = self._gone.setdefault(key, [now, False])
        if now - since[0] < self.GONE_WAIT_SEC:
            return
        seen = "позиция не выросла" if add else "позиции не видно"
        if st["status"] == "filled":
            finish()
            note(f"ордер исполнен, но {seen}")
            self.send(chat, f"🚨 {name}: биржа показывает лимитку {row['order_id']} исполненной, а {seen} (уже закрыта?). Стоп и тейки НЕ поставлены — проверьте счёт!")
        elif now >= row["expires"]:                      # неизвестно, что с ордером: на всякий случай снимаем
            self._gone.pop(key, None)
            self._cancel_pending(row, cfg, ad, "не исполнилась за срок жизни ордера")
            self.send(chat, f"⚠️ {name}: что стало с лимиткой {row['order_id']}, биржа не сообщила, {seen}. Проверьте счёт: если {what} всё же прошёл, стоп и тейки не стоят.")
        elif not since[1]:                               # ещё может исполниться: продолжаем следить до конца срока
            since[1] = True
            self.send(chat, f"⚠️ {name}: лимитки {row['order_id']} не видно среди ордеров биржи, и {seen}. Продолжаю следить: появится позиция — поставлю стоп и тейки. Проверьте счёт.")

    def _tick_pending(self):
        """Раз в цикл: ожидающие входы — лимитка исполнилась / истекла / отменена снаружи; вход по ходу — цена дошла до уровня."""
        for row in self.db.list_pending():
            try:
                self._tick_one(row)
            except Exception:
                log.exception("ожидающий вход конфига %s (%s)", row["config_id"], row.get("exchange"))

    def _tick_one(self, row):
        ex = row.get("exchange", "hyperliquid")
        cfg = self.db.get_config(row["config_id"])
        user = self.db.get_user(row["user_id"])
        if not user:
            self.db.clear_pending(row["config_id"], ex)
            return
        ad = self.adapter_for(row["user_id"], ex)
        chat = user["telegram_id"]
        now = self.clock()
        if not cfg or cfg["paused"] or not cfg["ex"][ex]["open"]:
            self._cancel_pending(row, cfg, ad, "конфиг удалён" if not cfg else "конфиг на паузе" if cfg["paused"] else "автомод «открывать» выключен")
            return
        name = self._name(cfg, ex)
        d = 1 if row["side"] == "long" else -1
        add = bool(row.get("pyramid"))
        cur = None
        if add:                                              # добор: пока он ждёт исполнения, позиция должна оставаться открытой, иначе добор превратился бы в новую позицию без стопа
            coin = row["symbol"].split("/")[0]
            try:
                cur = next((x for x in ad.positions() if (x.get("symbol") or "").split("/")[0] == coin and x["side"] == row["side"]), None)
            except Exception as e:
                log.warning("позиции для ожидающего добора %s: %s", row["config_id"], e)
                return
            if cur is None:
                self._cancel_pending(row, cfg, ad, "позиция закрыта до исполнения добора")
                return
        if row["order_id"]:                                  # лимитка на бирже
            try:
                st = ad.order_state(row["order_id"], row["symbol"])
            except Exception as e:
                log.warning("состояние ордера %s: %s", row["order_id"], e)
                return
            if st["status"] != "open":
                self._limit_gone(row, cfg, ad, chat, st, cur)
            else:
                self._gone.pop((row["config_id"], ex, row["order_id"]), None)
                if now >= row["expires"]:
                    self._cancel_pending(row, cfg, ad, "не исполнилась за срок жизни ордера")
            return
        # вход по ходу: ждём цену
        price = self.engine.price_fn(row["symbol"]) if self.b.live_price else None
        if price and ((price >= row["level"]) if d == 1 else (price <= row["level"])):
            self.db.clear_pending(row["config_id"], ex)
            p = manage.effective_params(cfg["params"], cfg["ex"][ex]["over"])
            plan = self._plan_now(cfg, p, row["side"], price)
            if plan is None:
                self.send(chat, f"⚠️ {name}: цена дошла до {fm.price(row['level'])} ({fm.price(price)}), но стоп и тейки заданы в ATR, а ATR сейчас недоступен — {'добор' if add else 'вход'} по ходу не выполнен.")
                return
            sig = {"ts": row["signal_ts"], "side": row["side"], "pyramid": add, "leg": (row.get("leg") or 2) if add else 1}
            self.send(chat, f"▶️ {name}: цена дошла до {fm.price(row['level'])} ({fm.price(price)}) — {'добираю' if add else 'вхожу'} по рынку.")
            pre = manage.preflight_open(ad, row["symbol"], row["side"], add)
            if pre.get("skip"):
                self._skip_open(cfg, p, sig, add, ad, pre["skip"], retry=pre.get("retry", False), ex=ex)
                return
            held = bool(p.get("sl_hold_strong") or p.get("sl_market")) and self._hold_stop(cfg, ex, self._eval_quiet(cfg), row["side"])
            own, by_leg = legs.enabled(p, ad), self._by_leg(cfg, ex, ad, p, row["side"], add)
            if by_leg and not add:
                self._forget_legs(cfg, ex, ad, row["symbol"], row["side"])
            st, r = self._do(cfg, "add" if add else "open", row["symbol"], row["side"],
                             lambda: (ad.open_own if own else ad.open_market)(row["symbol"], row["side"], row["notional"], row["leverage"], None if held else plan["sl"], [(l["price"], l["share"]) for l in plan["levels"]]),
                             {"signal_ts": row["signal_ts"], "notional": row["notional"], "margin": row["margin"], "level": row["level"], "mode": "breakout", "stop": "не ставится: метрики сильны" if held else "поставлен",
                              **({"leg": sig["leg"]} if add else {})}, ad=ad, ex=ex)
            if st == "error":
                self._open_failed(cfg, sig, add, r.get("error"), ex)
            elif by_leg and st != "dry_run":
                self._record_leg(cfg, ex, ad, row["symbol"], row["side"], sig["leg"], r.get("amount"), r.get("orders"), r.get("entry_order"), sig["ts"])
            return
        if now >= row["expires"]:
            self._cancel_pending(row, cfg, ad, "цена не дошла до уровня за срок ожидания")

    def _open_failed(self, cfg, sig, add, reason, ex="hyperliquid"):
        """Вход не удался: запоминаем сигнал, чтобы повторить при перезапуске бота (пока он свеж), и сообщаем владельцу."""
        self.db.set_retry(cfg["id"], sig["ts"], sig["side"], add, sig.get("leg"), str(reason), exchange=ex)
        tg = self.db.get_user(cfg["user_id"])["telegram_id"]
        self.send(tg, f"⚠️ {self._name(cfg, ex)}: {'добор' if add else 'вход'} {'в лонг' if sig['side'] == 'long' else 'в шорт'} не выполнен: {esc(str(reason)[:300])}\n"
                      f"Сигнал запомнен: после перезапуска бота вход будет повторён, если сигнал ещё свеж (не старше {self.b.max_age_min:g} мин) и позиция по нему не отработала.")

    def _retry_open(self, cfg, res, chat):
        """При запуске бота: повтор входа, который не удался (ошибка биржи, лимит, нехватка маржи) — отдельно на каждой бирже. Только если сигнал свеж, автомод включён
        и по расчёту позиция по сигналу ещё открыта."""
        p = res["params"]
        for r in [x for x in self.db.list_retries() if x["config_id"] == cfg["id"]]:
            ex = r["exchange"]
            self.db.clear_retry(cfg["id"], ex)                  # новая неудача запишется заново
            name = self._name(cfg, ex)
            age = (self.clock() * 1000 - r["signal_ts"]) / 60000
            if not cfg["ex"][ex]["open"]:
                continue
            if age > self.b.max_age_min:
                self.send(chat, f"⏱ {name}: повтор входа отменён — сигнал устарел ({age:.0f} мин, предел {self.b.max_age_min:g}).")
                continue
            trade = next((t for t in res["trades"] if t["signal_ts"] == r["signal_ts"] or r["signal_ts"] in (t.get("add_signals") or [])), None)
            if trade is not None and trade["reason"] != "OPEN":
                self.send(chat, f"⏱ {name}: повтор входа отменён — по расчёту стратегии позиция по этому сигналу уже закрыта ({trade['reason']}).")
                continue
            sig = {"ts": r["signal_ts"], "side": r["side"], "pyramid": r["pyramid"], "leg": r["leg"] or 1}
            entry = self.engine.price_fn(p["symbol"]) if self.b.live_price else None
            plan = self._plan_now(cfg, p, sig["side"], entry, res)
            trade_log("auto_retry", "warn", user=cfg["user_id"], config=cfg["id"], name=cfg["name"], signal_ts=r["signal_ts"], side=r["side"], age_min=round(age, 1), previous_error=r["reason"], target=ex)
            self.send(chat, f"🔁 {name}: повторяю {'добор' if r['pyramid'] else 'вход'} {'в лонг' if r['side'] == 'long' else 'в шорт'} по сигналу {fm.ts_str(r['signal_ts'])} (прошлая попытка не удалась: {esc(str(r['reason'])[:120])}).")
            self._auto_open(cfg, res, sig, plan, only={ex})

    def _skip_open(self, cfg, p, sig, add, ad, reason, retry=False, ex="hyperliquid"):
        """Вход / добор не выполнен по понятной причине: журнал, лог и сообщение владельцу. retry — причина временная (биржа не ответила, не хватило маржи): сигнал запоминается для повтора при перезапуске."""
        self.db.add_auto_log(cfg["user_id"], cfg["id"], "add" if add else "open", p["symbol"], sig["side"], "skipped", {"signal_ts": sig["ts"], "note": reason, "exchange": ad.name, "target": ex})
        trade_log("auto_skipped", "warn", user=cfg["user_id"], config=cfg["id"], name=cfg["name"], symbol=p["symbol"], side=sig["side"], reason=reason, retry=retry, target=ex)
        if retry:
            self.db.set_retry(cfg["id"], sig["ts"], sig["side"], add, sig.get("leg"), reason, exchange=ex)
        else:
            self.db.clear_retry(cfg["id"], ex)
        self.send(self.db.get_user(cfg["user_id"])["telegram_id"], f"⏭ {self._name(cfg, ex)}: {esc(reason)}" + ("\nСигнал запомнен: повторю вход после перезапуска бота, если он ещё свеж." if retry else ""))

    def _auto_fill(self, cfg, res, ev):
        """Автомод «управлять позицией»: после TP1 стоп в безубыток, закрытие к концу недели / по развороту (TP и SL исполняет сама биржа через стоп и лимитки).
        Выполняется на каждой бирже, где включено «управлять»."""
        for ex in EXCHANGES:
            if not cfg["ex"][ex]["manage"]:
                continue
            sym, side = res["params"]["symbol"], ev["side"]
            ad = self.adapter_for(cfg["user_id"], ex)
            if self._leg_fill(cfg, res, ev, ex, ad):
                continue
            if ev.get("tp1_be"):
                self._do(cfg, "move_stop", sym, side, lambda: ad.set_stop(sym, side, ev["entry"]), {"to": "безубыток", "price": ev["entry"], "ts": ev["ts"]}, ad=ad, ex=ex)
            if ev["label"] in ("WKND", "REV", "DS"):
                share = self._close_share(res, ev)
                self._do(cfg, {"WKND": "close_weekend", "REV": "close_reverse", "DS": "close_ds"}[ev["label"]], sym, side,
                         lambda: ad.close_market(sym, side, share), {"ts": ev["ts"], "share": share}, ad=ad, ex=ex)
            elif ev["label"] == "SL" and (res["params"].get("sl_hold_strong") or res["params"].get("sl_market")):
                # стоп этого конфига может быть «не на бирже»: при «не ставить SL, пока метрики сильны» и «стоп-лосс по маркету» ордера нет (или встанет только когда метрики остынут), поэтому
                # выход по стопу из расчёта сама биржа не исполнит — позицию закрывает бот; если стоп-ордер на бирже всё же стоял и сработал, позиции уже нет и закрывать нечего
                self._close_stopped(cfg, ex, ad, sym, side, self._close_share(res, ev), ev["ts"], self.db.get_user(cfg["user_id"])["telegram_id"])

    @staticmethod
    def _other_legs(res, ev):
        """Ноги той же стороны, которые по расчёту остаются открытыми после этого исполнения."""
        return [t for t in res.get("trades", []) if t["side"] == ev["side"] and t["entry_ts"] <= ev["ts"] and not (t["entry_ts"] == ev["entry_ts"] and t.get("leg", 1) == ev.get("leg", 1))
                and (t["reason"] == "OPEN" or t.get("exit_ts", 0) > ev["ts"])]

    @staticmethod
    def _close_share(res, ev):
        """Доля ТЕКУЩЕЙ позиции на бирже, которую закрывает исполнение из расчёта (для позиций без учёта по ногам). Последнее исполнение ноги забирает всё, что от неё осталось: если других
        открытых ног нет — это вся позиция (а не доля от первоначального размера: часть уже могла уйти тейками). Есть другие ноги (пирамидинг) — только часть этой ноги среди открытых,
        по соотношению объёмов первого входа и добора; исполнение не последнее — доля, как в расчёте."""
        if not ev.get("closed") or "entry_ts" not in ev:
            return ev["share"]
        others = SignalService._other_legs(res, ev)
        if not others:
            return 1.0
        p = res.get("params") or {}
        first = (p.get("trade_pct") or 1) * (p.get("leverage") or 1)
        add = (p.get("pyramid_pct") or p.get("trade_pct") or 1) * (p.get("pyramid_leverage") or p.get("leverage") or 1) / first
        weight = lambda leg: 1.0 if leg == 1 else add                # noqa: E731
        mine = weight(ev.get("leg", 1)) * ev["share"]
        return mine / (mine + sum(weight(t.get("leg", 1)) for t in others))

    def _close_stopped(self, cfg, ex, ad, sym, side, share, ts, chat):
        """Расчёт закрыл позицию по стопу, которого на бирже не было, — закрываем остаток по рынку. Не получилось — запоминаем и повторяем при каждой проверке, пока позиция не закроется
        (оставить убыточную позицию без стопа нельзя)."""
        key = f"slc:{cfg['id']}:{ex}"
        base, name = sym.split("/")[0], self._name(cfg, ex)
        if ad.real:
            try:
                present = any((x.get("symbol") or "").split("/")[0] == base and x["side"] == side for x in ad.positions())
            except Exception as e:
                present = True                                                              # не удалось проверить — пробуем закрыть (лишний вызов безвреден: позиции нет — биржа скажет)
                log.warning("позиции перед закрытием по стопу %s (%s): %s", cfg["name"], ex, e)
            if not present:
                self.db.set_meta(key, "")
                return
        st, r = self._do(cfg, "close_sl", sym, side, lambda: ad.close_market(sym, side, share),
                         {"ts": ts, "share": share, "reason": "расчёт закрыл позицию по стопу, стоп-ордера на бирже не было"}, ad=ad, ex=ex)
        if st == "error":
            self.db.set_meta(key, json.dumps({"side": side, "share": share, "ts": ts}))
            msg, prev = str(r.get("error") or ""), self._sl_err.get((cfg["id"], ex, "slc"))
            if not prev or prev[0] != msg or self.clock() - prev[1] > self.SL_SYNC_MSG_SEC:
                self._sl_err[(cfg["id"], ex, "slc")] = (msg, self.clock())
                self.send(chat, f"🚨 {name}: расчёт закрыл позицию по стопу, а закрыть её на бирже НЕ удалось: {esc(msg[:250])}. Повторю при следующей проверке — проверьте позицию на бирже вручную!")
            return
        self.db.set_meta(key, "")
        self._sl_err.pop((cfg["id"], ex, "slc"), None)
        if st == "sent":
            self.send(chat, f"🛑 {name}: по расчёту сработал стоп, а стоп-ордера на бирже не было (стоп не ставится, пока метрики сильны) — позицию закрыл по рынку.")

    def _retry_stopped(self, cfg, chat):
        """Незавершённое закрытие по стопу из расчёта (биржа не ответила): повторяем при каждой проверке конфига."""
        sym = cfg["params"]["symbol"]
        for ex in EXCHANGES:
            key = f"slc:{cfg['id']}:{ex}"
            raw = self.db.get_meta(key, "")
            if not raw or not cfg["ex"][ex]["manage"]:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                self.db.set_meta(key, "")
                continue
            self._close_stopped(cfg, ex, self.adapter_for(cfg["user_id"], ex), sym, d["side"], d["share"], d["ts"], chat)

    def _send_fills(self, cfg, res, chat, label, upd):
        """Уведомления об исполнениях (TP / SL / БУ / разворот) после отметки fill_ts. У конфига без отметки (создан до этой функции) прошлое не присылаем:
        фиксируем текущее состояние. Слишком старые (дольше SIGNALBOT_MAX_AGE_MIN) пропускаются, как и сигналы."""
        events = self.engine.fill_events(res)
        newest = max([e["ts"] for e in events], default=0)
        mark = cfg.get("fill_ts")
        if mark is None:
            upd["fill_ts"] = newest
            return 0
        sent = 0
        for ev in (e for e in events if e["ts"] > mark):
            if (self.clock() * 1000 - ev["ts"]) / 60000 > self.b.max_age_min:
                log.info("исполнение %s %s по %s устарело — пропущено", ev["label"], ev["ts"], cfg["name"])
                continue
            self.send(chat, fm.fill_message(cfg, res, ev, label))
            self._auto_fill(cfg, res, ev)
            sent += 1
        upd["fill_ts"] = max(mark, newest)
        return sent

    def _download_top(self, memo, users):
        """Докачивает окна по одному, пока не вышел бюджет времени цикла (SIGNALBOT_TOP_BUDGET_SEC) или не нажата /cancel."""
        t0 = time.monotonic()
        done = set()
        for w, cfg_ids in list(memo["top"].items()):
            if time.monotonic() - t0 > self.b.top_budget_sec and done:
                break
            owners = {c["user_id"] for c in (self.db.get_config(i) for i in cfg_ids) if c}
            if owners and owners <= self._cancel:
                continue
            err = self.engine.download_windows([w])
            if err:
                log.warning(err)
                break
            done |= cfg_ids
        for i in done:
            self._fp.pop(i, None)                            # статистика топ-коинов пересчитается в следующем цикле

    def wake(self):
        """Разбудить цикл проверки сигналов (например, после подгрузки новых сообщений): следующий цикл начнётся сразу."""
        self._wake.set()

    def wait(self, timeout):
        self._wake.wait(timeout)
        self._wake.clear()

    def stop(self):
        self._stop.set()
        self._wake.set()

    @property
    def stopped(self):
        return self._stop.is_set()
