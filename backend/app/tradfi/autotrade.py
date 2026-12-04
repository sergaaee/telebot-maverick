"""Автоторговля по конфигам TradFi: сделки на биржах по тем же сигналам, что приходят в Telegram (notify.py), как автомод у крипто-конфигов.

Что делает бот по конфигу, у которого на бирже включено «открывать»:
  * новый сигнал -> вход по рынку с объёмом от депозита конфига или от капитала счёта; стоп и тейки встают сразу как ордера на бирже и отсчитываются от цены ЭТОЙ биржи
    (цены Hyperliquid, Bybit и Upscale по одному активу немного отличаются, а у SPY и SP500 вообще разный масштаб), в процентах из конфига;
  * после тейка 1 стоп переносится в безубыток (если так настроен выход) — на цену входа на этой бирже;
  * закрытие по обратному сигналу и перед выходными — по рынку;
  * когда расчёт закрыл позицию (тейк, стоп, ликвидация), а на бирже она ещё есть, — через 5 минут она закрывается по рынку, оставшиеся ордера снимаются.
Перед входом состояние сверяется с биржей: позиция по этому тикеру уже есть (другим конфигом или вручную) — вход пропускается, встречная позиция не закрывается. Без подключённого счёта действие
только записывается в журнал (симуляция), как у крипто-конфигов. Повторы — только до ордера: после попытки отправить ордер вход заново не пробуется (чтобы не открыть позицию дважды).
Объём ордера ограничивают TRADE_MAX_USD и минимум биржи; опоздавший сигнал (TRADFI_AUTO_MAX_AGE_MIN, 10 минут), цена, ушедшая к тейку или стопу, и цена на бирже, сильно
отличающаяся от цены Hyperliquid (TRADFI_AUTO_MAX_BASIS_PCT; только там, где масштаб цен одинаков), вход отменяют. Безубыток ставится на реальную среднюю цену входа из позиции на бирже.

Вход лимиткой (в настройках конфига «Вход лимиткой, %»): вместо входа по рынку на бирже встаёт лимитный ордер на тот же уровень, что в расчёте (уровень расчёта в масштабе цены ЭТОЙ биржи), а стоп и тейки
ставятся после исполнения от реальной цены исполнения. Ордер живёт столько же, сколько в расчёте (срок в часах, не дальше выходных), и снимается, если не исполнился за срок, расчёт отменил его
(обратный сигнал при «закрывать по обратному сигналу») или закрыл сделку до исполнения, либо автоторговлю на бирже выключили. «По ходу цены» — ордера на бирже нет: бот ждёт, пока цена дойдёт до
уровня, и входит по рынку. Без подключённого счёта (симуляция) исполнение берётся из расчёта."""
import logging
import os
import time

from .. import manage
from ..tradelog import trade_error, trade_log
from ..trading import EXCHANGE_LABELS
from . import messages, tickers

log = logging.getLogger("tradfi.auto")
VERIFY_GRACE = 300          # сек после закрытия по расчёту: столько ждём, что биржа закроет позицию сама (тейк / стоп), потом закрываем по рынку
GIVE_UP = 3600              # сек: дольше подтверждения закрытия не ждём — предупреждаем, что нужно проверить счёт
CLOSE_TRIES = 12            # попыток закрыть позицию (раз в проход) до тревоги
RECENT_CLOSE = 120          # сек: столько после закрытия позиции ботом список позиций на бирже считается мог отстать — встречный вход ждёт, а не отменяется
OPEN_TRIES = 6              # попыток войти, пока не получилось сверить позиции / узнать капитал (до ордера)
PROTECT_TRIES = 4           # попыток поставить стоп и тейки после исполнения лимитки (раз в проход), потом тревога: позиция на бирже без защиты
FINAL = ("closed", "skipped", "failed", "unknown")


def max_age_min():
    try:
        return max(1.0, float(os.getenv("TRADFI_AUTO_MAX_AGE_MIN") or 10.0))
    except ValueError:
        return 10.0


def max_basis_pct():
    """Насколько цена контракта на бирже может отличаться от цены Hyperliquid, % (TRADFI_AUTO_MAX_BASIS_PCT, по умолчанию 0.5; 0 — не проверять). Дальше — вход не делается."""
    try:
        return max(0.0, float(os.getenv("TRADFI_AUTO_MAX_BASIS_PCT") or 0.5))
    except ValueError:
        return 0.5


def enabled():
    """Общий выключатель автоторговли TradFi (TRADFI_AUTOTRADE=false — ни одного ордера)."""
    return os.getenv("TRADFI_AUTOTRADE", "true").strip().lower() not in ("0", "false", "off", "no")


class AutoTrader:
    def __init__(self, db, adapter_for, clock=time.time):
        self.db, self.adapter_for, self.clock = db, adapter_for, clock
        self.checkpoint = lambda: None          # уведомитель подставляет сохранение состояния подписки: оно нужно ДО ордера
        self.closed_at = {}                     # (конфиг, биржа) -> когда бот только что закрыл там позицию: список позиций на бирже может отставать на секунды
        self.trades = []                        # сделки обрабатываемой подписки (для проверки «по тикеру уже ждёт другой вход»)

    # ---------- создание ----------
    def new_trade(self, sub, position, signal, max_leverage, calc_price):
        """Сделка автоторговли по новой позиции: по одной записи на каждую биржу, где включено «открывать». None — автоторговля у конфига выключена."""
        on = {ex: a for ex, a in sub["auto"].items() if a["open"]}
        if not on or not enabled():
            return None
        return {"id": position["id"], "instrument": sub["instrument"], "name": sub["name"], "side": "long" if position["side"] == 1 else "short", "time": position["time"],
                "entry": position["entry"], "stop_pct": position["stop_pct"], "liq_pct": position["liquidation_pct"], "takes": position["takes"], "breakeven": position["breakeven"],
                "margin": position["margin"], "size": position["size"], "share": signal["share"], "leverage": signal["leverage"], "max_leverage": max_leverage,
                "calc_price": calc_price, "closed_at": None, "limit": position.get("limit"),
                "ex": {ex: {"status": "pending", "tries": 0, "cfg": {k: a[k] for k in ("base", "trade_pct", "leverage")}} for ex, a in on.items()}}

    @staticmethod
    def live(trades):
        """Сделки, по которым ещё что-то делается на бирже (позиции расчёта по ним нужно вести до конца)."""
        return [t for t in trades if any(r["status"] not in FINAL for r in t["ex"].values())]

    # ---------- журнал ----------
    def _do(self, sub, t, kind, ex, ad, symbol, fn, details):
        """Действие на бирже: в лог и журнал; ошибка адаптера не ломает проход. -> (статус, ответ)."""
        trade_log("auto_decision", user=sub["user_id"], tradfi=sub["id"], name=sub["name"], kind=kind, symbol=symbol, side=t["side"], exchange=ad.name, target=ex, **details)
        try:
            res = fn() or {}
            status = res.get("status", "sent")
            trade_log("auto_result", user=sub["user_id"], tradfi=sub["id"], kind=kind, status=status, result=res, target=ex)
        except Exception as e:
            res, status = {"error": str(e) or type(e).__name__}, "error"
            log.warning("автоторговля TradFi %s по «%s» (%s): %s", kind, sub["name"], ex, e)
            trade_error("auto_fail", e, user=sub["user_id"], tradfi=sub["id"], name=sub["name"], kind=kind, symbol=symbol, side=t["side"], target=ex)
        self.db.add_auto_log(sub["user_id"], None, kind, symbol, t["side"], status, {**details, **res, "exchange": ad.name, "target": ex, "config": f"TradFi · {sub['name']}"})
        return status, res

    # ---------- один проход ----------
    def step(self, sub, st, news, calc_price, coin, say, checkpoint=None):
        """Исполнения расчёта (news — позиции с новыми исполнениями) -> действия на биржах, затем входы по новым сигналам, затем сверка закрытых по расчёту позиций.
        say(text) — сообщение владельцу (в очередь Telegram); checkpoint() — сохранить состояние подписки (вызывается перед отправкой ордера)."""
        self.checkpoint = checkpoint or (lambda: None)
        trades = st.setdefault("trades", [])
        self.trades = trades
        by_id = {t["id"]: t for t in trades}
        for t in trades:
            for ex, rec in t["ex"].items():
                if rec["status"] == "opening":                        # прошлый проход оборвался посреди входа: ордер мог уйти, мог не уйти
                    self.resolve_opening(sub, t, ex, rec, coin, say)
        for item in news:
            t = by_id.get(item["position"]["id"])
            if t is not None:
                self.on_fills(sub, t, item, coin, say)
        for t in trades:
            for ex, rec in t["ex"].items():
                if rec["status"] == "pending":
                    self.try_open(sub, t, ex, rec, coin, say, calc_price)
                elif rec["status"] == "closing":
                    self.close(sub, t, ex, rec, rec.get("why", ""), coin, say)
                elif rec["status"] == "working":
                    self.poll(sub, t, ex, rec, coin, say)
        for t in trades:
            if t["closed_at"] is not None:
                self.verify(sub, t, coin, say)
        st["trades"] = [t for t in trades if any(r["status"] not in FINAL for r in t["ex"].values())][-50:]

    # ---------- вход ----------
    def _skip(self, sub, t, ex, rec, reason, coin, say, failed=False):
        rec["status"] = "failed" if failed else "skipped"
        rec["reason"] = reason
        symbol = rec.get("symbol") or t["instrument"]
        self.db.add_auto_log(sub["user_id"], None, "open", symbol, t["side"], "error" if failed else "skipped", {"note": reason, "target": ex, "config": f"TradFi · {sub['name']}"})
        trade_log("auto_skipped", "warn", user=sub["user_id"], tradfi=sub["id"], name=sub["name"], symbol=symbol, side=t["side"], reason=reason, target=ex)
        say(messages.auto_skipped(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), reason, failed))

    def try_open(self, sub, t, ex, rec, coin, say, calc_price):
        d = 1 if t["side"] == "long" else -1
        age = (self.clock() - t["time"]) / 60
        if t["closed_at"] is not None:
            return self._skip(sub, t, ex, rec, "по расчёту позиция уже закрыта", coin, say)
        if not sub["auto"][ex]["open"]:
            return self._skip(sub, t, ex, rec, "автоторговля на этой бирже выключена", coin, say)
        if age > max_age_min():
            return self._skip(sub, t, ex, rec, f"сигнал устарел ({age:.0f} мин, предел {max_age_min():g})" + (f"; причина задержки: {rec['last']}" if rec.get("last") else ""), coin, say)
        if calc_price and t["entry"] and not t.get("limit"):            # цена уже ушла к тейку 1 или к стопу: входить поздно (по расчётной цене рынка, она общая для всех бирж); лимитке цена вдали от уровня — норма
            moved = d * (calc_price / t["entry"] - 1) * 100
            if moved >= t["takes"][0]["pct"] or moved <= -t["stop_pct"]:
                return self._skip(sub, t, ex, rec, f"цена уже ушла на {moved:+.2f} % от входа расчёта — тейк или стоп почти рядом", coin, say)
        try:
            symbol = tickers.trade_symbol(t["instrument"], ex)
        except tickers.NoTicker as e:
            return self._skip(sub, t, ex, rec, str(e), coin, say)
        rec["symbol"] = symbol
        ad = self.adapter_for(sub["user_id"], ex)
        label = EXCHANGE_LABELS.get(ex, ex)
        pre = manage.preflight_open(ad, symbol, t["side"], False)
        just_closed = self.clock() - self.closed_at.get((sub["id"], ex), -1e9) < RECENT_CLOSE
        if just_closed and (pre.get("close_first") or "уже есть позиция" in (pre.get("skip") or "")):
            return self._later(sub, t, ex, rec, "закрытая только что позиция ещё видна на бирже", coin, say)         # разворот: сначала закрытие, потом вход — даём бирже обновить список позиций
        if pre.get("close_first"):
            return self._skip(sub, t, ex, rec, f"на бирже открыта встречная позиция по {tickers.label(t['instrument'], ex)} — вход пропущен (встречные позиции бот не закрывает)", coin, say)
        if pre.get("skip"):
            return self._later(sub, t, ex, rec, pre["skip"], coin, say) if pre.get("retry") else self._skip(sub, t, ex, rec, pre["skip"], coin, say)
        if t.get("limit") and ad.real:
            try:
                busy = self.entry_busy(t, ex, ad, symbol)
            except Exception as e:                                       # noqa: BLE001 — не удалось прочитать ордера: до ордера повторим на следующем проходе
                return self._later(sub, t, ex, rec, f"не удалось проверить ордера на бирже: {e}", coin, say)
            if busy:
                return self._skip(sub, t, ex, rec, busy, coin, say)
        acc = manage.account_quick(ad, sub["user_id"], ttl=0) if ad.real else None
        sz = self.size(t, rec["cfg"], ad, acc)
        if sz.get("skip"):
            return self._later(sub, t, ex, rec, sz["skip"], coin, say) if sz.get("retry") else self._skip(sub, t, ex, rec, sz["skip"], coin, say)
        if ad.real:                                                      # уровни — от цены ЭТОЙ биржи: у другой биржи цена и даже масштаб (SPY и SP500) свои
            try:
                ref = ad.last_price(symbol)
            except Exception as e:
                return self._later(sub, t, ex, rec, f"не удалось получить цену на бирже: {e}", coin, say)
            if not ref:
                return self._later(sub, t, ex, rec, "биржа не вернула цену контракта", coin, say)
            limit = max_basis_pct()
            if limit and calc_price and tickers.comparable(t["instrument"], ex):          # цена на бирже далеко от цены Hyperliquid (сдвиг экспирации, сбой фида, устаревшая свеча) — сигнал и уровни не про эту цену
                basis = (ref / calc_price - 1) * 100
                if abs(basis) > limit:
                    return self._later(sub, t, ex, rec, f"цена на {label} {ref:g} отличается от цены Hyperliquid {calc_price:g} на {basis:+.2f} % (допустимо {limit:g} %, порог — TRADFI_AUTO_MAX_BASIS_PCT)", coin, say)
        else:
            ref = t["entry"]                                             # симуляция: уровни от цены сигнала
        if t.get("limit"):
            return self.place_limit(sub, t, ex, rec, ad, symbol, ref, sz, coin, say, calc_price)
        stop = None if t["stop_pct"] >= t["liq_pct"] else ref * (1 - d * t["stop_pct"] / 100)
        takes = [(ref * (1 + d * x["pct"] / 100), x["share"] * 100) for x in t["takes"]]
        notional, margin, lev = sz["notional"], sz["margin"], sz["leverage"]
        rec["status"] = "opening"                                        # метка до ордера: если процесс упадёт посреди входа, при перезапуске вход заново не пробуется
        self.checkpoint()
        status, res = self._do(sub, t, "open", ex, ad, symbol, lambda: ad.open_market(symbol, t["side"], notional, lev, stop, takes),
                               {"signal_ts": t["time"], "notional": notional, "margin": margin, "leverage": lev, "size_note": sz["note"], "stop": stop, "takes": takes})
        if status == "error":
            rec["status"] = "failed"
            rec["reason"] = res.get("error")
            say(messages.auto_skipped(coin, sub["name"], label, str(res.get("error"))[:300], failed=True))
            return
        rec.update(status="open", dry=status == "dry_run", entry=res.get("price") or ref, amount=res.get("amount"), notional=res.get("notional") or notional, margin=res.get("margin") or margin,
                   leverage=res.get("leverage") or lev, stop=stop, takes=takes, opened=self.clock())
        real = None if status == "dry_run" else self.real_entry(ad, symbol, t["side"], ref)
        if real:                                                         # средняя цена из позиции на бирже: от неё безубыток (цена тикера перед ордером от исполнения отличается на проскальзывание)
            rec["entry_ref"], rec["entry"] = rec["entry"], real
        note = sz["note"] and f"Размер: {sz['note']}"
        if real and abs(real / rec["entry_ref"] - 1) >= 1e-4:
            note += f"\nИсполнено по {real:g} (цена перед ордером {rec['entry_ref']:g})."
        if res.get("leverage_clamped"):
            note += f"\nℹ️ Плечо {res['leverage_requested']:g}x на бирже недоступно — вход с плечом {res['leverage']:g}x и тем же объёмом."
        if res.get("warn"):                                              # биржа приняла вход, но часть защиты не поставлена (например тейк меньше минимального ордера)
            note = (note or "") + f"\n⚠️ {res['warn']}."
        say(messages.auto_opened(t, rec, coin, sub["name"], label, tickers.label(t["instrument"], ex), note))

    @staticmethod
    def real_entry(ad, symbol, side, ref=None):
        """Средняя цена входа из позиции на бирже; None — не удалось узнать (счёт не подключён, биржа не ответила, цена неправдоподобна)."""
        if not ad.real:
            return None
        base = symbol.split("/")[0]
        try:
            for p in ad.positions():
                price = p.get("entry")
                if (p.get("symbol") or "").split("/")[0] == base and p.get("side") == side and price:
                    price = float(price)
                    return price if price > 0 and (not ref or abs(price / ref - 1) < 0.05) else None
        except Exception as e:
            log.warning("автоторговля TradFi: цена входа из позиции %s не получена: %s", symbol, e)
        return None

    def resolve_opening(self, sub, t, ex, rec, coin, say):
        """Вход прервался на полпути (перезапуск сервера между решением и ответом биржи). Позиция на бирже есть — берём её под управление, но стоп и тейки могли не встать: просим проверить."""
        label = EXCHANGE_LABELS.get(ex, ex)
        ad = self.adapter_for(sub["user_id"], ex)
        base = (rec.get("symbol") or "").split("/")[0]
        try:
            pos = next((p for p in ad.positions() if (p.get("symbol") or "").split("/")[0] == base and p["side"] == t["side"]), None) if ad.real else None
        except Exception as e:
            pos = None
            log.warning("автоторговля TradFi: не удалось проверить позиции после обрыва входа (%s): %s", ex, e)
        if pos is None:
            rec["status"], rec["reason"] = "unknown", "вход прервался (перезапуск сервера), позиции на бирже нет"
            if t.get("limit"):
                say(messages.auto_alert(coin, sub["name"], label, "постановка лимитного входа прервалась из-за перезапуска сервера. Позиции на бирже не видно, а ордер мог встать — проверьте открытые ордера и снимите лишний; вход не повторяется."))
                return
            say(messages.auto_alert(coin, sub["name"], label, "вход прервался из-за перезапуска сервера. Позиции на бирже не видно — вход не повторяется; проверьте счёт."))
            return
        rec.update(status="open", entry=pos.get("entry") or t["entry"], amount=pos.get("size"), notional=pos.get("notional") or t["size"], margin=pos.get("margin") or t["margin"],
                   leverage=pos.get("leverage") or t["leverage"], adopted=True, opened=self.clock(), takes=[], stop=None)
        say(messages.auto_alert(coin, sub["name"], label, "вход прервался из-за перезапуска сервера, но позиция на бирже есть — я веду её дальше. Проверьте, что стоп и тейки встали!"))

    def entry_busy(self, t, ex, ad, symbol):
        """Лимитный вход не ставится, если по тикеру уже ждёт другой вход: два ордера сложились бы в одну позицию вдвое больше, а защита встала бы дважды (позиция по тикеру на бирже одна).
        Ждущий вход — другой сигнал этого же конфига или любой ордер на вход на бирже (другого конфига, ручной). -> причина пропуска или None; ошибка чтения ордеров — исключение."""
        for other in getattr(self, "trades", ()):
            r = other["ex"].get(ex)
            if other is not t and r and r["status"] in ("working", "opening", "open") and r.get("symbol") == symbol:
                return "по этому тикеру уже ждёт ордер или открыта позиция по другому сигналу этого конфига — повторный вход пропущен"
        base = symbol.split("/")[0]
        for o in ad.open_orders() or []:
            if (o.get("symbol") or "").split("/")[0] == base and not o.get("reduce_only") and not o.get("trigger"):
                return f"на бирже уже стоит ордер на вход по {base} ({o.get('side')}, цена {o.get('price')}) — повторный вход пропущен"
        return None

    def _later(self, sub, t, ex, rec, reason, coin, say):
        """Временное препятствие до ордера (биржа не ответила, не удалось узнать капитал): повторим на следующем проходе, пока сигнал свеж."""
        rec["tries"] += 1
        rec["last"] = reason
        rec["status"] = "pending"
        if rec["tries"] >= OPEN_TRIES:
            self._skip(sub, t, ex, rec, f"{reason} (попыток: {rec['tries']})", coin, say)

    @staticmethod
    def size(t, cfg, ad, acc):
        """Объём и маржа входа на бирже: доля (trade_pct конфига или своя для биржи) от депозита конфига либо от капитала счёта, умноженная на плечо (не выше максимума инструмента)."""
        pct = cfg.get("trade_pct") or t["share"]
        lev = min(cfg.get("leverage") or t["leverage"], t.get("max_leverage") or 1e9)
        if cfg["base"] == "account" and ad.real:
            eq = (acc or {}).get("equity")
            if not eq or eq <= 0:
                return {"skip": "размер от капитала счёта: не удалось получить капитал на бирже", "retry": True}
            margin, note = eq * pct / 100, f"{pct:g} % от капитала счёта {eq:,.2f} $".replace(",", " ")
        else:
            base = t["margin"] / (t["share"] / 100) if t["share"] else 0.0           # баланс расчёта, от которого получилась маржа сигнала
            margin, note = base * pct / 100, f"{pct:g} % от депозита конфига"
        if margin <= 0:
            return {"skip": "объём входа равен нулю (проверьте депозит и долю)"}
        free = (acc or {}).get("free") if ad.real else None
        if free is not None and margin > free * 0.98 + 1e-9:
            return {"skip": f"не хватает свободной маржи: нужно {margin:,.2f} $, свободно {free:,.2f} $".replace(",", " "), "retry": True}
        return {"notional": margin * lev, "margin": margin, "leverage": lev, "note": note}

    # ---------- исполнения расчёта ----------
    def on_fills(self, sub, t, item, coin, say):
        fills = item["fills"]
        order = item.get("order") or {}
        if order.get("state") in ("expired", "cancelled"):            # расчёт: лимитка не исполнилась за срок / снята обратным сигналом — позиции по сигналу не будет
            t["closed_at"] = t["closed_at"] or self.clock()
            why = "по расчёту ордер не исполнился за срок" if order["state"] == "expired" else "по расчёту ордер снят: пришёл обратный сигнал"
            for ex, rec in t["ex"].items():
                if rec["status"] == "working":
                    self.drop_order(sub, t, ex, rec, why, coin, say)
                elif rec["status"] == "pending":
                    self._skip(sub, t, ex, rec, why, coin, say)
            return
        if item["closed"]:
            t["closed_at"] = t["closed_at"] or self.clock()
        for ex, rec in t["ex"].items():
            if rec["status"] == "pending" and item["closed"]:
                self._skip(sub, t, ex, rec, "по расчёту позиция уже закрыта до входа на бирже", coin, say)
            if rec["status"] == "working":
                if item["closed"]:
                    self.drop_order(sub, t, ex, rec, "по расчёту позиция уже закрыта, а ордер ещё не исполнился", coin, say)
                elif rec.get("dry") and order.get("state") == "filled":
                    self.sim_fill(sub, t, ex, rec, order["price"], coin, say)          # симуляция: исполнение берётся из расчёта
            if rec["status"] != "open":
                continue
            why = next((f["reason"] for f in fills if f["reason"] in ("reverse", "weekend")), None)
            if why:
                rec["status"], rec["why"] = "closing", {"reverse": "обратный сигнал", "weekend": "перед выходными"}[why]
                self.close(sub, t, ex, rec, rec["why"], coin, say)
            elif t["breakeven"] and not rec.get("be") and any(f["reason"] == "take" and f["take"] == 1 for f in fills):
                self.breakeven(sub, t, ex, rec, coin, say)

    # ---------- вход лимиткой ----------
    def place_limit(self, sub, t, ex, rec, ad, symbol, ref, sz, coin, say, calc_price):
        """Вместо входа по рынку: лимитный ордер на уровне расчёта (в масштабе цены этой биржи); «по ходу цены» — ордера нет, бот ждёт цену. Стоп и тейки — после исполнения."""
        d = 1 if t["side"] == "long" else -1
        lim, label = t["limit"], EXCHANGE_LABELS.get(ex, ex)
        scale = ref / calc_price if (ad.real and ref and calc_price) else 1.0            # уровень расчёта — в ценах Hyperliquid; у другой биржи цена (и масштаб, SPY и SP500) своя
        level = lim["level"] * scale
        notional, margin, lev = sz["notional"], sz["margin"], sz["leverage"]
        stop = None if t["stop_pct"] >= t["liq_pct"] else level * (1 - d * t["stop_pct"] / 100)
        takes = [(level * (1 + d * x["pct"] / 100), x["share"] * 100) for x in t["takes"]]
        rec.update(mode=lim["dir"], level=level, expires=lim["until"], notional=notional, margin=margin, leverage=lev, stop=stop, takes=takes, order_id=None, dry=not ad.real, placed=self.clock())
        details = {"signal_ts": t["time"], "notional": notional, "margin": margin, "leverage": lev, "size_note": sz["note"], "level": level, "ref": ref, "mode": lim["dir"], "pct": lim["pct"], "ttl_h": lim["ttl"]}
        note = sz["note"] and f"Размер: {sz['note']}"
        if lim["dir"] == "pullback":
            rec["status"] = "opening"                                    # метка до ордера: если процесс упадёт посреди постановки, при перезапуске ордер заново не ставится
            self.checkpoint()
            status, res = self._do(sub, t, "limit_entry", ex, ad, symbol, lambda: ad.place_limit_entry(symbol, t["side"], notional, level, lev), details)
            if status == "error":
                rec["status"], rec["reason"] = "failed", res.get("error")
                say(messages.auto_skipped(coin, sub["name"], label, str(res.get("error"))[:300], failed=True))
                return
            rec.update(status="working", dry=status == "dry_run", order_id=res.get("order_id"), amount=res.get("amount"), notional=res.get("notional") or notional)
            if res.get("leverage_clamped"):
                note += f"\nℹ️ Плечо {res['leverage_requested']:g}x на бирже недоступно — вход с плечом {res['leverage']:g}x и тем же объёмом."
        else:
            trade_log("auto_decision", user=sub["user_id"], tradfi=sub["id"], name=sub["name"], kind="limit_wait", symbol=symbol, side=t["side"], exchange=ad.name, target=ex, **details)
            rec["status"] = "working"
        say(messages.auto_limit_placed(t, rec, coin, sub["name"], label, tickers.label(t["instrument"], ex), note))

    def poll(self, sub, t, ex, rec, coin, say):
        """Лимитный вход ждёт исполнения: ордер на бирже исполнился / живёт слишком долго / пропал; «по ходу цены» — цена дошла до уровня. Выключили автоторговлю — ордер снимается."""
        ad = self.adapter_for(sub["user_id"], ex)
        d = 1 if t["side"] == "long" else -1
        if not sub["auto"][ex]["open"]:
            return self.drop_order(sub, t, ex, rec, "автоторговля на этой бирже выключена", coin, say)
        if self.clock() >= rec["expires"]:
            return self.drop_order(sub, t, ex, rec, f"не исполнилась за срок жизни ордера ({t['limit']['ttl']:g} ч)", coin, say)
        if rec.get("dry"):
            return                                                       # симуляция: исполнение и отмену по расчёту приносят исполнения расчёта (on_fills)
        if rec.get("order_id"):
            try:
                state = ad.order_state(rec["order_id"], rec["symbol"])
            except Exception as e:
                log.warning("автоторговля TradFi: состояние ордера %s (%s): %s", rec["order_id"], ex, e)
                return
            status = state.get("status")
            if status == "filled":
                return self.limit_filled(sub, t, ex, rec, ad, coin, say)
            if status == "open":
                return
            try:                                                         # ордера на бирже нет: исполнился (статус не отдан) или снят снаружи — решает позиция
                base = rec["symbol"].split("/")[0]
                held = any((p.get("symbol") or "").split("/")[0] == base and p["side"] == t["side"] for p in ad.positions())
            except Exception as e:
                log.warning("автоторговля TradFi: позиции после пропажи ордера (%s): %s", ex, e)
                return
            if held:
                return self.limit_filled(sub, t, ex, rec, ad, coin, say)
            rec["status"], rec["reason"] = "skipped", "ордера на бирже больше нет, позиции нет — вход не состоялся"
            self.db.add_auto_log(sub["user_id"], None, "cancel_entry", rec["symbol"], t["side"], "info", {"note": rec["reason"], "order_id": rec["order_id"], "target": ex, "config": f"TradFi · {sub['name']}"})
            say(messages.auto_limit_dropped(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), rec["reason"], rec.get("level")))
            return
        try:
            price = ad.last_price(rec["symbol"])
        except Exception as e:
            log.warning("автоторговля TradFi: цена для входа по ходу (%s): %s", ex, e)
            return
        if price and ((price >= rec["level"]) if d == 1 else (price <= rec["level"])):
            self.enter_on_trigger(sub, t, ex, rec, ad, price, coin, say)

    def enter_on_trigger(self, sub, t, ex, rec, ad, price, coin, say):
        """Вход «по ходу цены»: цена дошла до уровня — вход по рынку, стоп и тейки от цены входа."""
        d = 1 if t["side"] == "long" else -1
        label, symbol = EXCHANGE_LABELS.get(ex, ex), rec["symbol"]
        pre = manage.preflight_open(ad, symbol, t["side"], False)
        if pre.get("close_first") or pre.get("skip"):
            rec["status"], rec["reason"] = "skipped", pre.get("skip") or "на бирже открыта встречная позиция"
            return say(messages.auto_skipped(coin, sub["name"], label, f"цена дошла до уровня, но {rec['reason']}", False))
        stop = None if t["stop_pct"] >= t["liq_pct"] else price * (1 - d * t["stop_pct"] / 100)
        takes = [(price * (1 + d * x["pct"] / 100), x["share"] * 100) for x in t["takes"]]
        rec["status"] = "opening"
        self.checkpoint()
        status, res = self._do(sub, t, "open", ex, ad, symbol, lambda: ad.open_market(symbol, t["side"], rec["notional"], rec["leverage"], stop, takes),
                               {"signal_ts": t["time"], "notional": rec["notional"], "margin": rec["margin"], "leverage": rec["leverage"], "level": rec["level"], "mode": "breakout", "stop": stop, "takes": takes})
        if status == "error":
            rec["status"], rec["reason"] = "failed", res.get("error")
            return say(messages.auto_skipped(coin, sub["name"], label, str(res.get("error"))[:300], failed=True))
        rec.update(status="open", entry=res.get("price") or price, amount=res.get("amount"), notional=res.get("notional") or rec["notional"], margin=res.get("margin") or rec["margin"],
                   leverage=res.get("leverage") or rec["leverage"], stop=stop, takes=takes, opened=self.clock())
        real = self.real_entry(ad, symbol, t["side"], price)
        if real:
            rec["entry_ref"], rec["entry"] = rec["entry"], real
        note = f"Цена дошла до уровня {rec['level']:g}: вход по рынку." + (f"\n⚠️ {res['warn']}." if res.get("warn") else "")
        say(messages.auto_limit_filled(t, rec, coin, sub["name"], label, tickers.label(t["instrument"], ex), note))

    def limit_filled(self, sub, t, ex, rec, ad, coin, say, partial=False):
        """Лимитка исполнилась: берём реальную позицию с биржи и ставим стоп и тейки от цены исполнения (так же, как в расчёте)."""
        d = 1 if t["side"] == "long" else -1
        label, symbol = EXCHANGE_LABELS.get(ex, ex), rec["symbol"]
        base = symbol.split("/")[0]
        try:
            pos = next((p for p in ad.positions() if (p.get("symbol") or "").split("/")[0] == base and p["side"] == t["side"]), None)
        except Exception as e:
            log.warning("автоторговля TradFi: позиция после исполнения лимитки (%s): %s", ex, e)
            return                                                       # повторим на следующем проходе: ордер уже исполнен, защита ещё не стоит
        if pos is None:
            rec["status"], rec["reason"] = "unknown", "лимитка исполнена, но открытой позиции на бирже нет"
            return say(messages.auto_alert(coin, sub["name"], label, "лимитка исполнилась, но открытой позиции на бирже нет (уже закрыта?) — стоп и тейки не ставлю. Проверьте счёт."))
        entry = float(pos.get("entry") or rec["level"])
        size = pos.get("size")
        stop = None if t["stop_pct"] >= t["liq_pct"] else entry * (1 - d * t["stop_pct"] / 100)
        takes = [(entry * (1 + d * x["pct"] / 100), x["share"] * 100) for x in t["takes"]]
        status, res = self._do(sub, t, "protect", ex, ad, symbol, lambda: ad.protect(symbol, t["side"], size, stop, takes), {"signal_ts": t["time"], "entry": entry, "size": size, "partial": partial, "stop": stop, "takes": takes})
        if status == "error":
            rec["protect_tries"] = rec.get("protect_tries", 0) + 1                # ордер исполнен, статус «working» остаётся: на следующем проходе защиту поставим снова
            err = str(res.get("error"))[:300]
            if rec["protect_tries"] < PROTECT_TRIES:
                if rec["protect_tries"] == 1:
                    say(messages.auto_alert(coin, sub["name"], label, f"лимитка исполнена по {entry:g}, но стоп и тейки пока НЕ встали: {err}. Повторю на следующей проверке — проверьте позицию на бирже!"))
                return
            rec["status"], rec["reason"] = "failed", res.get("error")
            return say(messages.auto_alert(coin, sub["name"], label, f"лимитка исполнена по {entry:g}, но стоп и тейки НЕ встали за {rec['protect_tries']} попыт.: {err}. Позиция на бирже БЕЗ защиты — поставьте стоп вручную!"))
        rec.update(status="open", entry=entry, entry_ref=rec["level"], amount=size, notional=pos.get("notional") or (size or 0) * entry, margin=pos.get("margin") or rec["margin"],
                   leverage=pos.get("leverage") or rec["leverage"], stop=stop, takes=takes, opened=self.clock())
        note = ("Исполнено частично, остаток ордера снят." if partial else "") + (f"\n⚠️ {res['warn']}." if res.get("warn") else "")
        say(messages.auto_limit_filled(t, rec, coin, sub["name"], label, tickers.label(t["instrument"], ex), note.strip()))

    def sim_fill(self, sub, t, ex, rec, price, coin, say):
        """Симуляция: по расчёту лимитка исполнилась — «позиция» открыта, стоп и тейки от цены исполнения."""
        d = 1 if t["side"] == "long" else -1
        rec.update(status="open", entry=price, entry_ref=rec["level"], opened=self.clock(),
                   stop=None if t["stop_pct"] >= t["liq_pct"] else price * (1 - d * t["stop_pct"] / 100), takes=[(price * (1 + d * x["pct"] / 100), x["share"] * 100) for x in t["takes"]])
        self.db.add_auto_log(sub["user_id"], None, "limit_fill", rec["symbol"], t["side"], "dry_run", {"entry": price, "target": ex, "config": f"TradFi · {sub['name']}"})
        say(messages.auto_limit_filled(t, rec, coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), tickers.label(t["instrument"], ex)))

    def drop_order(self, sub, t, ex, rec, reason, coin, say):
        """Снимает ждущий лимитный вход (на бирже — отменой ордера). Успел исполниться (хотя бы частично) — позиция берётся под защиту. Не отменился — повторим на следующем проходе."""
        ad = self.adapter_for(sub["user_id"], ex)
        label = EXCHANGE_LABELS.get(ex, ex)
        if rec.get("order_id") and not rec.get("dry"):
            filled = 0.0
            try:
                state = ad.order_state(rec["order_id"], rec["symbol"]) or {}
                if state.get("status") == "open":                         # уже исполненный (или снятый снаружи) ордер не отменяем: биржа ответила бы ошибкой
                    ad.cancel_order_id(rec["order_id"], rec["symbol"])
                    state = ad.order_state(rec["order_id"], rec["symbol"]) or {}
                filled = float(state.get("filled") or 0)
            except Exception as e:
                rec["cancel_tries"] = rec.get("cancel_tries", 0) + 1
                log.warning("автоторговля TradFi: отмена ордера %s (%s): %s", rec["order_id"], ex, e)
                trade_error("auto_fail", e, user=sub["user_id"], tradfi=sub["id"], name=sub["name"], kind="cancel_entry", symbol=rec["symbol"], side=t["side"], target=ex)
                if not rec.get("warned"):
                    rec["warned"] = True
                    say(messages.auto_alert(coin, sub["name"], label, f"нужно снять лимитный ордер ({reason}), а снять не удалось: {str(e)[:250]}. Повторю на следующей проверке — проверьте ордера на бирже!"))
                if rec["cancel_tries"] >= CLOSE_TRIES:
                    rec["status"] = "unknown"
                    say(messages.auto_alert(coin, sub["name"], label, "лимитный ордер так и не удалось снять — снимите его на бирже вручную."))
                return
            if filled > 0:
                return self.limit_filled(sub, t, ex, rec, ad, coin, say, partial=True)
        rec["status"], rec["reason"] = "skipped", reason
        self.db.add_auto_log(sub["user_id"], None, "cancel_entry", rec.get("symbol") or t["instrument"], t["side"], "sent", {"reason": reason, "order_id": rec.get("order_id"), "level": rec.get("level"), "target": ex, "config": f"TradFi · {sub['name']}"})
        trade_log("auto_skipped", "warn", user=sub["user_id"], tradfi=sub["id"], name=sub["name"], symbol=rec.get("symbol"), side=t["side"], reason=reason, target=ex)
        say(messages.auto_limit_dropped(coin, sub["name"], label, reason, rec.get("level"), sim=bool(rec.get("dry"))))

    def breakeven(self, sub, t, ex, rec, coin, say):
        ad = self.adapter_for(sub["user_id"], ex)
        price = self.real_entry(ad, rec["symbol"], t["side"], rec["entry"]) or rec["entry"]            # безубыток — на среднюю цену входа из позиции на бирже, как она там записана сейчас
        status, res = self._do(sub, t, "move_stop", ex, ad, rec["symbol"], lambda: ad.set_stop(rec["symbol"], t["side"], price), {"to": "безубыток", "price": price})
        if status == "error":
            say(messages.auto_alert(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), f"не удалось перенести стоп в безубыток: {str(res.get('error'))[:250]}. Проверьте стоп на бирже!"))
            return
        rec["be"] = True
        if status != "skipped":
            say(messages.auto_moved(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), price, sim=status == "dry_run"))

    def close(self, sub, t, ex, rec, why, coin, say):
        """Закрытие позиции по рынку; не вышло — повторяется на каждом проходе (позицию без присмотра оставлять нельзя), тревога один раз."""
        ad = self.adapter_for(sub["user_id"], ex)
        status, res = self._do(sub, t, "close", ex, ad, rec["symbol"], lambda: ad.close_market(rec["symbol"], t["side"], 1.0), {"reason": why})
        label = EXCHANGE_LABELS.get(ex, ex)
        if status == "error":
            rec["tries"] += 1
            if not rec.get("warned"):
                rec["warned"] = True
                say(messages.auto_alert(coin, sub["name"], label, f"позицию нужно закрыть ({why}), а закрыть не удалось: {str(res.get('error'))[:250]}. Повторю на следующей проверке — проверьте позицию на бирже!"))
            if rec["tries"] >= CLOSE_TRIES:
                rec["status"] = "unknown"
                say(messages.auto_alert(coin, sub["name"], label, "закрыть позицию так и не удалось — закройте её на бирже вручную."))
            return
        rec["status"] = "closed"
        self.closed_at[(sub["id"], ex)] = self.clock()
        try:
            ad.clear_orders(rec["symbol"], t["side"])
        except Exception as e:
            log.warning("автоторговля TradFi: ордера после закрытия %s не сняты: %s", rec["symbol"], e)
        if status != "skipped":
            say(messages.auto_closed(coin, sub["name"], label, why, sim=status == "dry_run"))

    def verify(self, sub, t, coin, say):
        """Расчёт закрыл позицию: на бирже её тоже не должно остаться. Подождали, пока биржа закроет сама (тейк / стоп) — иначе закрываем по рынку."""
        waited = self.clock() - t["closed_at"]
        for ex, rec in t["ex"].items():
            if rec["status"] != "open":
                continue
            if waited > GIVE_UP:
                rec["status"] = "unknown"
                say(messages.auto_alert(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), "расчёт закрыл позицию давно, а подтвердить закрытие на бирже не удалось — проверьте счёт."))
                continue
            if waited < VERIFY_GRACE:
                continue
            ad = self.adapter_for(sub["user_id"], ex)
            try:
                base = rec["symbol"].split("/")[0]
                present = (not ad.real) or any((p.get("symbol") or "").split("/")[0] == base and p["side"] == t["side"] for p in ad.positions())
            except Exception as e:
                log.warning("автоторговля TradFi: сверка позиций %s: %s", ex, e)
                continue
            if present and (ad.real or rec.get("dry")):
                rec["status"], rec["why"] = "closing", "расчёт закрыл позицию (тейк / стоп), а на бирже она осталась"
                self.close(sub, t, ex, rec, rec["why"], coin, say)
            else:
                rec["status"] = "closed"
                try:
                    ad.clear_orders(rec["symbol"], t["side"])
                except Exception as e:
                    log.warning("автоторговля TradFi: ордера после закрытия %s не сняты: %s", rec["symbol"], e)
