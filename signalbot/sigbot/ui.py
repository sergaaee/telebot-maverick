"""Интерфейс бота в Telegram: повторяет страницу мониторинга сайта — список всех стратегий, карточка стратегии с позицией и уровнями, автомод, пауза, статистика / история / параметры / журнал,
биржа, тестовая позиция. Экраны — одно сообщение с инлайн-кнопками, которое правится на месте; «live» перерисовывает экран каждые ~20 с, пока он подписан.

Экран описывается строкой (она же callback_data кнопки): «m» список, «c:ID» карточка, «v:ID:stats|hist|params|log» вкладки, «x[:N]» биржа Hyperliquid (N — номер аккаунта, если их несколько), «xb» биржа Bybit,
«xu» Upscale, «t» тестовая позиция, «cx:ID» настройки конфига по биржам, «sz:ID[:h|h2|b|u]» размер входа (конфига или своя для биржи); подтверждения: «ca:ID:o|m[:код]» (включить автомод), «cd:ID» (удалить),
«cty:long|short[:код]», «ctc[:код]», «coff». Действия: «a:ID:o|m[:код]», «ay:…», «p:ID», «dy:ID», «e:ID», «tgo:…», «tcgo[:код]», «offy», «lv:ЭКРАН».
Необязательный последний элемент — код биржи: «h» (Hyperliquid, по умолчанию), «h2», «h3» … (другие аккаунты Hyperliquid), «b» (Bybit), «u» (Upscale)."""
import hashlib
import logging
import time
from html import escape as esc

from app import manage
from app.core import tradingweek
from app.db import EXCHANGES, HL_SLOTS, hl_name, hl_slot, is_hl
from app.monitor import evaluate_entry
from app.tradelog import trade_log
from app.trading import EXCHANGE_LABELS

from . import formatting as fm
from .transport import TelegramError

log = logging.getLogger("signalbot")
LIVE_TTL = 30 * 60
HIST_N = 10
LIVE_SCREENS = ("m", "c", "v", "x", "xb", "xu", "cx")                      # подтверждения и тестовая позиция не перерисовываются сами
MAX_BUTTONS = 24


def _hours(h):
    return f"{round(h * 60)} мин" if h < 1 else f"{h:.1f} ч" if h < 48 else f"{h / 24:.1f} сут"


def _icon(e):
    if e.get("error"):
        return "❌"
    if e.get("paused"):
        return "🟠"
    pos = e.get("position")
    if pos:
        return "🟢" if pos["side"] == "long" else "🔴"
    return "🟣" if e.get("ready_now") else "⚪"


def _state(e):
    if e.get("error"):
        return "ошибка расчёта"
    if e.get("paused"):
        return "на паузе"
    pos = e.get("position")
    if pos:
        return "в лонге" if pos["side"] == "long" else "в шорте"
    if e.get("ready_now"):
        w = {"cool": "откат", "liq": "ликвидации", "trend": "тренд"}
        return "ждёт: " + " + ".join(w.get(x, x) for x in e["ready_now"][0]["waiting"])
    return "позиции нет"


# Аккаунтов Hyperliquid может быть несколько (hyperliquid, hyperliquid2 …): у каждого свой код в кнопках (h, h2 …) и свой экран (x, x:2 …)
EXC = {("h" if n == "hyperliquid" else f"h{hl_slot(n)}"): n for n in HL_SLOTS} | {"b": "bybit", "u": "upscale", "f": "blofin"}
EXC_CODE = {v: k for k, v in EXC.items()}
EXC_LABEL = dict(EXCHANGE_LABELS)
EXC_SHORT = {n: ("HL" if n == "hyperliquid" else f"HL{hl_slot(n)}") for n in HL_SLOTS} | {"bybit": "Bybit", "upscale": "Upscale", "blofin": "BloFin"}          # короткая подпись на кнопках
EX_ALIAS = {n: ("hl" if n == "hyperliquid" else f"hl{hl_slot(n)}") for n in HL_SLOTS} | {"bybit": "bybit", "upscale": "upscale", "blofin": "blofin"}           # как биржа называется в команде /ex
UP_TYPES = {"demo": "демо-счёт", "real": "платный счёт (челлендж / фондированный)", "tournament": "турнирный счёт"}
EX_ORDER = tuple(EXCHANGES)
EX_SCREEN = {n: ("x" if n == "hyperliquid" else f"x:{hl_slot(n)}") for n in HL_SLOTS} | {"bybit": "xb", "upscale": "xu", "blofin": "xf"}                   # экран биржи
EX_DISCONNECT = {n: ("cdx" if n == "hyperliquid" else f"cdx:{hl_slot(n)}") for n in HL_SLOTS} | {"bybit": "cdb", "upscale": "cdu", "blofin": "cdf"}        # подтверждение отключения счёта


def _exn(code):
    return EXC.get(code or "h", "hyperliquid")


def _hl_n(n):
    """Номер аккаунта Hyperliquid из кнопки («2») -> имя слота; непонятное — первый аккаунт."""
    try:
        i = int(n)
    except (TypeError, ValueError):
        return "hyperliquid"
    return hl_name(i) if 1 <= i <= len(HL_SLOTS) else "hyperliquid"


def _slot_sfx(slot):
    """Хвост callback-данных для слота Hyperliquid: у первого аккаунта пусто (как раньше), у остальных «:N»."""
    return "" if slot == "hyperliquid" else f":{hl_slot(slot)}"


def _onoff(a):
    return f"открывать {'✅' if a.get('open') else '⬜'} · управлять {'✅' if a.get('manage') else '⬜'}"


def _auto(e):
    ex = e.get("ex")
    if not ex:
        return _onoff(e.get("auto") or {})
    if not any(ex[n]["open"] or ex[n]["manage"] for n in EX_ORDER if n != "hyperliquid"):
        return _onoff(ex["hyperliquid"])                    # автомод только на Hyperliquid — как раньше
    return " │ ".join(f"{EXC_LABEL[n]}: {_onoff(ex[n])}" for n in EX_ORDER if ex[n]["open"] or ex[n]["manage"] or n == "hyperliquid")


def _any_auto(e):
    ex = e.get("ex")
    if ex:
        return any(a["open"] or a["manage"] for a in ex.values())
    a = e.get("auto") or {}
    return bool(a.get("open") or a.get("manage"))


def _net_text(d):
    if d.get("net") == "demo":
        return "демо-торговля"
    return "тестовая сеть" if d["testnet"] else "<b>БОЕВАЯ сеть</b>"


class MonitorUI:
    def __init__(self, svc):
        self.svc = svc
        self.live = {}                                    # (chat, message_id) -> {screen, uid, until, sig}

    # ------------------------------------------------------------------ данные
    @property
    def db(self):
        return self.svc.db

    def _entry(self, cfg, detail=False):
        e = evaluate_entry(self.svc.engine.store, self.svc.s.defaults, f"#{cfg['id']} {cfg['name']}", cfg["id"], cfg["params"], cfg["auto"], cfg["paused"],
                           self.svc.engine.available, detail=detail)
        return {**e, "title": cfg["name"], "baseline": cfg["baseline"], "tf": cfg["tf"], "alerts": cfg["alerts"], "created": cfg["created"], "ex": cfg["ex"]}

    def _cfg(self, user, cid):
        c = self.db.find_config(user["id"], str(cid))
        if not c:
            raise manage.ManageError("Конфиг не найден (удалён?)", 404)
        return c

    def _ad(self, user, ex="hyperliquid"):
        return self.svc.adapter_for(user["id"], ex)

    def _ads(self, user):
        return self.svc.adapters_for(user["id"])

    def _exchange_line(self, user):
        real = [a.describe() for a in self._ads(user).values() if a.real]
        if not real:
            return "Биржа: не подключена — автомод в <b>симуляции</b> (ордера не отправляются)"
        return "Биржи: " + " · ".join(f"<b>{esc(EXC_LABEL.get(d['name'], d['name']))}</b> ({_net_text(d)})" for d in real)

    @staticmethod
    def _shown(c, name, real):
        """Показывать ли биржу в карточке конфига: Hyperliquid всегда, остальные — если счёт подключён или у конфига для неё что-то включено / настроено."""
        a = c["ex"][name]
        return name == "hyperliquid" or real or a["open"] or a["manage"] or bool(a["over"])

    # ------------------------------------------------------------------ экраны
    def render(self, user, screen, live=False):
        """-> (тело, клавиатура). Тело без строки времени: по нему решаем, менять ли сообщение."""
        kind, *a = screen.split(":")
        fn = {"m": self._s_list, "c": self._s_card, "v": self._s_tab, "x": self._s_exchange_hl, "xb": self._s_exchange_bybit, "xu": self._s_exchange_upscale, "xf": self._s_exchange_blofin, "t": self._s_test, "ca": self._s_confirm_auto, "cd": self._s_confirm_del,
              "cty": self._s_confirm_test, "ctc": self._s_confirm_close, "coff": self._s_confirm_off, "cpn": self._s_confirm_panic, "sz": self._s_sizing, "chl": self._s_confirm_hl, "cdx": self._s_confirm_disconnect,
              "cx": self._s_exsettings, "cl": self._s_close_list, "clc": self._s_close_confirm, "cby": self._s_confirm_bybit_live, "cdb": self._s_confirm_disconnect_bybit, "cdu": self._s_confirm_disconnect_upscale, "cbf": self._s_confirm_blofin_live, "cbc": self._s_confirm_blofin_copy, "cdf": self._s_confirm_disconnect_blofin, "cup": self._s_confirm_upscale_account,
              "rp": self._s_report, "xr": self._s_exchange_risex, "crm": self._s_confirm_risex_live, "cdr": self._s_confirm_disconnect_risex, "crc": self._s_confirm_close_risex}.get(kind)
        if fn is None:
            return self._s_list(user, live)
        return fn(user, *a, live=live)

    def _s_report(self, user, days="1", live=False):
        """Отчёт за период (команда /report): кнопки переключают 1 / 7 / 30 дней."""
        d = int(days) if days in ("1", "7", "30") else 1
        return self.svc.report_text(user, d), [[(("• " if x == d else "") + f"{x}d", f"rp:{x}") for x in (1, 7, 30)]]

    def _live_btn(self, screen, live):
        return ("⏹ Остановить live" if live else "🔴 Live", f"lv:{screen}")

    def _s_list(self, user, live=False):
        cfgs = self.db.list_configs(user["id"])
        rows, kb = [], []
        if not cfgs and not self.db.tradfi_subs(user["id"]):
            return ("📡 <b>Мониторинг</b>\nУ вас пока нет конфигов. Пришлите конфиг сообщением или файлом (кнопка «Скачать конфиг» на сайте) — он появится здесь.", [[("🔄 Обновить", "m"), ("❌ Закрыть позицию", "cl")]])
        total, opened = 0.0, 0
        for c in cfgs[:MAX_BUTTONS]:
            e = self._entry(c)
            pos = e.get("position")
            line = f"{_icon(e)} <b>#{c['id']} {esc(c['name'][:28])}</b> · {esc((e.get('symbol') or '–').split('/')[0])} — {_state(e)}"
            if pos:
                line += f" · <b>{fm.usd(pos['pnl_usd'])}</b> ({fm.pct(pos['pnl_pct_deposit'], 2) if pos.get('pnl_pct_deposit') is not None else '–'}) · {_hours(pos['hold_h'])}"
                if pos.get("legs_n", 1) > 1:
                    line += f" · ног {pos['legs_n']}"
                if pos.get("danger"):
                    line += " ⚠️"
                if not e.get("paused"):
                    total += pos["pnl_usd"]
                    opened += 1
            if _any_auto(e):
                line += f"\n    🤖 {_auto(e)}"
            if e.get("error"):
                line += f"\n    ⚠️ {esc(str(e['error'])[:120])}"
            rows.append(line)
        head = [f"📡 <b>Мониторинг</b> · стратегий: {len(cfgs)} · с позицией: {opened}" + (f" · открытый результат <b>{fm.usd(total)}</b>" if opened else ""), self._exchange_line(user), ""]
        body = "\n".join(head + rows)
        subs = self.db.tradfi_subs(user["id"])
        if subs:                                                                      # конфиги TradFi: настройки на сайте, здесь — состояние по подписке
            body += "\n\n" + fm.tradfi_list(subs)
        body += "\n\n<i>Позиции — расчёт по свечам Binance (TradFi — по базе TradFi), не данные биржи.</i>"
        pair = []
        for c in cfgs[:MAX_BUTTONS]:
            e = self._entry(c)
            pair.append((f"{_icon(e)} #{c['id']} {c['name'][:14]}", f"c:{c['id']}"))
            if len(pair) == 2:
                kb.append(pair)
                pair = []
        if pair:
            kb.append(pair)
        kb.append([("🔄 Обновить", "m"), self._live_btn("m", live)])
        ads = self._ads(user)
        exb = [(f"🏦 {EXC_LABEL[n]}", EX_SCREEN[n]) for n in EX_ORDER if not is_hl(n) or n == "hyperliquid" or ads[n].real]          # дополнительные аккаунты Hyperliquid — только подключённые
        kb += [exb[i:i + 3] for i in range(0, len(exb), 3)]
        kb.append([("🧪 Тест $1", "t"), ("❌ Закрыть позицию", "cl")])
        kb.append([("⛔ Автомод выкл. везде", "coff"), ("🚨 СТОП ВСЁ", "cpn")])
        return body, kb

    def _positions_block(self, e):
        pos = e["position"]
        d = 1 if pos["side"] == "long" else -1
        price = e.get("price")
        out = [f"{fm.side_line(pos['side'])} · открыта {fm.ts_str(pos['opened_ts'])} · держится {_hours(pos['hold_h'])}",
               f"Цена <code>{fm.price(price)}</code> · средний вход <code>{fm.price(pos['avg_entry'])}</code>"
               + (f" ({fm.pct(d * (price / pos['avg_entry'] - 1) * 100, 2)})" if price else ""),
               f"Объём {fm.usd(pos['notional']).lstrip('+')} · маржа {fm.usd(pos['margin']).lstrip('+')} · результат <b>{fm.usd(pos['pnl_usd'])}</b>"
               + (f" ({fm.pct(pos['pnl_pct_deposit'], 2)} депозита)" if pos.get("pnl_pct_deposit") is not None else "")
               + (f" · фандинг {fm.usd(-pos['funding_usd'], 2)}" if pos.get("funding_usd") else "")]
        if pos.get("deadline_ts"):
            out.append(f"📅 Закрытие к концу недели: {fm.ts_str(pos['deadline_ts'])}")
        if pos.get("danger"):
            out.append("⚠️ Цена за оценочной ценой ликвидации (в расчёте стратегии ликвидация учитывается, только если включена).")
        for l in pos.get("legs") or []:
            tps = " ".join(f"{'✅' if t['hit'] else ''}TP{t['n']} <code>{fm.price(t['price'])}</code>" for t in l["tps"])
            stop = (f"{l['stop_kind']} <s>{fm.price(l['stop'])}</s> <i>(пока не действует: метрики сильны)</i>" if l.get("stop_held") else
                    f"{l['stop_kind']} <code>{fm.price(l['stop'])}</code> <i>(по маркету: закрою на отчёте ниже порогов, если цена за стопом)</i>" + (f" (запас {l['to_stop_pct']:.2f}%)" if l.get("to_stop_pct") is not None else "") if l.get("stop_market") else f"{l['stop_kind']} <code>{fm.price(l['stop'])}</code>" + (f" (запас {l['to_stop_pct']:.2f}%)" if l.get("to_stop_pct") is not None else ""))
            out.append(f"• {l['kind']}{f' ×{l[chr(97) + chr(100) + chr(100) + chr(115) + chr(95) + chr(110)] + 1}' if l.get('adds_n') else ''}: вход <code>{fm.price(l['entry'])}</code> · {stop}\n"
                       f"  {tps} · ликвид. ≈ <code>{fm.price(l['liq_price'])}</code> · {fm.usd(l['pnl_usd'])}")
        return out

    def _s_card(self, user, cid, live=False):
        c = self._cfg(user, cid)
        e = self._entry(c, detail=True)
        icon = _icon(e)
        head = [f"{icon} <b>#{c['id']} {esc(c['name'])}</b> · {esc(str(e.get('symbol') or '–'))} · {esc(str(e.get('source') or ''))}", f"Статус: <b>{_state(e)}</b>"]
        if e.get("error"):
            head.append(f"⚠️ {esc(str(e['error']))}")
        lines = list(head)
        if e.get("position"):
            lines += self._positions_block(e)
        else:
            lines.append("Позиции сейчас нет.")
            for r in e.get("ready_now") or []:
                lines.append(f"⏳ Готов к {'ЛОНГУ' if r['side'] == 'long' else 'ШОРТУ'}, ждёт:\n" + "\n".join(f"  • {esc(x)}" for x in r["lines"]))
        rep = e.get("report")
        if rep:
            lines.append(f"📊 Метрики сейчас: DG {'–' if rep.get('dg') is None else f'{rep['dg']:.2f}'} · DL {rep['dl']:.2f} · DS {rep['ds']:.2f}")
        st = e.get("settings")
        if st:
            lines.append(f"План: SL {st['sl_pct']:g}{fm.dist_unit(st.get('sl_unit'))} · TP " + " / ".join(f"{t['pct']:g}{fm.dist_unit(st.get('tp_unit'))}×{t['share']:g}" for t in st["tps"])
                         + (f" · ATR {st.get('atr_tf')}×{st.get('atr_period')}" if "atr" in (st.get("sl_unit"), st.get("tp_unit")) else "") + (" · БУ после TP1" if st["be_after_tp1"] else "")
                         + f" · плечо {st['leverage']:g}× · {st['trade_pct']:g}% депозита")
        ads = self._ads(user)
        shown = [n for n in EX_ORDER if self._shown(c, n, ads[n].real)]
        multi = len(shown) > 1
        for n in shown:
            a, ad = c["ex"][n], ads[n]
            lines.append(f"🤖 Автомод{f' · {EXC_LABEL[n]}' if multi else ''}: {_onoff(a)}" + ("" if ad.real else " (симуляция)"))
            if a["over"]:
                lines.append(f"⚙️ Свои настройки{f' ({EXC_LABEL[n]})' if multi else ''}: {fm.over_line(a['over'])}")
        for pe in self.db.pending_of(c["id"]):
            lines.append(f"⏳ Ждёт {'добор' if pe.get('pyramid') else 'вход'}{f' ({EXC_LABEL[pe["exchange"]]})' if multi else ''}: {'лонг' if pe['side'] == 'long' else 'шорт'} по <b>{fm.price(pe['level'])}</b> "
                         f"({'лимитка на бирже' if pe['order_id'] else 'вход по рынку при касании цены'}), до {fm.ts_str(int(pe['expires'] * 1000))[5:]}")
        cu = c["catchup"]
        lines.append(f"⏩ Догнать свежий сигнал при включении: <b>{'вкл' if cu['on'] else 'выкл'}</b>" + (f" (не старше {cu['age_min']:g} мин, цена не дальше {cu['move_pct']:g}% в прибыль)" if cu["on"] else ""))
        for n in shown:
            a, ad = c["ex"][n], ads[n]
            if ad.real:
                acc = manage.account_quick(ad, user["id"])
                lines.append(f"💰 База размера входа{f' ({EXC_LABEL[n]})' if multi else ''}: <b>{'баланс счёта' if a.get('base') == 'account' else 'депозит конфига'}</b>"
                             + (f" (капитал на бирже {acc['equity']:,.2f} $)".replace(",", " ") if acc and acc.get("equity") is not None else ""))
                warn = manage.sizing_warning(a, (e.get("settings") or {}).get("deposit"), acc)
                if warn:
                    lines.append(f"⚠️ {esc(warn)}")
        if e.get("paused"):
            lines.append("⏸ Конфиг на паузе: бот его не считает, автомод выключен.")
        kb = []
        for n in shown:
            a, k = c["ex"][n], EXC_CODE[n]
            sfx = "" if k == "h" else f":{k}"
            tag = f" {EXC_SHORT[n]}" if multi else ""
            kb.append([(f"{'✅' if a['open'] else '⬜'} Открывать{tag}", f"a:{c['id']}:o{sfx}"), (f"{'✅' if a['manage'] else '⬜'} Управлять{tag}", f"a:{c['id']}:m{sfx}")])
            kb.append([(f"💰 База{tag}: {'баланс счёта' if a.get('base') == 'account' else 'депозит конфига'}", f"ab:{c['id']}{sfx or ''}"),
                       (f"📐 Размер{tag}" if n != "hyperliquid" or multi else (f"📐 {st['trade_pct']:g}% × {st['leverage']:g}×" if st else "📐 Размер"), f"sz:{c['id']}{':h' if n == 'hyperliquid' and multi else sfx}")])
        kb += [[(f"{'✅' if c['catchup']['on'] else '⬜'} ⏩ Догнать сигнал", f"cu:{c['id']}"), ("▶ Возобновить" if c["paused"] else "⏸ Пауза", f"p:{c['id']}")],
               [("🏦 Настройки по биржам", f"cx:{c['id']}"), (f"📐 Конфиг {st['trade_pct']:g}%×{st['leverage']:g}×" if st else "📐 Конфиг", f"sz:{c['id']}")],
               [("📊 Статистика", f"v:{c['id']}:stats"), ("📜 История", f"v:{c['id']}:hist")],
               [("⚙️ Параметры", f"v:{c['id']}:params"), ("📋 Журнал", f"v:{c['id']}:log")],
               [("🔄", f"c:{c['id']}"), self._live_btn(f"c:{c['id']}", live), ("⬇ Конфиг", f"e:{c['id']}"), ("🗑", f"cd:{c['id']}")],
               [("← К списку", "m")]]
        return "\n".join(lines), kb

    def _s_tab(self, user, cid, tab, live=False):
        c = self._cfg(user, cid)
        e = self._entry(c, detail=True)
        title = f"<b>#{c['id']} {esc(c['name'])}</b>"
        if tab == "stats":
            t = e.get("stats") or {}
            if not t.get("trades"):
                body = f"📊 {title}\nСделок в истории пока нет."
            else:
                pf = "∞" if t.get("profit_factor") is None else f"{t['profit_factor']:.2f}"
                body = (f"📊 {title}\nСделок <b>{t['trades']}</b> · Winrate <b>{t['winrate']:.1f}%</b> · PF <b>{pf}</b>\n"
                        f"Итог <b>{fm.usd(t['total_usd'])}</b>" + (f" ({fm.pct(t['return_pct'], 1)} от депозита)" if t.get("return_pct") is not None else "") + "\n"
                        f"Шарп <b>{'–' if t.get('sharpe') is None else f'{t['sharpe']:.2f}'}</b> · просадка {fm.pct(t['max_dd_pct'], 1, sign=False) if t.get('max_dd_pct') is not None else '–'}"
                        + (f" (с открытыми позициями {fm.pct(t['max_dd_real_pct'], 1, sign=False)})" if t.get("max_dd_real_pct") is not None else "") + "\n"
                        f"TP {t['tp']} · БУ {t['be']} · SL {t['sl']} · разворот {t['rev']}" + (f" · ликвид. {t['liq']}" if t.get("liq") else "") + (f" · пятница {t['wknd']}" if t.get("wknd") else "")
                        + f"\nСерия убытков до {t['max_loss_streak']} · в позиции {t['exposure_pct']:.0f}% времени"
                        + (f"\nФандинг: {'уплачено' if t['funding_usd'] >= 0 else 'получено'} <b>{fm.usd(abs(t['funding_usd']))}</b> (учтён в итоге)" if t.get("funding_usd") else ""))
        elif tab == "hist":
            h = (e.get("history") or [])[:HIST_N]
            if not h:
                body = f"📜 {title}\nЗакрытых сделок пока нет."
            else:
                rows = [f"{'🟢' if x['side'] == 'long' else '🔴'} {fm.ts_str(x['entry_ts'])[:16]} → {fm.ts_str(x['exit_ts'])[5:16]} · {x['reason']} · {_hours(x['hold_h'])} · <b>{fm.usd(x['pnl_usd'])}</b> ({fm.pct(x['pnl_pct'], 2)})" for x in h]
                body = f"📜 {title} · последние {len(h)} закрытых\n" + "\n".join(rows)
        elif tab == "params":
            p = e.get("params") or {}
            tps = " / ".join(f"{t['pct']:g}{fm.dist_unit(p.get('tp_unit'))}×{t['share']:g}" for t in p.get("tps", []))
            body = (f"⚙️ {title}\n{esc(str(p.get('source')))} · {esc(str(p.get('symbol')))} · сторона {p.get('side')} · метрика {p.get('only') or 'Local+Scalp'}\n"
                    f"Лонг: DL ≥ {p.get('local_min')} · DS ≥ {p.get('scalp_min')}" + (f" и ≤ {p['long_scalp_max']:g}" if p.get("long_scalp_max") is not None else "") + (f" · DG ≥ {p['global_min']}" if p.get("global_min") is not None else "") + "\n"
                    f"Шорт: DL ≤ {p.get('short_local_max')} · DS ≤ {p.get('short_scalp_max')}" + (f" и ≥ {p['short_scalp_min']:g}" if p.get("short_scalp_min") is not None else "") + (f" · DG ≤ {p['short_global_max']}" if p.get("short_global_max") is not None else "") + "\n"
                    f"Подтверждение {p.get('confirm')} · остывание "
                    + (f"откат {p['cool_drop']}" if p.get("cool_drop") is not None else f"{p['cool_declines']} подряд" if p.get("cool_declines") is not None else "выкл")
                    + f" · ликвидации {'вкл' if p.get('liq_hours') is not None else 'выкл'} · тренд {'вкл' if p.get('trend_enabled') else 'выкл'}\n"
                    f"SL {p.get('sl_pct')}{fm.dist_unit(p.get('sl_unit'))} · TP {tps}" + (f" · ATR {p.get('atr_tf')}×{p.get('atr_period')}" if "atr" in (p.get("sl_unit"), p.get("tp_unit")) else "")
                    + (" · БУ после TP1" if p.get("be_after_tp1") else "") + "\n"
                    f"Депозит {p.get('deposit'):g} $ · {p.get('trade_pct')}% · плечо {p.get('leverage')}× · {'сложный %' if p.get('compound') else 'фикс. сумма'}\n"
                    f"Пирамидинг {'вкл' if p.get('pyramid_enabled') else 'выкл'} · не открывать по выходным {'да' if tradingweek.options(p)[0] else 'нет'} · закрывать перед выходными {'да' if tradingweek.options(p)[1] else 'нет'} · ликвидация в расчёте {'да' if p.get('liquidation_sim') else 'нет'}\n"
                    f"Уведомлений: {c['alerts']}")
        else:
            log_ = self.db.list_auto_log(user["id"], HIST_N, c["id"])
            names = {"open": "вход", "add": "добор", "move_stop": "стоп → БУ", "close_weekend": "закрытие к концу недели", "close_reverse": "закрытие по развороту", "close_ds": "закрытие по DS", "close_sl": "закрытие по стопу расчёта", "manual_close": "ручное закрытие",
                     "sl_market": "стоп по маркету", "leg_stop": "сработал стоп одного входа", "close_all_legs": "закрытие по расчёту",
                     "auto_toggle": "автомод", "pause": "пауза", "resume": "возобновлён"}
            body = f"📋 {title} · журнал действий\n" + ("\n".join(f"{fm.ts_str(int(x['ts'] * 1000))[5:]} · {names.get(x['kind'], x['kind'])} · {x['status']}" + (f" — {esc(str(x['details'].get('error'))[:80])}" if x["details"].get("error") else "")
                                                       for x in log_) or "пока пусто")
        return body, [[("← Карточка", f"c:{c['id']}"), ("🔄", f"v:{c['id']}:{tab}"), self._live_btn(f"v:{c['id']}:{tab}", live)]]

    def _s_exchange(self, user, live=False, exn="hyperliquid"):
        ad = self._ad(user, exn)
        info = manage.account_info(self.db, ad, user["id"], exn)
        d = info["exchange"]
        label = EXC_LABEL[exn]
        home = EX_SCREEN[exn]
        ads = self._ads(user)
        nav = [(f"🏦 {EXC_LABEL[n]}", EX_SCREEN[n]) for n in EX_ORDER if n != exn and (not is_hl(n) or n == "hyperliquid" or ads[n].real)]
        free = next((n for n in HL_SLOTS if not ads[n].real), None)                                   # первый свободный слот: «подключить ещё один аккаунт Hyperliquid»
        if free and free != exn and free != "hyperliquid":
            nav.append((f"➕ {EXC_LABEL[free]}", EX_SCREEN[free]))
        nav.append(("← К списку", "m"))
        nav = [nav[i:i + 3] for i in range(0, len(nav), 3)]
        if not info["connected"]:
            if exn == "bybit":
                body = ("🏦 <b>Bybit</b> (только USDT-фьючерсы)\nСчёт Bybit не подключён — автомод на Bybit работает как симуляция (ордера не отправляются).\n"
                        "Подключение: <b>API-ключ и секрет</b> без права вывода средств вы присылаете сюда в чат; бот проверит права ключа, сохранит секрет зашифрованным и сразу удалит ваши сообщения.\n"
                        "<i>Тестовая сеть и демо-торговля — для проверки без реальных денег; сначала прогоните бота там.</i>")
                kb = [[("🔌 Тестовая сеть", "by:t"), ("🔌 Демо-торговля", "by:d")], [("🔌 БОЕВАЯ сеть", "cby")], *nav]
            elif exn == "blofin":
                body = ("🏦 <b>BloFin</b> (USDT-фьючерсы · крипто и TradFi)\nСчёт BloFin не подключён — автомод на BloFin работает как симуляция (ордера не отправляются).\n"
                        "Подключение: <b>API-ключ, секрет и passphrase</b> (ключ с правом торговли, без права вывода и переводов) вы присылаете сюда в чат; бот проверит права ключа и определит режим позиций (подойдёт любой: net — одна позиция на контракт, long/short «multi-mode» — лонг и шорт одновременно, независимо), "
                        "сохранит секрет зашифрованным и сразу удалит ваши сообщения.\n"
                        "<i>Демо-торговля BloFin — для проверки без реальных денег (у неё свои ключи); сначала прогоните бота там.</i>")
                body += ("\n<b>Copy Trading</b> (счёт лид-трейдера BloFin): тот же API-ключ BloFin, но бот работает с копи-счётом (нужен аккаунт лид-трейдера); сделки бота копируют ваши подписчики. Только боевая сеть, без демо; "
                         "позиции там ведутся «по ордеру», торговать можно контрактами из списка Copy Trading.")
                kb = [[("🔌 Демо-торговля", "bf:d")], [("🔌 БОЕВАЯ сеть", "cbf")], [("👥 Copy Trading (лид-трейдер)", "cbc")], *nav]
            elif exn == "upscale":
                body = ("🏦 <b>Upscale</b> (проп-трейдинг)\nСчёт Upscale не подключён — автомод на Upscale работает как симуляция (ордера не отправляются).\n"
                        "Подключение: <b>личный API-ключ</b> (<code>usk_…</code>, создаётся в приложении Upscale; торговля по API включается у каждого счёта отдельно) вы присылаете сюда в чат; бот проверит его, "
                        "предложит выбрать счёт, сохранит ключ зашифрованным и сразу удалит ваше сообщение. Ключом нельзя выводить средства.\n"
                        "<i>Начните с демо-счёта: правила платного счёта (просадка) действуют и при торговле ботом — его можно провалить.</i>")
                kb = [[("🔌 Подключить Upscale", "up")], *nav]
            else:
                sfx = _slot_sfx(exn)
                body = (f"🏦 <b>{label}</b>\nСчёт {label} не подключён — автомод {'на нём ' if sfx else ''}работает как симуляция (ордера не отправляются).\n"
                        "Подключение: адрес кошелька и ключ <b>API-кошелька</b> (не основного!) вы присылаете сюда в чат; бот проверит их, сохранит зашифрованными и сразу удалит ваши сообщения."
                        + ("\n<i>Это дополнительный аккаунт Hyperliquid: нужен другой основной кошелёк; у него свои «открывать / управлять / размер» в каждом конфиге.</i>" if sfx else ""))
                kb = [[("🔌 Подключить · тестовая сеть", f"hl:t{sfx}")], [("🔌 Подключить · БОЕВАЯ сеть", f"chl{sfx}")], *nav]
            return body, kb
        net = _net_text(d)
        if exn in ("bybit", "blofin"):
            who = f"API-ключ <code>{info['wallet']}</code>"
        elif exn == "upscale":
            who = f"Счёт <code>{info['wallet']}</code> · {esc(UP_TYPES.get(info.get('net'), str(info.get('net') or '–')))}"
        else:
            who = f"Кошелёк <code>{info['wallet']}</code> · API-кошелёк <code>{info['agent'] or '–'}</code>"
        kind = " · USDT-фьючерсы" if exn in ("bybit", "blofin") else " · проп-трейдинг" if exn == "upscale" else ""
        if d.get("copy"):
            kind = " · 👥 Copy Trading (лид-трейдер)"
        lines = [f"🏦 <b>{label}</b> ({net})" + kind, who]
        if d.get("copy"):
            lines.append("⚠️ Сделки на этом счёте копируют подписчики лидера.")
        acc = info["account"]
        if info["error"]:
            lines.append(f"⚠️ {esc(str(info['error']))}")
        elif acc.get("equity") is not None:
            lines.append(f"Капитал <b>{fm.num(acc.get('equity'), 2)} $</b>" + (f" · свободно {fm.num(acc.get('free'), 2)} $" if acc.get("free") is not None else "") + f" · в марже {fm.num(acc.get('used'), 2)} $")
        if not info["error"]:
            lines.append("")
            lines += ([f"{'🟢' if p['side'] == 'long' else '🔴'} {esc(str(p['symbol']))} {p['size']:g} · вход {fm.price(p['entry'])} · ликвид. {fm.price(p['liq'])} · PnL {fm.usd(p['pnl_usd'] or 0, 2)} · {p['leverage'] or '–'}×"
                       for p in info["positions"]] or ["Открытых позиций на бирже нет."])
            if info["orders"]:
                lines.append(f"Открытых ордеров: {len(info['orders'])}")
            for f in info["fills"][:5]:
                lines.append(f"• {fm.ts_str(int(f['ts']))[5:] if f.get('ts') else ''} {f['side']} {f['amount']:g} @ {fm.price(f['price'])}" + (f" · PnL {f['pnl']}" if f.get("pnl") not in (None, "", "0.0", "0") else ""))
        test = "t" if exn == "hyperliquid" else f"t:{EXC_CODE[exn]}"
        return "\n".join(lines), [[("🔄", home), self._live_btn(home, live)], [("🔌 Отключить", EX_DISCONNECT[exn]), ("🧪 Тест", test)], [("❌ Закрыть позицию", f"cl:{EXC_CODE[exn]}")], *nav]

    def _s_exchange_hl(self, user, n="1", live=False):
        return self._s_exchange(user, live, _hl_n(n))

    SIDE_LS = {"long": "l", "short": "s"}

    @staticmethod
    def _pos_line(label, p):
        """Позиция одной строкой: «🟢 Hyperliquid · BTC лонг 0.5 · вход 100 · PnL +12 $»."""
        base = str(p.get("symbol") or "?").split("/")[0]
        pnl = p.get("pnl_usd")
        return (f"{'🟢' if p.get('side') == 'long' else '🔴'} <b>{esc(label)}</b> · {esc(base)} {'лонг' if p.get('side') == 'long' else 'шорт'} {p.get('size', 0):g}"
                + (f" · вход {fm.price(p['entry'])}" if p.get("entry") else "") + (f" · PnL {fm.usd(pnl, 2)}" if pnl is not None else ""))

    def _real_positions(self, user, only=None):
        """Реальные позиции на подключённых счетах: ([(биржа, позиция)], [ошибки]). only — только эта биржа."""
        rows, errs = [], []
        for n, ad in self._ads(user).items():
            if (only and n != only) or not ad.real:
                continue
            try:
                rows += [(n, p) for p in ad.positions()]
            except Exception as e:
                errs.append(f"{EXC_LABEL[n]}: {str(e)[:120]}")
        return rows, errs

    def _s_close_list(self, user, code=None, live=False):
        """Ручное закрытие: все реальные позиции на подключённых счетах (или одного счёта), по кнопке на каждую."""
        only = EXC.get(code) if code else None
        rows, errs = self._real_positions(user, only)
        lines = ["❌ <b>Закрыть позицию</b>" + (f" · {EXC_LABEL[only]}" if only else ""), "Любая позиция на счёте — в том числе открытая не ботом. Закрывается по рынку, целиком или долей: нажмите на позицию и выберите долю."]
        kb = []
        for n, p in rows[:12]:
            base = str(p.get("symbol") or "?").split("/")[0]
            ls = self.SIDE_LS.get(p.get("side"), "l")
            lines.append(self._pos_line(EXC_LABEL[n], p))
            kb.append([(f"❌ {EXC_SHORT[n]} · {base} {'лонг' if ls == 'l' else 'шорт'}", f"clc:{EXC_CODE[n]}:{base}:{ls}")])
        if len(rows) > 12:
            lines.append(f"…и ещё {len(rows) - 12}: остальные закрываются на экране биржи или командой /close.")
        if not rows and not errs:
            lines.append("Открытых позиций на бирже нет." if any(a.real for a in self._ads(user).values()) else "Биржа не подключена — закрывать нечего.")
        lines += [f"⚠️ {esc(e)}" for e in errs]
        kb.append([("🔄", f"cl:{code}" if code else "cl"), ("← К списку", "m")])
        return "\n".join(lines), kb

    def _s_close_confirm(self, user, code, base, ls, live=False):
        exn, side = _exn(code), "long" if ls == "l" else "short"
        rows, errs = self._real_positions(user, exn)
        pos = next((p for _n, p in rows if str(p.get("symbol") or "").split("/")[0] == base and p.get("side") == side), None)
        back = [("← Позиции", f"cl:{code}")]
        if pos is None:
            return f"❌ Позиции {esc(base)} ({'лонг' if side == 'long' else 'шорт'}) на {EXC_LABEL[exn]} уже нет.", [back]
        body = ["❌ <b>Закрыть по рынку?</b>", self._pos_line(EXC_LABEL[exn], pos),
                "Выберите долю позиции. Полное закрытие снимает и висящие стоп и тейки; расчёт стратегии по этой позиции продолжается, но новых входов по ней бот не делает."]
        return "\n".join(body), [[(f"{v}%", f"cly:{code}:{base}:{ls}:{v}") for v in (25, 50, 75)], [("100% — вся позиция", f"cly:{code}:{base}:{ls}:100")], [("Отмена", f"cl:{code}")]]

    def _s_exchange_bybit(self, user, live=False):
        return self._s_exchange(user, live, "bybit")

    def _s_exchange_upscale(self, user, live=False):
        return self._s_exchange(user, live, "upscale")

    def _s_exchange_blofin(self, user, live=False):
        return self._s_exchange(user, live, "blofin")

    # ---- RISEx: только для TradFi, поэтому отдельный экран (в крипто-списках бирж, карточках конфигов и /ex его нет) ----
    def _s_exchange_risex(self, user, live=False):
        ad = self._ad(user, "risex")
        info = manage.account_info(self.db, ad, user["id"], "risex")
        nav = [("← К списку", "m")]
        if not info["connected"]:
            body = ("🏦 <b>RISEx</b> (только автоторговля TradFi)\nСчёт RISEx не подключён — автоторговля TradFi на RISEx работает как симуляция (ордера не отправляются).\n"
                    "Подключение: <b>адрес аккаунта</b> и <b>приватный ключ API-кошелька</b> (создаётся на сайте RISEx в разделе API: торгует, но не выводит средства) вы присылаете сюда в чат; "
                    "бот проверит их, сохранит ключ зашифрованным и сразу удалит ваши сообщения.\n"
                    "<i>Сначала прогоните бота на тестовой сети. Включается автоторговля на сайте: TradFi → «Сигналы в Telegram» → конфиг → RISEx.</i>")
            return body, [[("🔌 Подключить · тестовая сеть", "rx:t")], [("🔌 Подключить · БОЕВАЯ сеть", "crm")], nav]
        d = info["exchange"]
        lines = [f"🏦 <b>RISEx</b> ({_net_text(d)}) · только TradFi", f"Аккаунт <code>{info['wallet']}</code> · API-кошелёк <code>{info['agent'] or '–'}</code>"]
        acc = info["account"]
        if info["error"]:
            lines.append(f"⚠️ {esc(str(info['error']))}")
        elif acc.get("equity") is not None:
            lines.append(f"Капитал <b>{fm.num(acc.get('equity'), 2)} $</b>" + (f" · свободно {fm.num(acc.get('free'), 2)} $" if acc.get("free") is not None else "") + f" · в марже {fm.num(acc.get('used'), 2)} $")
        if not info["error"]:
            lines.append("")
            lines += ([f"{'🟢' if p['side'] == 'long' else '🔴'} {esc(str(p['symbol']))} {p['size']:g} · вход {fm.price(p['entry'])} · ликвид. {fm.price(p['liq'])} · PnL {fm.usd(p['pnl_usd'] or 0, 2)} · {p['leverage'] or '–'}×"
                       for p in info["positions"]] or ["Открытых позиций на бирже нет."])
            if info["orders"]:
                lines.append(f"Открытых ордеров (в том числе стоп и тейки): {len(info['orders'])}")
            for f in info["fills"][:5]:
                lines.append(f"• {fm.ts_str(int(f['ts']))[5:] if f.get('ts') else ''} {f['side']} {f['amount']:g} @ {fm.price(f['price'])}" + (f" · PnL {f['pnl']}" if f.get("pnl") not in (None, "", "0.0", "0") else ""))
        return "\n".join(lines), [[("🔄", "xr")], [("🔌 Отключить", "cdr"), ("❌ Закрыть все позиции", "crc")], nav]

    def _s_confirm_risex_live(self, user, live=False):
        return self._confirm("🔌 Подключить <b>БОЕВУЮ</b> сеть RISEx? Автоторговля TradFi сможет торговать реальными деньгами. Присылайте ключ только API-кошелька, не основного.", "rx:m", "xr")

    def _s_confirm_disconnect_risex(self, user, live=False):
        return self._confirm("🔌 Отключить счёт RISEx? Сохранённый ключ будет удалён, автоторговля TradFi на RISEx выключится у всех конфигов. Открытые на бирже позиции это не закрывает.", "dxr", "xr")

    def _s_confirm_close_risex(self, user, live=False):
        return self._confirm("❌ Закрыть по рынку ВСЕ позиции на RISEx и снять их стоп и тейки? Бот потом не будет вести эти позиции; автоторговля при этом остаётся включённой.", "rcy", "xr")

    def _s_exsettings(self, user, cid, live=False):
        """Настройки конфига по биржам: автомод, база размера и собственные размер / лимитный вход каждой биржи (поверх параметров конфига)."""
        c = self._cfg(user, cid)
        p = c["params"]
        ads = self._ads(user)
        lines = [f"🏦 <b>#{c['id']} {esc(c['name'])}</b> · настройки по биржам",
                 f"Конфиг: {p['trade_pct']:g}% × {p['leverage']:g}×" + (f" · добор {p.get('pyramid_pct') or 0:g}% × {(p.get('pyramid_leverage') or p['leverage']):g}×" if p.get("pyramid_enabled") else "")
                 + (f" · вход лимиткой {p['entry_limit_pct']:g}% ({'по ходу' if p.get('entry_limit_dir') == 'breakout' else 'на откат'}, {p.get('entry_limit_ttl_h') or 4:g} ч)" if p.get("entry_limit_pct") else " · вход по рынку"), ""]
        kb = []
        names = [n for n in EX_ORDER if not is_hl(n) or n == "hyperliquid" or self._shown(c, n, ads[n].real)]            # лишние слоты Hyperliquid не показываем, пока аккаунт не подключён
        for n in names:
            a, ad, k = c["ex"][n], ads[n], EXC_CODE[n]
            lines.append(f"<b>{EXC_LABEL[n]}</b> ({'счёт подключён' if ad.real else 'не подключён — симуляция'}): {_onoff(a)}")
            lines.append(f"   размер: {fm.over_line(a['over'])}" if a["over"] else "   размер и вход — как в конфиге")
            kb.append([(f"📐 Размер · {EXC_LABEL[n]}", f"sz:{c['id']}:{k}"), (f"{'✅' if a['open'] else '⬜'} Открывать", f"a:{c['id']}:o:{k}"), (f"{'✅' if a['manage'] else '⬜'} Управлять", f"a:{c['id']}:m:{k}")])
        lines += ["", "<i>Сигналы и правила выхода (стоп, тейки, БУ) общие — из конфига. Лимитный вход и остальное для биржи: /ex " + f"{c["id"]} {'|'.join(EX_ALIAS[n] for n in names)} ключ=значение.</i>"]
        kb.append([("← Карточка", f"c:{c['id']}"), ("🔄", f"cx:{c['id']}")])
        return "\n".join(lines), kb

    def _s_test(self, user, code="h", live=False):
        exn = _exn(code)
        d = self._ad(user, exn).describe()
        suffix = "" if exn == "hyperliquid" else f":{code}"
        if exn == "upscale":
            size = "Маржа 1 $ (или больше — до 5 $, если нужно), плечо подбирается под минимальный ордер Upscale (по умолчанию ≈ 10 $ объёма; точное значение биржа не публикует — отклонит ордер с понятной ошибкой)"
        elif exn == "bybit":
            size = "Маржа от 1 $ (если минимальный ордер велик — до 5 $), плечо подбирается под минимум биржи: не меньше минимального количества BTC (у Bybit это порядка сотни долларов объёма)"
        else:
            size = "Маржа 1 $" + (f" × {int(-(-(d['min_notional'] * 1.1) // 1))}× (минимальный ордер биржи {d['min_notional']:g} $ объёма)" if d["min_notional"] else "")
        body = (f"🧪 <b>Тестовая позиция по BTC · {EXC_LABEL[exn]}</b>\n{size}"
                + ".\n" + ("Это <b>реальный</b> ордер на " + esc(EXC_LABEL[exn]) + f" ({_net_text(d).replace('<b>', '').replace('</b>', '')})." if d["real"] else "Биржа не подключена — будет симуляция (запись в журнал).")
                + "\nПозиция без стопа и тейков; закрывается кнопкой ниже.")
        return body, [[("🧪 Лонг", f"cty:long{suffix}"), ("🧪 Шорт", f"cty:short{suffix}")], [("❌ Закрыть тестовую", f"ctc{suffix}")], [("← К списку", "m")]]

    def _confirm(self, text, yes, back):
        return text, [[("✅ Да", yes), ("Отмена", back)]]

    def _s_confirm_auto(self, user, cid, which, code="h", live=False):
        c = self._cfg(user, cid)
        exn = _exn(code)
        what = "открывать позиции по сигналу" if which == "o" else "управлять позицией (стоп в БУ, закрытия)"
        ad = self._ad(user, exn)
        where = f"на {EXC_LABEL[exn]}" if ad.real else "(симуляция — только запись в журнал)"
        sfx = "" if exn == "hyperliquid" else f":{code}"
        return self._confirm(f"🤖 Включить автомод «{what}» для <b>#{c['id']} {esc(c['name'])}</b> на {EXC_LABEL[exn]}?\nБот будет делать это сам {where}.", f"ay:{c['id']}:{which}{sfx}", f"c:{c['id']}")

    def _s_confirm_del(self, user, cid, live=False):
        c = self._cfg(user, cid)
        return self._confirm(f"🗑 Удалить конфиг <b>#{c['id']} {esc(c['name'])}</b>? Бот перестанет по нему считать и присылать сигналы. Открытая на бирже позиция останется со своими стопом и тейками, но бот её больше не ведёт (БУ, закрытие по развороту, уведомления); стоящая лимитка на вход будет снята.", f"dy:{c['id']}", f"c:{c['id']}")

    def _s_confirm_test(self, user, side, code="h", live=False):
        exn = _exn(code)
        d = self._ad(user, exn).describe()
        sfx = "" if exn == "hyperliquid" else f":{code}"
        return self._confirm(f"🧪 Открыть тестовую позицию по BTC ({'лонг' if side == 'long' else 'шорт'}), маржа {'1–5 $ (плечо — под минимум биржи)' if exn == 'bybit' else '1 $'}?" + (f" Это <b>реальный</b> ордер на {EXC_LABEL[exn]}." if d["real"] else " Биржа не подключена — симуляция.")
                             + (" ⚠️ Счёт лид-трейдера Copy Trading: <b>подписчики скопируют эту позицию</b>, а её закрытие закроет и их позиции." if d.get("copy") else ""), f"tgo:{side}{sfx}", f"t{sfx}")

    def _s_confirm_close(self, user, code="h", live=False):
        exn = _exn(code)
        sfx = "" if exn == "hyperliquid" else f":{code}"
        return self._confirm(f"❌ Закрыть позицию по BTC на {EXC_LABEL[exn]} целиком (рыночным ордером) и снять висящие ордера?", f"tcgo{sfx}", f"t{sfx}")

    def _s_confirm_hl(self, user, n="1", live=False):
        slot = _hl_n(n)
        return self._confirm(f"🔌 Подключить <b>БОЕВУЮ</b> сеть {EXC_LABEL[slot]}? Автомод сможет торговать реальными деньгами. Присылайте ключ только API-кошелька с ограниченным сроком действия.", f"hl:m{_slot_sfx(slot)}", EX_SCREEN[slot])

    def _s_confirm_bybit_live(self, user, live=False):
        return self._confirm("🔌 Подключить <b>БОЕВОЙ</b> счёт Bybit? Автомод сможет торговать USDT-фьючерсами на реальные деньги. Ключ — только с правом торговли контрактами, без права вывода.", "by:m", "xb")

    def _s_confirm_disconnect(self, user, n="1", live=False):
        slot = _hl_n(n)
        return self._confirm(f"🔌 Отключить счёт {EXC_LABEL[slot]}? Сохранённый ключ будет удалён, автомод на {EXC_LABEL[slot]} выключится у всех конфигов. Открытые на бирже позиции это не закрывает.", f"dxy{_slot_sfx(slot)}", EX_SCREEN[slot])

    def _s_confirm_disconnect_upscale(self, user, live=False):
        return self._confirm("🔌 Отключить счёт Upscale? Сохранённый API-ключ будет удалён, автомод на Upscale выключится у всех конфигов. Открытые на бирже позиции это не закрывает.", "dxu", "xu")

    def _s_confirm_upscale_account(self, user, idx, live=False):
        """Подтверждение платного / турнирного счёта Upscale перед подключением: правила просадки действуют и для бота."""
        st = self.svc._up.get(user["id"])
        acc = (st or {}).get("accounts", [])
        if not st or not idx.isdigit() or int(idx) >= len(acc):
            return "⌛ Выбор счёта устарел. Начните заново: /upscale", [[("← Upscale", "xu")]]
        a = acc[int(idx)]
        return self._confirm(f"⚠️ Подключить <b>{esc(UP_TYPES.get(a['type'], a['type']))}</b> ({fm.num(a['equity'], 2)} $)? Бот будет торговать на нём по сигналам, а правила счёта (лимиты просадки, фазы) продолжают действовать: "
                             "серия убытков может провалить платный счёт. Рекомендуем сначала проверить бота на демо-счёте.", f"upa:{idx}:y", "xu")

    def _s_confirm_blofin_live(self, user, live=False):
        return self._confirm("🔌 Подключить <b>БОЕВОЙ</b> счёт BloFin? Автомод и автоторговля TradFi смогут торговать USDT-фьючерсами на реальные деньги. Ключ — только с правом торговли, без права вывода и переводов.", "bf:m", "xf")

    def _s_confirm_blofin_copy(self, user, live=False):
        return self._confirm("👥 Подключить счёт <b>Copy Trading</b> лид-трейдера BloFin? <b>Все</b> сделки бота — автомод, автоторговля TradFi и тестовая позиция — будут <b>копировать ваши подписчики</b> на реальные деньги, "
                             "а закрытие позиции закроет и их позиции. Ключ — с правом торговли и без права вывода и переводов; аккаунт BloFin должен быть лид-трейдером.", "bf:c", "xf")

    def _s_confirm_disconnect_blofin(self, user, live=False):
        return self._confirm("🔌 Отключить счёт BloFin? Сохранённые ключ, секрет и passphrase будут удалены, автомод и автоторговля TradFi на BloFin выключатся у всех конфигов. Открытые на бирже позиции это не закрывает.", "dxf", "xf")

    def _s_confirm_disconnect_bybit(self, user, live=False):
        return self._confirm("🔌 Отключить счёт Bybit? Сохранённый секрет будет удалён, автомод на Bybit выключится у всех конфигов. Открытые на бирже позиции это не закрывает.", "dxb", "xb")

    PCTS = (5, 10, 15, 20, 25, 30, 50, 100)
    LEVS = (1, 2, 3, 5, 10, 15, 20, 25)

    def _s_sizing(self, user, cid, code="c", live=False):
        """Размер входа: «c» (по умолчанию) — параметры самого конфига (влияют на расчёт и на все биржи без своих настроек); «h» / «b» — свои настройки для Hyperliquid / Bybit."""
        c = self._cfg(user, cid)
        p = c["params"]
        exn = EXC.get(code)
        over = c["ex"][exn]["over"] if exn else {}
        eff = manage.effective_params(p, over)
        pyr = p.get("pyramid_enabled")
        suffix = f":{code}" if exn else ""
        own = lambda k: " (своя)" if k in over else ""
        title = f"📐 <b>#{c['id']} {esc(c['name'])}</b> · размер входа" + (f" · <b>{EXC_LABEL[exn]}</b>" if exn else " · конфиг")
        body = [title, "Доля (ряды 1–2) и плечо (ряды 3–4):",
                f"Доля депозита на вход: <b>{eff['trade_pct']:g}%</b>{own('trade_pct')} · плечо: <b>{eff['leverage']:g}×</b>{own('leverage')} → объём {eff['trade_pct'] * eff['leverage']:g}% депозита"
                + (f"\nДобор: <b>{eff.get('pyramid_pct') or 0:g}%</b> · плечо добора <b>{(eff.get('pyramid_leverage') or eff['leverage']):g}×</b>" if pyr else "")]
        if exn:
            ecfg = c["ex"][exn]
            body.append("База: " + ("<b>баланс счёта</b> на бирже" if ecfg.get("base") == "account" else "<b>депозит из конфига</b> " + f"({p['deposit']:g} $)"))
            body.append(f"<i>Только для {EXC_LABEL[exn]}: остальные биржи и расчёт (бэктест) берут размер из конфига ({p['trade_pct']:g}% × {p['leverage']:g}×). Действует на новые входы.</i>")
        else:
            body.append("<i>Меняет размер НОВЫХ входов на биржах без своих настроек и расчёты по истории; позиции, уже открытые на бирже, не меняются. Своё значение для биржи: кнопка «Настройки по биржам».</i>")
        body.append("<i>Любое другое значение: /" + (f"ex {c['id']} {EX_ALIAS[exn]} trade_pct=ПРОЦЕНТ leverage=ПЛЕЧО" if exn else f"size {c['id']} ПРОЦЕНТ ПЛЕЧО") + "</i>")
        cur_p, cur_l = eff["trade_pct"], eff["leverage"]
        kb = [[(f"{'✅' if abs(cur_p - v) < 1e-9 else ''}{v}%", f"szp:{c['id']}:{v}{suffix}") for v in self.PCTS[:4]], [(f"{'✅' if abs(cur_p - v) < 1e-9 else ''}{v}%", f"szp:{c['id']}:{v}{suffix}") for v in self.PCTS[4:]],
              [(f"{'✅' if abs(cur_l - v) < 1e-9 else ''}{v}×", f"szl:{c['id']}:{v}{suffix}") for v in self.LEVS[:4]], [(f"{'✅' if abs(cur_l - v) < 1e-9 else ''}{v}×", f"szl:{c['id']}:{v}{suffix}") for v in self.LEVS[4:]]]
        if exn:
            kb.append([("↩ Как в конфиге", f"szr:{c['id']}:{code}")])
        kb.append([("← Карточка", f"c:{c['id']}"), ("🏦 По биржам", f"cx:{c['id']}")])
        return "\n".join(body), kb

    def _s_confirm_panic(self, user, live=False):
        real = [a.describe() for a in self._ads(user).values() if a.real]
        where = "на " + ", ".join(f"{esc(EXC_LABEL.get(d['name'], d['name']))} ({_net_text(d)})" for d in real) if real else "(счёт не подключён — закрывать нечего, только выключится автомод)"
        return self._confirm(f"🚨 <b>СТОП ВСЁ</b>\nАвтомод выключится у ВСЕХ конфигов, все позиции {where} закроются по рынку, все ордера (стопы, тейки) снимутся. Продолжить?", "pny", "m")

    def _s_confirm_off(self, user, live=False):
        return self._confirm("⛔ Выключить автомод у ВСЕХ ваших конфигов? Уже открытые на бирже позиции это не закрывает.", "offy", "m")

    # ------------------------------------------------------------------ вход
    def open(self, chat, user, screen="m"):
        """Новое сообщение с экраном (команда /monitor)."""
        body, kb = self.render(user, screen)
        self.svc.tg.send_message(chat, self._wrap(body, False), keyboard=kb)

    @staticmethod
    def _wrap(body, live, until=None):
        now = time.strftime("%H:%M:%S", time.gmtime())
        foot = f"\n\n🕒 {now} UTC" + (f" · 🔴 LIVE до {time.strftime('%H:%M', time.gmtime(until))}" if live and until else "")
        return body + foot

    def handle_callback(self, cb):
        tg = self.svc.tg
        cid_ = cb["id"]
        user = self.db.user_by_telegram((cb.get("from") or {}).get("id"))
        msg = cb.get("message")
        if not user:
            tg.answer_callback(cid_, "Аккаунт не привязан: /link КОД", alert=True)
            return
        if not msg:
            tg.answer_callback(cid_)
            return
        chat, mid = msg["chat"]["id"], msg["message_id"]
        data = cb.get("data") or ""
        toast, alert, screen = None, False, None
        try:
            toast, alert, screen = self._act(user, data, chat, mid)
        except manage.ManageError as e:
            toast, alert, screen = str(e), True, "m" if e.code == 404 else None
        except Exception as e:                                                     # одна кнопка не должна ронять бота
            log.exception("callback %s", data)
            toast, alert = f"Ошибка: {e}"[:180], True
        tg.answer_callback(cid_, toast, alert)
        if screen is not None:
            self._show(chat, mid, user, screen)

    def _act(self, user, data, chat, mid):
        """-> (всплывающее сообщение, это предупреждение?, экран для показа или None). Экраны-строки совпадают с callback_data кнопок."""
        uid = user["id"]
        kind, *a = data.split(":")
        if kind == "noop":
            return None, False, None
        if kind == "a":                                                            # переключатель автомода: включение — через подтверждение, выключение сразу
            c = self._cfg(user, a[0])
            exn = _exn(a[2] if len(a) > 2 else None)
            sfx = "" if exn == "hyperliquid" else f":{a[2]}"
            if c["paused"]:
                return "Конфиг на паузе — сначала возобновите", True, None
            cur = c["ex"][exn]["open" if a[1] == "o" else "manage"]
            if not cur:
                return None, False, f"ca:{a[0]}:{a[1]}{sfx}"
            manage.set_auto(self.db, self._ad(user, exn), uid, c["id"], open_=False if a[1] == "o" else None, manage=False if a[1] == "m" else None, exchange=exn)
            return f"Автомод выключен ({EXC_LABEL[exn]})", False, f"c:{a[0]}"
        if kind == "cu":                                                           # опция «догнать свежий сигнал»: параметры — командой /catchup
            c = self._cfg(user, a[0])
            cu = manage.set_catchup(self.db, self._ad(user), uid, c["id"], on=not c["catchup"]["on"])
            return ("Догоняю сигнал: бот проверит последний сигнал при ближайшей проверке" if cu["armed"] else "Включено: сработает при включении автомода «открывать»" if cu["on"] else "Выключено"), False, f"c:{a[0]}"
        if kind == "ab":                                                           # база размера входа: депозит конфига <-> реальный баланс счёта
            c = self._cfg(user, a[0])
            exn = _exn(a[1] if len(a) > 1 else None)
            new = "config" if c["ex"][exn].get("base") == "account" else "account"
            manage.set_auto(self.db, self._ad(user, exn), uid, c["id"], base=new, exchange=exn)
            return ("Размер входа теперь считается от баланса счёта на бирже" if new == "account" else "Размер входа считается от депозита конфига"), False, f"c:{a[0]}"
        if kind in ("szp", "szl", "szr"):
            c = self._cfg(user, a[0])
            code = a[2] if kind != "szr" and len(a) > 2 else (a[1] if kind == "szr" and len(a) > 1 else None)
            exn = EXC.get(code)
            if exn:                                                                # своя настройка для биржи: расчёт и другие биржи не затрагиваются
                if kind == "szr":
                    manage.set_ex_over(self.db, self._ad(user, exn), uid, c["id"], exn, trade_pct=None, leverage=None, pyramid_pct=None, pyramid_leverage=None)
                    return f"{EXC_LABEL[exn]}: размер как в конфиге", False, f"sz:{a[0]}:{code}"
                over = manage.set_ex_over(self.db, self._ad(user, exn), uid, c["id"], exn, **({"trade_pct": float(a[1])} if kind == "szp" else {"leverage": float(a[1])}))
                eff = manage.effective_params(c["params"], over)
                return f"{EXC_LABEL[exn]}: {eff['trade_pct']:g}% депозита × {eff['leverage']:g}×", False, f"sz:{a[0]}:{code}"
            r = manage.set_sizing(self.db, self._ad(user), uid, c["id"], **({"trade_pct": float(a[1])} if kind == "szp" else {"leverage": float(a[1])}))
            self.svc.forget(c["id"])
            return f"Теперь: {r['trade_pct']:g}% депозита × {r['leverage']:g}×", False, f"sz:{a[0]}"
        if kind == "ay":
            c = self._cfg(user, a[0])
            exn = _exn(a[2] if len(a) > 2 else None)
            ad = self._ad(user, exn)
            manage.set_auto(self.db, ad, uid, c["id"], open_=True if a[1] == "o" else None, manage=True if a[1] == "m" else None, exchange=exn)
            return (f"Автомод включён ({EXC_LABEL[exn]})" + ("" if ad.real else ", симуляция")), False, f"c:{a[0]}"
        if kind == "p":
            c = self._cfg(user, a[0])
            manage.set_paused(self.db, uid, c["id"], not c["paused"])
            self.svc.forget(c["id"])
            return ("Конфиг на паузе, автомод выключен" if not c["paused"] else "Конфиг возобновлён"), False, f"c:{a[0]}"
        if kind == "dy":
            name = manage.remove_config(self.db, uid, a[0], self._ads(user))
            return f"Удалён: {name}", False, "m"
        if kind == "e":
            c = self._cfg(user, a[0])
            import json
            body = json.dumps({"format": "maverick-config", "version": 1, "name": c["name"], "tf": c["tf"], "params": c["params"]}, ensure_ascii=False, indent=2)
            self.svc.tg.send_document(chat, f"maverick-config_{c['id']}.json", body.encode("utf-8"), caption=c["name"])
            return "Файл отправлен", False, None
        if kind == "tgo":
            exn = _exn(a[1] if len(a) > 1 else None)
            r = manage.test_open(self.db, self._ad(user, exn), uid, a[0], 1.0)
            txt = ("Симуляция: ордер не отправлялся" if r["status"] == "dry_run" else f"{EXC_LABEL[exn]}: открыта, маржа {r['margin']:g} $ × {r['leverage']}× = объём {r['notional']:g} $")
            return txt, True, "t" if exn == "hyperliquid" else f"t:{a[1]}"
        if kind == "tcgo":
            exn = _exn(a[0] if a else None)
            r = manage.test_close(self.db, self._ad(user, exn), uid)
            return ("Симуляция: закрывать нечего" if r["status"] == "dry_run" else "На бирже нет позиции по BTC" if r["status"] == "skipped" else "Позиция по BTC закрыта"), True, "t" if exn == "hyperliquid" else f"t:{a[0]}"
        if kind == "hl":                                                           # начать подключение счёта: дальше бот ждёт адрес и ключ обычными сообщениями
            self.svc.start_hl_connect(chat, user, testnet=(a[0] != "m"), slot=_hl_n(a[1] if len(a) > 1 else None))
            return "Жду адрес кошелька", False, None
        if kind == "hlx":
            self.svc.cancel_hl(user)
            return "Подключение отменено", False, EX_SCREEN[_hl_n(a[0] if a else None)]
        if kind == "by":                                                           # начать подключение Bybit: дальше бот ждёт API-ключ и секрет обычными сообщениями
            self.svc.start_bybit_connect(chat, user, {"t": "testnet", "d": "demo", "m": "live"}.get(a[0], "testnet"))
            return "Жду API-ключ", False, None
        if kind == "byx":
            self.svc.cancel_hl(user)
            return "Подключение отменено", False, "xb"
        if kind == "bf":                                                           # начать подключение BloFin: дальше бот ждёт API-ключ, секрет и passphrase обычными сообщениями
            self.svc.start_blofin_connect(chat, user, {"d": "demo", "m": "live", "c": "live"}.get(a[0], "demo"), copy=a[0] == "c")
            return "Жду API-ключ", False, None
        if kind == "bfx":
            self.svc.cancel_hl(user)
            return "Подключение отменено", False, "xf"
        if kind == "dxf":
            manage.disconnect_account(self.db, uid, "blofin")
            return "Счёт BloFin отключён, автомод на нём выключен", False, "xf"
        if kind == "up":                                                           # начать подключение Upscale: дальше бот ждёт API-ключ обычным сообщением
            self.svc.start_upscale_connect(chat, user)
            return "Жду API-ключ", False, None
        if kind == "upx":
            self.svc.cancel_hl(user)
            return "Подключение отменено", False, "xu"
        if kind == "upa":                                                          # выбор счёта Upscale из списка: demo — сразу, остальные — через подтверждение (экран cup)
            st = self.svc._up.get(uid)
            acc = (st or {}).get("accounts", [])
            if not st or not a[0].isdigit() or int(a[0]) >= len(acc):
                return "Выбор счёта устарел — начните заново: /upscale", True, "xu"
            if acc[int(a[0])]["type"] != "demo" and not (len(a) > 1 and a[1] == "y"):
                return None, False, f"cup:{a[0]}"
            return self.svc.finish_upscale_connect(chat, user, int(a[0])), False, "xu"
        if kind == "rx":                                                           # начать подключение RISEx: дальше бот ждёт адрес аккаунта и ключ API-кошелька обычными сообщениями
            self.svc.start_risex_connect(chat, user, "mainnet" if a and a[0] == "m" else "testnet")
            return "Жду адрес аккаунта", False, None
        if kind == "rxx":
            self.svc.cancel_hl(user)
            return "Подключение отменено", False, "xr"
        if kind == "dxr":
            manage.disconnect_account(self.db, uid, "risex")
            return "Счёт RISEx отключён, автоторговля на нём выключена", False, "xr"
        if kind == "rcy":                                                          # закрыть всё на RISEx (стопы и тейки снимаются вместе с позициями)
            ad = self._ad(user, "risex")
            if not ad.real:
                return "Счёт RISEx не подключён — закрывать нечего", True, "xr"
            r = ad.close_all()
            trade_log("manual_close_all", "warn", user=uid, exchange="risex", closed=len(r.get("closed", [])), errors=len(r.get("errors", [])))
            if r.get("errors"):
                self.svc.send(chat, "⚠️ <b>RISEx: закрыто не всё</b>\n" + "\n".join(f"• {esc(str(e)[:200])}" for e in r["errors"]) + "\nПроверьте счёт на бирже вручную.")
            return f"Закрыто позиций: {len(r.get('closed', []))}, снято ордеров: {r.get('cancelled', 0)}" + (f"; ОШИБКИ: {len(r['errors'])}" if r.get("errors") else ""), bool(r.get("errors")), "xr"
        if kind == "dxu":
            manage.disconnect_account(self.db, uid, "upscale")
            return "Счёт Upscale отключён, автомод на нём выключен", False, "xu"
        if kind == "dxy":
            slot = _hl_n(a[0] if a else None)
            manage.disconnect_account(self.db, uid, slot)
            return f"Счёт {EXC_LABEL[slot]} отключён, автомод на нём выключен", False, EX_SCREEN[slot]
        if kind == "dxb":
            manage.disconnect_account(self.db, uid, "bybit")
            return "Счёт Bybit отключён, автомод на нём выключен", False, "xb"
        if kind == "cly":                                                          # закрыть позицию (долю) по рынку: cly:КОД:МОНЕТА:l|s:ПРОЦЕНТ
            code, base, ls, pct = a[0], a[1], a[2], a[3]
            exn, side = _exn(code), "long" if ls == "l" else "short"
            try:
                share = int(pct) / 100
                r = manage.close_position(self.db, self._ad(user, exn), uid, base, side, share, exn)
            except ValueError:
                return "Неверная доля", True, f"cl:{code}"
            except manage.ManageError as e:
                return str(e)[:190], True, f"cl:{code}"
            if r["status"] == "skipped":
                return (str((r.get("result") or {}).get("note") or "Не закрыто")[:190]), True, f"cl:{code}"
            return (f"{EXC_LABEL[exn]}: {base} {'лонг' if side == 'long' else 'шорт'} — закрыто {pct}%" + ("" if r["status"] == "sent" else f" ({r['status']})")), False, f"cl:{code}"
        if kind == "pny":
            r = manage.panic(self.db, self._ads(user), uid)
            txt = f"Автомод выкл. у {r['auto_off']}; закрыто позиций {len(r['closed'])}, снято ордеров {r['cancelled']}" + (f"; ОШИБКИ: {len(r['errors'])} — см. /tradelog" if r["errors"] else "")
            if r["errors"]:
                self.svc.send(chat, "🚨 <b>СТОП ВСЁ: есть ошибки</b>\n" + "\n".join(f"• {esc(str(e)[:200])}" for e in r["errors"]) + "\nПроверьте счёт на бирже вручную.")
            return txt[:190], bool(r["errors"]), "x" if r["closed"] or r["errors"] else "m"
        if kind == "offy":
            n = manage.auto_off_all(self.db, uid)
            return f"Автомод выключен у конфигов: {n}", False, "m"
        if kind == "lv":
            screen = data[3:]
            key = (chat, mid)
            if key in self.live:
                del self.live[key]
                return "Live остановлен", False, screen
            self.live[key] = {"screen": screen, "uid": uid, "until": time.time() + LIVE_TTL, "sig": None}
            return f"Live включён на {LIVE_TTL // 60} мин", False, screen
        if kind in ("c", "v", "ca", "cd", "sz", "cx"):
            self._cfg(user, a[0])                                                  # чужой или удалённый конфиг — сразу понятная ошибка, а не пустой экран
        return None, False, data                                                   # всё остальное — просто экран

    def _show(self, chat, mid, user, screen):
        key = (chat, mid)
        sub = self.live.get(key)
        live = sub is not None
        try:
            body, kb = self.render(user, screen, live)
        except manage.ManageError as e:
            body, kb = f"⚠️ {esc(str(e))}", [[("← К списку", "m")]]
        if sub:
            if screen.split(":")[0] in LIVE_SCREENS:
                sub["screen"] = screen
            else:
                del self.live[key]                                                 # ушли на подтверждение/тест — live снимаем
                live = False
                body, kb = self.render(user, screen, False)
            sub and self.live.get(key) and self.live[key].update(sig=self._sig(body, kb), until=self.live[key]["until"])
        try:
            self.svc.tg.edit_message(chat, mid, self._wrap(body, live, self.live[key]["until"] if key in self.live else None), kb)
        except TelegramError as e:
            log.warning("не удалось обновить экран: %s", e)

    @staticmethod
    def _sig(body, kb):
        return hashlib.md5((body + repr(kb)).encode()).hexdigest()

    # ------------------------------------------------------------------ live
    def refresh_live(self):
        """Перерисовывает подписанные экраны, у которых изменилось содержимое; просроченные подписки снимает."""
        now = time.time()
        for key, sub in list(self.live.items()):
            chat, mid = key
            user = self.db.get_user(sub["uid"])
            if not user:
                self.live.pop(key, None)
                continue
            expired = now >= sub["until"]
            try:
                body, kb = self.render(user, sub["screen"], not expired)
            except manage.ManageError:
                self.live.pop(key, None)
                continue
            sig = self._sig(body, kb)
            if expired:
                self.live.pop(key, None)
            elif sig == sub["sig"]:
                continue
            try:
                self.svc.tg.edit_message(chat, mid, self._wrap(body, not expired, sub["until"]), kb)
                sub["sig"] = sig
            except TelegramError as e:
                if any(w in str(e) for w in ("not found", "can't be edited", "message to edit")):
                    self.live.pop(key, None)
                else:
                    log.warning("live: %s", e)
