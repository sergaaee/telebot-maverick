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
уровня, и входит по рынку. Без подключённого счёта (симуляция) исполнение берётся из расчёта.

Несколько позиций по одному тикеру («Позиций по тикеру» в настройках автоторговли, по умолчанию 1 — как описано выше): позиция по тикеру на бирже одна (нетто), но каждый новый сигнал
конфига может открыть СВОЮ позицию. У каждой — свой объём (сколько реально куплено именно этим входом), свои ордера стопа и тейков (на этот объём, их id запоминаются) и свой остаток
(объём минус исполнившиеся тейки). Бот трогает только своё: стоп переносится заменой собственного ордера, закрытие — по рынку (reduce-only) на остаток этой позиции и снятием её ордеров
по id; чужие позиции, ордера и ручные сделки по тикеру не задеваются. Пока по тикеру есть позиция в ту же сторону, не принадлежащая этому режиму (ручная, другого конфига, открытая до
включения режима), новая не открывается; встречная позиция по-прежнему пропускает вход. Работает для входа по рынку и «по ходу цены»; лимитный вход «на откат» остаётся по одной позиции."""
import logging
import os
import time

from .. import manage
from ..timing import timings
from ..tradelog import trade_error, trade_log
from ..trading import EXCHANGE_LABELS, ExchangeAdapter
from . import messages, tickers

log = logging.getLogger("tradfi.auto")
VERIFY_GRACE = 300          # сек после закрытия по расчёту: столько ждём, что биржа закроет позицию сама (тейк / стоп), потом закрываем по рынку
GIVE_UP = 3600              # сек: дольше подтверждения закрытия не ждём — предупреждаем, что нужно проверить счёт
CLOSE_TRIES = 12            # попыток закрыть позицию (раз в проход) до тревоги
RECENT_CLOSE = 120          # сек: столько после закрытия позиции ботом список позиций на бирже считается мог отстать — встречный вход ждёт, а не отменяется
FOREIGN_TOL = 1.02          # размер позиции на бирже больше объёма этой сделки более чем на 2 % — рядом есть чужой размер (ручная сделка, другой конфиг)
OPEN_TRIES = 6              # попыток войти, пока не получилось сверить позиции / узнать капитал (до ордера)
PROTECT_TRIES = 4           # попыток поставить стоп и тейки после исполнения лимитки (раз в проход), потом тревога: позиция на бирже без защиты
GONE_WAIT = 180             # секунд: лимитки нет среди активных, а позиции ещё не видно — столько ждём, прежде чем делать выводы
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


def stack_cap():
    """Наибольшее число позиций конфига по одному тикеру на бирже, которое можно задать (TRADFI_AUTO_MAX_STACK, по умолчанию 10)."""
    try:
        return min(100, max(1, int(float(os.getenv("TRADFI_AUTO_MAX_STACK") or 10))))
    except ValueError:
        return 10


def enabled():
    """Общий выключатель автоторговли TradFi (TRADFI_AUTOTRADE=false — ни одного ордера)."""
    return os.getenv("TRADFI_AUTOTRADE", "true").strip().lower() not in ("0", "false", "off", "no")


class AutoTrader:
    def __init__(self, db, adapter_for, clock=time.time):
        self.db, self.adapter_for, self.clock = db, adapter_for, clock
        self.checkpoint = lambda: None          # уведомитель подставляет сохранение состояния подписки: оно нужно ДО ордера
        self.closed_at = {}                     # (конфиг, биржа) -> когда бот только что закрыл там позицию: список позиций на бирже может отставать на секунды
        self.trades = []                        # сделки обрабатываемой подписки (для проверки «по тикеру уже ждёт другой вход»)
        self._live = {}                         # (биржа, тикер) -> id ордеров, стоящих на бирже (читается один раз за проход)

    # ---------- создание ----------
    def new_trade(self, sub, position, signal, max_leverage, calc_price):
        """Сделка автоторговли по новой позиции: по одной записи на каждую биржу, где включено «открывать». None — автоторговля у конфига выключена."""
        on = {ex: a for ex, a in sub["auto"].items() if a["open"]}
        if not on or not enabled():
            return None
        return {"id": position["id"], "instrument": sub["instrument"], "name": sub["name"], "side": "long" if position["side"] == 1 else "short", "time": position["time"],
                "entry": position["entry"], "stop_pct": position["stop_pct"], "liq_pct": position["liquidation_pct"], "takes": position["takes"], "breakeven": position["breakeven"],
                "margin": position["margin"], "size": position["size"], "share": signal["share"], "leverage": signal["leverage"], "max_leverage": max_leverage,
                "calc_price": calc_price, "closed_at": None, "limit": position.get("limit"), "reverse": bool(position.get("reverse")),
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
        self._live = {}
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
                    with timings.measure("auto.open", exchange=ex):
                        self.try_open(sub, t, ex, rec, coin, say, calc_price)
                elif rec["status"] == "closing":
                    with timings.measure("auto.close", exchange=ex):
                        self.close(sub, t, ex, rec, rec.get("why", ""), coin, say)
                elif rec["status"] == "working":
                    with timings.measure("auto.poll", exchange=ex):
                        self.poll(sub, t, ex, rec, coin, say)
                elif rec["status"] == "open" and rec.get("own"):
                    with timings.measure("auto.sync", exchange=ex):             # чтение позиции и ордеров на бирже, довыставление защиты
                        self.stack_sync(sub, t, ex, rec, coin, say)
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
        stack = self.stack_for(sub, t, ex, ad)                           # сколько позиций по тикеру можно держать (1 — одна, как раньше)
        own_mode = self.own_mode(sub, t, ex, ad)                         # вход ведётся «своей» позицией: свой объём, свои ордера и закрытие
        foreign_ok = own_mode and self.foreign_ok(sub, ex)               # галочка «игнорировать чужие позиции»: рядом с позицией, которую бот не вёл, в ту же сторону входим
        pre = self.stack_check(t, ex, rec, ad, symbol, stack, foreign_ok) if own_mode else manage.preflight_open(ad, symbol, t["side"], False)
        just_closed = self.clock() - self.closed_at.get((sub["id"], ex), -1e9) < RECENT_CLOSE
        if just_closed and (pre.get("close_first") or pre.get("foreign") or "уже есть позиция" in (pre.get("skip") or "")):
            return self._later(sub, t, ex, rec, "закрытая только что позиция ещё видна на бирже", coin, say)         # разворот: сначала закрытие, потом вход — даём бирже обновить список позиций
        if pre.get("close_first") and self.closing_opposite(t, ex, symbol):
            return self._later(sub, t, ex, rec, "позиция в обратную сторону ещё закрывается", coin, say)            # разворот: закрытие прежней позиции этого конфига не прошло / не завершено — вход ждёт его, а не отменяется
        if pre.get("close_first"):
            return self._skip(sub, t, ex, rec, f"на бирже открыта встречная позиция по {tickers.label(t['instrument'], ex)} — вход пропущен (встречные позиции бот не закрывает: ни чужие, ни свои из другого конфига)", coin, say)
        if pre.get("skip"):
            hint = " Несколько позиций по тикеру работают при входе по рынку и «по ходу цены»; лимитный вход «на откат» — по одной." if (
                stack == 1 and self.stack_limit(sub, ex) > 1 and (t.get("limit") or {}).get("dir") == "pullback" and "уже есть позиция" in pre["skip"]) else ""
            if not hint and not foreign_ok and (pre.get("foreign") or (not own_mode and "уже есть позиция" in pre["skip"])) and self.foreign_possible(t, ad):
                hint = ". Чтобы бот входил и рядом с позицией, которую он не вёл, включите у этой биржи галочку «игнор. чужих поз.» в настройках автоторговли."
            return self._later(sub, t, ex, rec, pre["skip"], coin, say) if pre.get("retry") else self._skip(sub, t, ex, rec, pre["skip"] + hint, coin, say)
        if t.get("limit") and ad.real and not own_mode:
            try:
                busy = self.entry_busy(t, ex, ad, symbol)
            except Exception as e:                                       # noqa: BLE001 — не удалось прочитать ордера: до ордера повторим на следующем проходе
                return self._later(sub, t, ex, rec, f"не удалось проверить ордера на бирже: {e}", coin, say)
            if busy:
                return self._skip(sub, t, ex, rec, busy, coin, say)
        if ad.real:                                                      # лимит биржи на число ордеров (RISEx: не больше N тейков на рынок) — до ордера, чтобы позиция не открылась без защиты
            try:
                over = ad.takes_cap(symbol, len(t["takes"]))
            except Exception as e:                                       # noqa: BLE001 — не удалось прочитать ордера: до ордера повторим на следующем проходе
                return self._later(sub, t, ex, rec, f"не удалось проверить число TP-ордеров на бирже: {e}", coin, say)
            if over:
                return self._skip(sub, t, ex, rec, over, coin, say)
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
        if own_mode:
            rec["stack"] = stack
        rec["status"] = "opening"                                        # метка до ордера: если процесс упадёт посреди входа, при перезапуске вход заново не пробуется
        self.checkpoint()
        opener = ad.open_own if own_mode else ad.open_market             # open_own: стоп и тейки на объём ЭТОГО входа, а не на всю позицию по тикеру
        status, res = self._do(sub, t, "open", ex, ad, symbol, lambda: opener(symbol, t["side"], notional, lev, stop, takes),
                               {"signal_ts": t["time"], "notional": notional, "margin": margin, "leverage": lev, "size_note": sz["note"], "stop": stop, "takes": takes, **({"stack": stack} if own_mode else {})})
        if status == "error":
            rec["status"] = "failed"
            rec["reason"] = res.get("error")
            say(messages.auto_skipped(coin, sub["name"], label, str(res.get("error"))[:300], failed=True))
            return
        rec.update(status="open", dry=status == "dry_run", entry=res.get("price") or ref, amount=res.get("amount"), notional=res.get("notional") or notional, margin=res.get("margin") or margin,
                   leverage=res.get("leverage") or lev, stop=stop, takes=takes, opened=self.clock())
        note = sz["note"] and f"Размер: {sz['note']}"
        if own_mode and status != "dry_run":
            ok, real = self.stack_opened(sub, t, ex, rec, ad, symbol, res, pre.get("pos"), coin, say)
            if not ok:
                return                                                   # объём входа неизвестен — позиция в учёт не взята (сообщение уже ушло)
            note += self.stack_note(rec, ex, symbol, stack, pre.get("pos") if foreign_ok else None)
        else:
            real = None if status == "dry_run" else self.real_entry(ad, symbol, t["side"], ref)
            if real:                                                     # средняя цена из позиции на бирже: от неё безубыток (цена тикера перед ордером от исполнения отличается на проскальзывание)
                rec["entry_ref"], rec["entry"] = rec["entry"], real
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
        if rec.get("stack"):                                             # несколько позиций по тикеру: сколько из того, что на бирже, куплено этим входом, неизвестно — чужое не присваиваем
            rec["status"], rec["reason"] = "unknown", "вход прервался (перезапуск сервера): объём этой позиции неизвестен, а по тикеру может быть несколько позиций"
            say(messages.auto_alert(coin, sub["name"], label, "вход прервался из-за перезапуска сервера. Режим нескольких позиций по тикеру не может определить, сколько на бирже куплено этим входом, поэтому "
                                                               "я не веду эту позицию и не повторяю вход: проверьте счёт — если вход прошёл, стоп и тейки могли не встать."))
            return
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

    # ---------- несколько позиций по одному тикеру ----------
    @staticmethod
    def stack_limit(sub, ex):
        """Сколько позиций по тикеру разрешено настройкой конфига на бирже (1 — одна, как раньше); не больше TRADFI_AUTO_MAX_STACK."""
        try:
            return max(1, min(int(sub["auto"][ex].get("stack") or 1), stack_cap()))
        except (KeyError, TypeError, ValueError):
            return 1

    @staticmethod
    def foreign_ok(sub, ex):
        """Галочка «игнорировать чужие позиции» (foreign) у конфига на бирже: входить и рядом с позицией по тикеру, которую бот не вёл (ручная сделка, другой конфиг, позиция до включения режима)."""
        try:
            return bool(sub["auto"][ex].get("foreign"))
        except (KeyError, TypeError, AttributeError):
            return False

    @staticmethod
    def foreign_possible(t, ad):
        """Можно ли для этого входа вести «свою» позицию (тогда галочка «игнорировать чужие позиции» применима): настоящий счёт биржи, которая умеет вести ордера каждой позиции отдельно, и не лимитка «на откат»."""
        return bool(ad.real and getattr(ad, "stackable", False) and (t.get("limit") or {}).get("dir") != "pullback")

    def own_mode(self, sub, t, ex, ad):
        """Ведём ли вход как «свою» позицию (свой объём, свои стоп и тейки, закрытие только своего): когда можно держать больше одной позиции по тикеру или включена галочка «игнорировать чужие
        позиции». Иначе — одна позиция по тикеру, как раньше."""
        return self.foreign_possible(t, ad) and (self.stack_limit(sub, ex) > 1 or self.foreign_ok(sub, ex))

    def stack_for(self, sub, t, ex, ad):
        """Сколько позиций по тикеру ведём для этой сделки: больше одной — только на настоящем счёте биржи, которая умеет вести ордера каждой позиции отдельно, и не для лимитки «на откат»
        (её исполнение и объём бот по ордеру биржи не определяет). 1 — одна позиция, как раньше."""
        return self.stack_limit(sub, ex) if self.foreign_possible(t, ad) else 1

    def closing_opposite(self, t, ex, symbol):
        """Есть ли у этого конфига на бирже позиция в обратную сторону, которую бот ещё закрывает: закрытие не прошло / повторяется, либо расчёт её уже закрыл (стоп, тейк, разворот), а биржа ещё держит.
        Вход в новую сторону при этом ждёт, а не отменяется как «встречная позиция»: после закрытия встречной позиции не будет."""
        for o in self.trades:
            r = o["ex"].get(ex)
            if o is t or r is None or o["side"] == t["side"] or r.get("symbol") != symbol:
                continue
            if r["status"] == "closing" or (r["status"] == "open" and (o["closed_at"] is not None or t.get("reverse"))):
                return True
        return False

    def stack_mine(self, ex, rec, symbol):
        """Позиции этого режима по тикеру на бирже (кроме rec): открытые и закрывающиеся."""
        return [r for other in self.trades for r in [other["ex"].get(ex)]
                if r is not None and r is not rec and r.get("symbol") == symbol and r["status"] in ("open", "closing", "opening") and (r.get("own") or r.get("stack"))]

    def stack_check(self, t, ex, rec, ad, symbol, n, foreign_ok=False):
        """Сверка с биржей перед входом своей позиции (несколько позиций по тикеру или галочка «игнорировать чужие позиции»). -> {"pos": позиция по тикеру до входа или None} (можно),
        {"skip", "retry", "foreign"} или {"close_first"}. foreign_ok — позиция, которую бот не вёл, в ту же сторону не мешает; встречная — по-прежнему мешает (на бирже она одна, нетто)."""
        try:
            positions = ad.positions()
        except Exception as e:                                           # noqa: BLE001
            return {"skip": f"не удалось проверить позиции на бирже ({e}) — ордер не отправлен", "retry": True}
        base = symbol.split("/")[0]
        hedge = bool(getattr(ad, "hedge", False))                        # long/short-режим счёта (BloFin): лонг и шорт — независимые позиции, встречная не мешает
        cur = next((p for p in positions if (p.get("symbol") or "").split("/")[0] == base and (not hedge or p.get("side") == t["side"])), None)
        if cur is None:
            return {"pos": None}
        if cur["side"] != t["side"]:
            return {"close_first": cur["side"]}
        mine = self.stack_mine(ex, rec, symbol)
        if len(mine) >= n:
            return {"skip": f"по этому тикеру уже открыто {len(mine)} из {n} позиций конфига — предел из настроек автоторговли («Позиций по тикеру»)"}
        own = sum(r["own"]["remaining"] for r in mine if r.get("own") and r["status"] in ("open", "closing"))
        size = float(cur.get("size") or 0)
        if not foreign_ok and size - own > max(size * 0.02, 1e-9):
            return {"skip": f"на бирже по {base} есть позиция {cur['side']} {size:g}, а под управлением этого режима из неё только {own:g}: остальное — ручная сделка, другой конфиг или позиция, открытая "
                            f"до включения режима. К чужой позиции не добавляю — вход пропущен", "foreign": True}
        return {"pos": cur}

    @staticmethod
    def entry_kw(ad, entry):
        """У бирж с позициями «по ордеру» (BloFin copy trading) позиция — это ордер входа: стоп, тейки и закрытие адресуются по его id. У остальных — без параметра."""
        return {"entry": entry} if getattr(ad, "by_order", False) and entry is not None else {}

    def stack_live(self, ad, ex, symbol, fresh=False):
        """id ордеров по тикеру, стоящих на бирже (за проход читается один раз; fresh — перечитать). Не удалось прочитать — исключение."""
        key = (ex, symbol)
        if fresh or key not in self._live:
            self._live[key] = {str(i) for i in ad.live_order_ids(symbol)}
        return self._live[key]

    @staticmethod
    def own_entry(ad, symbol, side, before, amount, fallback):
        """Цена входа ЭТОЙ позиции. Средняя цена позиции по тикеру складывается из всех входов, поэтому берём разницу «после» и «до» этого входа; не сошлось — цена из ответа биржи."""
        base = symbol.split("/")[0]
        try:
            after = next((p for p in ad.positions() if (p.get("symbol") or "").split("/")[0] == base and p.get("side") == side), None)
        except Exception as e:                                           # noqa: BLE001
            log.warning("автоторговля TradFi: позиция после входа %s не прочитана: %s", symbol, e)
            return fallback
        if not after:
            return fallback
        size0, px0 = float((before or {}).get("size") or 0), float((before or {}).get("entry") or 0)
        size1, px1 = float(after.get("size") or 0), float(after.get("entry") or 0)
        if px1 <= 0 or size1 <= size0 or abs((size1 - size0) - amount) > max(amount * 0.05, 1e-9):
            return fallback
        px = (px1 * size1 - px0 * size0) / (size1 - size0)
        return px if px > 0 and abs(px / fallback - 1) < 0.05 else fallback

    def stack_opened(self, sub, t, ex, rec, ad, symbol, res, before, coin, say):
        """Вход выполнен: запоминаем СВОЁ у позиции — объём, ордера стопа и тейков (id) и цену входа. Всё дальнейшее управление — только по этому. -> (взято ли в учёт, цена входа от биржи или None)."""
        label = EXCHANGE_LABELS.get(ex, ex)
        amount = float(res.get("amount") or 0)
        if amount <= 0:
            rec["status"], rec["reason"] = "unknown", "биржа не вернула объём входа"
            say(messages.auto_alert(coin, sub["name"], label, "вход выполнен, но биржа не сообщила его объём, поэтому вести эту позицию отдельно от остальных по тикеру нельзя. Проверьте позицию, стоп и тейки на бирже вручную!"))
            return False, None
        orders = res.get("orders") or []
        stop = next((o for o in orders if o.get("kind") == "stop"), None)
        rec["own"] = {"amount": amount, "remaining": amount, "entry": res.get("entry_order"),
                      "stop": {"id": stop.get("id"), "price": stop.get("price"), "amount": stop.get("amount") or amount} if stop else None,
                      "takes": [{"id": o.get("id"), "price": o.get("price"), "amount": float(o.get("amount") or 0), "done": False} for o in orders if o.get("kind") == "take"]}
        rec["amount"] = amount
        self._live.pop((ex, symbol), None)
        try:                                                             # ордера позиции должны быть видны в списке биржи: иначе исполнение тейков и пропажу стопа отследить нельзя
            live = self.stack_live(ad, ex, symbol, fresh=True)
            ids = [o["id"] for o in ([rec["own"]["stop"]] if stop else []) + rec["own"]["takes"]]
            blind = any(i is None or not self.order_alive(ad, i, live) for i in ids)
        except Exception as e:                                           # noqa: BLE001
            log.warning("автоторговля TradFi: ордера после входа %s не прочитаны: %s", symbol, e)
            blind = True
        if blind:
            rec["own"]["blind"] = True
            say(messages.auto_alert(coin, sub["name"], label, "ордера стопа и тейков этой позиции не видны в списке ордеров биржи, поэтому исполнение тейков отслеживаться будет только по расчёту. Проверьте, что они на бирже встали."))
        entry = self.own_entry(ad, symbol, t["side"], before, amount, rec["entry"])
        if abs(entry / rec["entry"] - 1) >= 1e-9:
            rec["entry_ref"], rec["entry"] = rec["entry"], entry
            return True, entry
        return True, None

    def stack_note(self, rec, ex, symbol, n, before=None):
        """Строка в сообщение о входе. before — позиция по тикеру до входа, если включена галочка «игнорировать чужие позиции»: что из неё бот не вёл, он не трогает."""
        k = len(self.stack_mine(ex, rec, symbol)) + 1
        text = f"\n📚 Позиция {k} из {n} по этому тикеру. Объём {rec['own']['amount']:g}: стоп, тейки и закрытие касаются только его."
        if before:
            mine = sum(r["own"]["remaining"] for r in self.stack_mine(ex, rec, symbol) if r.get("own") and r["status"] in ("open", "closing"))
            size = float(before.get("size") or 0)
            if size - mine > max(size * 0.02, 1e-9):
                text += f"\n👤 Позиция на бирже до входа — {size:g}, из неё {size - mine:g} не от бота: её бот не ведёт и не трогает."
        return text

    @staticmethod
    def order_alive(ad, order_id, live):
        """Стоит ли ордер на бирже. Адаптер с составными id (BloFin copy trading: стоп входа из нескольких ног) решает сам через alive(); у остальных — id в списке."""
        check = getattr(ad, "alive", None)
        return bool(check(order_id, live)) if callable(check) else str(order_id) in live

    @staticmethod
    def stack_remaining(own, live, ad=None):
        """Остаток объёма ЭТОЙ позиции: вход минус тейки, которых на бирже уже нет (исполнились). Позиция «вслепую» (ордера не видны) — остаток по тейкам расчёта."""
        if own.get("blind"):
            own["remaining"] = max(0.0, own["amount"] * (1 - min(1.0, own.get("calc_done", 0.0))))
            return own["remaining"]
        for tk in own["takes"]:
            if not tk["done"] and tk.get("id") is not None and not AutoTrader.order_alive(ad, tk["id"], live):
                tk["done"] = True
        left = own["amount"] - sum(tk["amount"] for tk in own["takes"] if tk["done"])
        own["remaining"] = left if left > own["amount"] * 1e-6 else 0.0
        return own["remaining"]

    @staticmethod
    def stack_ids(own, takes_only=False):
        """id ещё не исполнившихся ордеров позиции (стоп и тейки) — то, что нужно снять, когда позиция закрыта."""
        ids = [tk["id"] for tk in own["takes"] if not tk["done"] and tk.get("id") is not None]
        if not takes_only and own.get("stop") and own["stop"].get("id") is not None:
            ids.append(own["stop"]["id"])
        return ids + list(own.get("stale") or [])

    def stack_sync(self, sub, t, ex, rec, coin, say):
        """Раз в проход сверяет СВОИ ордера позиции с биржей (чужие по тикеру не смотрим): исполнился тейк — остаток меньше, стоп пересаживается на остаток; исполнились все тейки — позиция
        закрыта; пропал стоп — позиция закрыта стопом на бирже, а её тейки снимаются (иначе они сработали бы за счёт других позиций по тикеру)."""
        own = rec["own"]
        if own.get("blind") and not own.get("stopped"):
            return
        ad = self.adapter_for(sub["user_id"], ex)
        symbol, label = rec["symbol"], EXCHANGE_LABELS.get(ex, ex)
        try:
            live = self.stack_live(ad, ex, symbol)
            if own.get("stale"):                                         # старый стоп после переноса не снялся — снимаем (иначе два стопа закрыли бы позицию дважды)
                ad.cancel_ids(symbol, own["stale"])
                own["stale"] = []
                self._live.pop((ex, symbol), None)
                live = self.stack_live(ad, ex, symbol)
        except Exception as e:                                           # noqa: BLE001
            log.warning("автоторговля TradFi: сверка ордеров позиции %s (%s): %s", symbol, ex, e)
            return
        left = self.stack_remaining(own, live, ad)
        stop = own.get("stop")
        tracked = stop is not None and stop.get("id") is not None
        if own.get("stopped") or (left > 0 and tracked and not self.order_alive(ad, stop["id"], live)):
            return self.stack_finish(sub, t, ex, rec, ad, "стоп на бирже сработал (ордер стопа исчез)", coin, say, announce=True, takes_only=True)
        if left <= 0:
            return self.stack_finish(sub, t, ex, rec, ad, "все тейки исполнены", coin, say)
        if t["breakeven"] and not rec.get("be") and not own.get("be_tried") and own["takes"] and own["takes"][0]["done"]:
            # тейк 1 исполнился на бирже — безубыток сразу, не дожидаясь свечи расчёта (она приходит через 1,5–3 минуты): стоп встаёт и на остаток, и на цену входа одним ордером.
            own["be_tried"] = True                                        # одна попытка отсюда; не вышло — безубыток придёт по расчёту (on_fills) и стоп пересядет на остаток ниже
            self.stack_breakeven(sub, t, ex, rec, coin, say)
            if rec.get("be"):
                return
        if stop and not getattr(ad, "by_order", False) and (stop.get("amount") or 0) > left * (1 + 1e-6):       # тейк исполнился: стоп должен закрывать только остаток этой позиции (иначе он задел бы чужое); не вышло — повторим
            self.stack_restop(sub, t, ex, rec, ad, stop["price"], {"to": "остаток после тейка"}, coin, say)

    def stack_finish(self, sub, t, ex, rec, ad, why, coin, say, announce=False, takes_only=False):
        """Позиция закрылась на бирже сама (стопом или тейками): снимаем её оставшиеся ордера по id и закрываем запись."""
        own = rec["own"]
        symbol, label = rec["symbol"], EXCHANGE_LABELS.get(ex, ex)
        ids = self.stack_ids(own, takes_only=takes_only)
        try:
            if ids:
                ad.cancel_ids(symbol, ids)
        except Exception as e:                                           # noqa: BLE001
            own["stopped"] = own.get("stopped") or announce              # повторим на следующем проходе: сработавший стоп уже не виден, а тейки остались
            log.warning("автоторговля TradFi: ордера закрытой позиции %s не сняты: %s", symbol, e)
            if not rec.get("warned"):
                rec["warned"] = True
                say(messages.auto_alert(coin, sub["name"], label, f"позиция закрылась на бирже ({why}), а её оставшиеся ордера снять не удалось: {str(e)[:200]}. Повторю — проверьте ордера на бирже: они закрыли бы чужие позиции по тикеру!"))
            return
        self._live.pop((ex, symbol), None)
        rec["status"] = "closed"
        self.closed_at[(sub["id"], ex)] = self.clock()
        self.db.add_auto_log(sub["user_id"], None, "exchange_closed", symbol, t["side"], "info", {"note": why, "amount": own["amount"], "target": ex, "config": f"TradFi · {sub['name']}"})
        trade_log("auto_exchange_closed", user=sub["user_id"], tradfi=sub["id"], name=sub["name"], symbol=symbol, side=t["side"], reason=why, target=ex)
        if announce:
            say(messages.auto_closed(coin, sub["name"], label, why))

    def stack_restop(self, sub, t, ex, rec, ad, price, details, coin, say):
        """Переносит стоп ЭТОЙ позиции: новый (reduce-only на её остаток) ставится первым, потом снимается старый — ни на миг без стопа. -> удалось ли."""
        own = rec["own"]
        symbol, label = rec["symbol"], EXCHANGE_LABELS.get(ex, ex)
        amount = own["remaining"]
        old = own.get("stop")
        kw = self.entry_kw(ad, own.get("entry"))
        status, res = self._do(sub, t, "move_stop", ex, ad, symbol, lambda: ad.own_stop(symbol, t["side"], amount, price, **kw), {**details, "price": price, "amount": amount, "own": True})
        if status == "error":
            if not own.get("restop_warned"):
                own["restop_warned"] = True
                say(messages.auto_alert(coin, sub["name"], label, f"не удалось поставить стоп на остаток этой позиции ({amount:g}): {str(res.get('error'))[:250]}. Старый стоп остаётся; повторю на следующей проверке — проверьте стоп на бирже!"))
            return False
        own["restop_warned"] = False
        own["stop"] = {"id": res.get("id"), "price": price, "amount": res.get("amount") or amount}
        self._live.pop((ex, symbol), None)
        if old and old.get("id") is not None and old["id"] != res.get("id"):      # тот же id — биржа заменила стоп на месте (позиция «по ордеру»): снимать нечего, иначе снялся бы новый
            try:
                ad.cancel_ids(symbol, [old["id"]])
            except Exception as e:                                       # noqa: BLE001
                own["stale"] = [*(own.get("stale") or []), old["id"]]
                log.warning("автоторговля TradFi: старый стоп %s не снят: %s", old["id"], e)
        return True

    def stack_breakeven(self, sub, t, ex, rec, coin, say):
        """Безубыток для позиции из нескольких: на ЕЁ цену входа и ЕЁ остаток (по списку ордеров биржи — какие тейки реально исполнились)."""
        ad = self.adapter_for(sub["user_id"], ex)
        own = rec["own"]
        try:
            self.stack_remaining(own, set() if own.get("blind") else self.stack_live(ad, ex, rec["symbol"], fresh=True), ad)
        except Exception as e:                                           # noqa: BLE001
            return say(messages.auto_alert(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), f"не удалось перенести стоп в безубыток: не прочитаны ордера биржи ({str(e)[:200]}). Проверьте стоп на бирже!"))
        if own["remaining"] <= 0:
            return                                                       # всё уже закрыто тейками — стоп не нужен (stack_sync закроет запись)
        price = rec["entry"]
        if self.stack_restop(sub, t, ex, rec, ad, price, {"to": "безубыток"}, coin, say):
            rec["be"] = True
            say(messages.auto_moved(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), price))

    def stack_close(self, sub, t, ex, rec, why, coin, say):
        """Закрытие ЭТОЙ позиции: по рынку (reduce-only) ровно её остаток, потом снимаются её ордера по id. Чужое по тикеру не задевается. Не вышло — повтор на следующем проходе."""
        own = rec["own"]
        ad = self.adapter_for(sub["user_id"], ex)
        symbol, label = rec["symbol"], EXCHANGE_LABELS.get(ex, ex)
        sent = False
        if not own.get("closed"):
            try:
                left = self.stack_remaining(own, set() if own.get("blind") else self.stack_live(ad, ex, symbol, fresh=True), ad)
            except Exception as e:                                       # noqa: BLE001
                return self.close_failed(sub, ex, rec, why, e, coin, say)
            if left > 0:
                status, res = self._do(sub, t, "close", ex, ad, symbol, lambda: ad.close_amount(symbol, t["side"], left, **self.entry_kw(ad, own.get("entry"))), {"reason": why, "amount": left, "own": True})
                if status == "error":
                    return self.close_failed(sub, ex, rec, why, res.get("error"), coin, say)
                sent = status != "skipped"
            own["closed"] = True                                         # рыночная часть сделана: при повторе только снимаем ордера (закрывать второй раз нельзя)
            rec["tries"], rec["warned"] = 0, False
        try:
            ids = self.stack_ids(own)
            if ids:
                ad.cancel_ids(symbol, ids)
        except Exception as e:                                           # noqa: BLE001
            rec["tries"] += 1
            if not rec.get("warned"):
                rec["warned"] = True
                say(messages.auto_alert(coin, sub["name"], label, f"позиция закрыта ({why}), а её ордера стопа и тейков снять не удалось: {str(e)[:200]}. Повторю на следующей проверке — проверьте ордера на бирже: "
                                                                   "оставшись, они закрыли бы чужие позиции по тикеру!"))
            if rec["tries"] >= CLOSE_TRIES:
                rec["status"] = "unknown"
                say(messages.auto_alert(coin, sub["name"], label, "ордера закрытой позиции так и не удалось снять — снимите их на бирже вручную."))
            return
        self._live.pop((ex, symbol), None)
        rec["status"] = "closed"
        self.closed_at[(sub["id"], ex)] = self.clock()
        if sent:
            say(messages.auto_closed(coin, sub["name"], label, why))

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
            if (rec.get("own") or {}).get("blind"):                       # ордера позиции на бирже не видны — остаток считаем по тейкам расчёта
                rec["own"]["calc_done"] = sum(f["share"] for f in fills if f["reason"] == "take")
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
            if status == "open":
                rec.pop("gone_since", None)
                return
            try:                                                         # ордера на бирже нет: исполнился или снят снаружи — решает позиция
                base = rec["symbol"].split("/")[0]
                held = any((p.get("symbol") or "").split("/")[0] == base and p["side"] == t["side"] for p in ad.positions())
            except Exception as e:
                log.warning("автоторговля TradFi: позиции после пропажи ордера (%s): %s", ex, e)
                return
            if held:
                return self.limit_filled(sub, t, ex, rec, ad, coin, say)
            if status != "canceled" or float(state.get("filled") or 0) > 0:   # пропажа из списка ещё не значит «не исполнилась»: позиция может появиться позже
                if self.clock() - rec.setdefault("gone_since", self.clock()) < GONE_WAIT:
                    return
                if status == "filled":
                    rec["status"], rec["reason"] = "unknown", "лимитка исполнена, но открытой позиции на бирже не видно"
                    return say(messages.auto_alert(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), "биржа показывает лимитку исполненной, а позиции не видно (уже закрыта?). Стоп и тейки НЕ поставлены — проверьте счёт!"))
                if not rec.get("gone_warned"):                           # ещё может исполниться: следим до конца срока ордера
                    rec["gone_warned"] = True
                    say(messages.auto_alert(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), "лимитного ордера не видно среди ордеров биржи, и позиции нет. Продолжаю следить: появится позиция — поставлю стоп и тейки. Проверьте счёт."))
                return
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
        stack = self.stack_for(sub, t, ex, ad)
        own_mode = self.own_mode(sub, t, ex, ad)
        foreign_ok = own_mode and self.foreign_ok(sub, ex)
        pre = self.stack_check(t, ex, rec, ad, symbol, stack, foreign_ok) if own_mode else manage.preflight_open(ad, symbol, t["side"], False)
        if pre.get("close_first") or pre.get("skip"):
            rec["status"], rec["reason"] = "skipped", pre.get("skip") or "на бирже открыта встречная позиция"
            return say(messages.auto_skipped(coin, sub["name"], label, f"цена дошла до уровня, но {rec['reason']}", False))
        try:
            over = ad.takes_cap(symbol, len(t["takes"])) if ad.real else None
        except Exception as e:                                           # noqa: BLE001 — не удалось прочитать ордера: цена всё ещё за уровнем, повторим на следующем проходе
            return log.warning("автоторговля TradFi: число TP-ордеров перед входом по ходу (%s): %s", ex, e)
        if over:
            rec["status"], rec["reason"] = "skipped", over
            return say(messages.auto_skipped(coin, sub["name"], label, f"цена дошла до уровня, но {over}", False))
        stop = None if t["stop_pct"] >= t["liq_pct"] else price * (1 - d * t["stop_pct"] / 100)
        takes = [(price * (1 + d * x["pct"] / 100), x["share"] * 100) for x in t["takes"]]
        if own_mode:
            rec["stack"] = stack
        rec["status"] = "opening"
        self.checkpoint()
        opener = ad.open_own if own_mode else ad.open_market
        status, res = self._do(sub, t, "open", ex, ad, symbol, lambda: opener(symbol, t["side"], rec["notional"], rec["leverage"], stop, takes),
                               {"signal_ts": t["time"], "notional": rec["notional"], "margin": rec["margin"], "leverage": rec["leverage"], "level": rec["level"], "mode": "breakout", "stop": stop, "takes": takes,
                                **({"stack": stack} if own_mode else {})})
        if status == "error":
            rec["status"], rec["reason"] = "failed", res.get("error")
            return say(messages.auto_skipped(coin, sub["name"], label, str(res.get("error"))[:300], failed=True))
        rec.update(status="open", entry=res.get("price") or price, amount=res.get("amount"), notional=res.get("notional") or rec["notional"], margin=res.get("margin") or rec["margin"],
                   leverage=res.get("leverage") or rec["leverage"], stop=stop, takes=takes, opened=self.clock())
        extra = ""
        if own_mode:
            ok, real = self.stack_opened(sub, t, ex, rec, ad, symbol, res, pre.get("pos"), coin, say)
            if not ok:
                return
            extra = self.stack_note(rec, ex, symbol, stack, pre.get("pos") if foreign_ok else None)
        else:
            real = self.real_entry(ad, symbol, t["side"], price)
            if real:
                rec["entry_ref"], rec["entry"] = rec["entry"], real
        note = f"Цена дошла до уровня {rec['level']:g}: вход по рынку." + (f"\n⚠️ {res['warn']}." if res.get("warn") else "") + extra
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
        status, res = self._do(sub, t, "protect", ex, ad, symbol, lambda: ad.protect(symbol, t["side"], size, stop, takes, **self.entry_kw(ad, rec.get("order_id"))), {"signal_ts": t["time"], "entry": entry, "size": size, "partial": partial, "stop": stop, "takes": takes})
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
            filled, missed = 0.0, False
            try:
                state = ad.order_state(rec["order_id"], rec["symbol"]) or {}
                if state.get("status") == "open":                         # уже исполненный (или снятый снаружи) ордер не отменяем: биржа ответила бы ошибкой
                    ad.cancel_order_id(rec["order_id"], rec["symbol"])
                    state = ad.order_state(rec["order_id"], rec["symbol"]) or {}
                elif state.get("status") == "unknown":                    # что с ордером, неизвестно: на всякий случай пробуем снять
                    try:
                        ad.cancel_order_id(rec["order_id"], rec["symbol"])
                    except Exception as e:                                # noqa: BLE001 — ордера, скорее всего, уже нет
                        missed = True
                        log.info("автоторговля TradFi: ордер %s (%s) не снят: %s", rec["order_id"], ex, e)
                    state = ad.order_state(rec["order_id"], rec["symbol"]) or {}
                filled = float(state.get("filled") or 0)
                full = state.get("status") == "filled"
                if missed and not full and not filled and state.get("status") == "unknown":   # снимать было нечего: возможно, уже исполнился — смотрим позицию
                    base = rec["symbol"].split("/")[0]
                    if any((p.get("symbol") or "").split("/")[0] == base and p["side"] == t["side"] for p in ad.positions()):
                        full = True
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
            if full or filled > 0:
                return self.limit_filled(sub, t, ex, rec, ad, coin, say, partial=not full)
        rec["status"], rec["reason"] = "skipped", reason
        self.db.add_auto_log(sub["user_id"], None, "cancel_entry", rec.get("symbol") or t["instrument"], t["side"], "sent", {"reason": reason, "order_id": rec.get("order_id"), "level": rec.get("level"), "target": ex, "config": f"TradFi · {sub['name']}"})
        trade_log("auto_skipped", "warn", user=sub["user_id"], tradfi=sub["id"], name=sub["name"], symbol=rec.get("symbol"), side=t["side"], reason=reason, target=ex)
        say(messages.auto_limit_dropped(coin, sub["name"], label, reason, rec.get("level"), sim=bool(rec.get("dry"))))

    def breakeven(self, sub, t, ex, rec, coin, say):
        if rec.get("own"):
            return self.stack_breakeven(sub, t, ex, rec, coin, say)
        if rec.get("be_skipped"):
            return
        ad = self.adapter_for(sub["user_id"], ex)
        guard = self.single_guard(ad, t, rec)
        if guard and guard["foreign"]:                                   # перенос стопа в этом режиме заменил бы стопы ВСЕЙ позиции стороны, в том числе чужой
            rec["be_skipped"] = True
            say(messages.auto_alert(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), f"стоп в безубыток не переношу: по тикеру на бирже {guard['size']:g}, а у этой сделки {guard['mine']:g} — рядом есть чужой размер (ручная сделка или другой конфиг), "
                                                                               "и перенос заменил бы стопы всей позиции, включая чужие. Поставьте стоп на цену входа вручную; чтобы такие позиции вести раздельно, включите у конфига «поз. по тикеру» больше 1 или «игнор. чужих поз.»."))
            return
        price = self.real_entry(ad, rec["symbol"], t["side"], rec["entry"]) or rec["entry"]            # безубыток — на среднюю цену входа из позиции на бирже, как она там записана сейчас
        status, res = self._do(sub, t, "move_stop", ex, ad, rec["symbol"], lambda: ad.set_stop(rec["symbol"], t["side"], price), {"to": "безубыток", "price": price})
        if status == "error":
            say(messages.auto_alert(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), f"не удалось перенести стоп в безубыток: {str(res.get('error'))[:250]}. Проверьте стоп на бирже!"))
            return
        rec["be"] = True
        if status != "skipped":
            say(messages.auto_moved(coin, sub["name"], EXCHANGE_LABELS.get(ex, ex), price, sim=status == "dry_run"))

    @staticmethod
    def single_guard(ad, t, rec):
        """Режим «одна позиция по тикеру» не помнит id ордеров, а закрытие и перенос стопа действуют на ВСЮ позицию стороны. Перед ними сверяем с биржей, что кроме этой сделки по тикеру ничего нет
        (рядом могла появиться ручная сделка или позиция другого конфига с «игнор. чужих поз.»). -> {"size": на бирже, "mine": объём этой сделки, "foreign": есть чужой размер, "stop_gone": её стопа на бирже уже нет
        (сработал) — True / стоп на месте — False / не знаем — None} или None, если сверить нечем (счёт не подключён, биржа не ответила, объём входа неизвестен)."""
        if not ad.real:
            return None
        try:
            mine = float(rec.get("amount") or 0)
            base = rec["symbol"].split("/")[0]
            pos = next((p for p in ad.positions() if (p.get("symbol") or "").split("/")[0] == base and p.get("side") == t["side"]), None)
        except Exception as e:                                           # noqa: BLE001
            log.warning("автоторговля TradFi: сверка размера позиции %s: %s", rec.get("symbol"), e)
            return None
        if mine <= 0:
            return None
        size = float(pos["size"]) if pos else 0.0
        stop_gone = None
        expected = rec.get("entry") if rec.get("be") else rec.get("stop")
        if size > 0 and expected and type(ad).stop_prices is not ExchangeAdapter.stop_prices:
            try:
                live = ad.stop_prices(rec["symbol"], t["side"])
                stop_gone = not any(abs(float(x) / expected - 1) < 0.003 for x in live)
            except Exception as e:                                       # noqa: BLE001
                log.warning("автоторговля TradFi: сверка стопа %s: %s", rec.get("symbol"), e)
        return {"size": size, "mine": mine, "foreign": size > mine * FOREIGN_TOL + 1e-12, "stop_gone": stop_gone}

    def close_slice(self, sub, t, ex, rec, ad, why, guard, coin, say):
        """Закрытие сделки, рядом с которой на бирже есть чужой размер: всю позицию стороны не закрываем и чужие ордера не снимаем.
        Стоп сделки уже сработал на бирже (или неизвестно) — нечего закрывать, остаток по тикеру чужой; стоп на месте — по рынку (reduce-only) только объём этой сделки."""
        label = EXCHANGE_LABELS.get(ex, ex)
        symbol = rec["symbol"]
        if guard["stop_gone"] is not False or not getattr(ad, "stackable", False):
            rec["status"] = "closed"
            self.closed_at[(sub["id"], ex)] = self.clock()
            say(messages.auto_alert(coin, sub["name"], label, f"сделка закрыта ({why}); по тикеру на бирже осталось {guard['size']:g}, а у этой сделки было {guard['mine']:g}. Я эту позицию не закрываю и ордера не снимаю — "
                                                                  "остаток, судя по всему, чужой (ручная сделка или другой конфиг). Проверьте позицию, её стоп и тейки на бирже: ордера закрытой сделки могли остаться."))
            return
        status, res = self._do(sub, t, "close", ex, ad, symbol, lambda: ad.close_amount(symbol, t["side"], guard["mine"]), {"reason": why, "amount": guard["mine"], "single": True})
        if status == "error":
            return self.close_failed(sub, ex, rec, why, res.get("error"), coin, say)
        rec["status"] = "closed"
        self.closed_at[(sub["id"], ex)] = self.clock()
        say(messages.auto_alert(coin, sub["name"], label, f"сделка закрыта ({why}): по рынку закрыт только её объём {guard['mine']:g} из {guard['size']:g} на бирже — остальное чужое, я его не трогаю и чужие ордера не снимаю. "
                                                              "Стоп и тейки этой сделки могли остаться на бирже — проверьте и снимите лишнее."))

    def close(self, sub, t, ex, rec, why, coin, say):
        """Закрытие позиции по рынку; не вышло — повторяется на каждом проходе (позицию без присмотра оставлять нельзя), тревога один раз."""
        if rec.get("own"):
            return self.stack_close(sub, t, ex, rec, why, coin, say)
        ad = self.adapter_for(sub["user_id"], ex)
        guard = self.single_guard(ad, t, rec)
        if guard and (guard["foreign"] or guard["stop_gone"]):           # по тикеру есть не только эта сделка: закрывать всю позицию стороны нельзя
            return self.close_slice(sub, t, ex, rec, ad, why, guard, coin, say)
        status, res = self._do(sub, t, "close", ex, ad, rec["symbol"], lambda: ad.close_market(rec["symbol"], t["side"], 1.0), {"reason": why})
        label = EXCHANGE_LABELS.get(ex, ex)
        if status == "error":
            return self.close_failed(sub, ex, rec, why, res.get("error"), coin, say)
        rec["status"] = "closed"
        self.closed_at[(sub["id"], ex)] = self.clock()
        try:
            ad.clear_orders(rec["symbol"], t["side"])
        except Exception as e:
            log.warning("автоторговля TradFi: ордера после закрытия %s не сняты: %s", rec["symbol"], e)
        if status != "skipped":
            say(messages.auto_closed(coin, sub["name"], label, why, sim=status == "dry_run"))

    @staticmethod
    def close_failed(sub, ex, rec, why, error, coin, say, what="позицию"):
        """Закрыть не вышло: повтор на следующем проходе, тревога один раз и вручную — после CLOSE_TRIES попыток."""
        label = EXCHANGE_LABELS.get(ex, ex)
        rec["tries"] += 1
        if not rec.get("warned"):
            rec["warned"] = True
            say(messages.auto_alert(coin, sub["name"], label, f"{what} нужно закрыть ({why}), а закрыть не удалось: {str(error)[:250]}. Повторю на следующей проверке — проверьте позицию на бирже!"))
        if rec["tries"] >= CLOSE_TRIES:
            rec["status"] = "unknown"
            say(messages.auto_alert(coin, sub["name"], label, "закрыть позицию так и не удалось — закройте её на бирже вручную."))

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
            if rec.get("own"):                                           # по тикеру есть и другие позиции: «осталась ли на бирже» решают ордера этой позиции (stack_sync уже отметил закрытую биржей), а не список позиций
                rec["status"], rec["why"] = "closing", "расчёт закрыл позицию (тейк / стоп), а на бирже она осталась"
                self.close(sub, t, ex, rec, rec["why"], coin, say)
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
