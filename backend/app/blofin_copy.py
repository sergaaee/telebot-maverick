"""BloFin Copy Trading: торговля с API-ключа СЧЁТА ЛИДЕРА-ТРЕЙДЕРА (copy trading), а не личного фьючерсного счёта (https://docs.blofin.com → Copy Trading).

Сделки лидера копируют подписчики: открыл позицию — открывается у них, закрыл — закрывается пропорционально. Поэтому здесь всё осторожнее, чем у личного счёта.

Чем copy trading отличается от личного счёта на уровне API (описание — в документации BloFin, раздел Copy Trading):
 * свои пути /api/v1/copytrading/*; ключ создаётся для copy trading и личными эндпоинтами не пользуется (и наоборот);
 * только USDT-контракты из списка GET /copytrading/instruments (не любой контракт биржи доступен лидеру);
 * позиции ведутся «ПО ОРДЕРУ»: каждый ордер входа — отдельная позиция со своим orderId, их по одному контракту и стороне может быть сколько угодно, и каждая живёт сама по себе
   (у каждой свой стоп, тейки и закрытие). Это и есть «multi-mode»: конфиги с разными направлениями и несколько входов одного конфига друг друга не трогают;
 * ордер: instId, marginMode, positionSide, side, orderType (market / limit / fok / ioc), size в контрактах, price (только для лимитных); reduceOnly и clientOrderId у copy trading нет;
 * стоп и тейки: POST /trade/place-tpsl-by-order {orderId, tpTriggerPrice, slTriggerPrice, size}. ПРОВЕРЕНО ВЖИВУЮ: на ордер входа биржа принимает ровно ОДНУ запись (стоп, тейк или оба в одной;
   размер записи — вся позиция или её часть), вторая отвергается (200108) — и по ордеру, и по контракту (place-tpsl-by-contract: одна на контракт и сторону, да ещё и на все позиции стороны);
   размер «-1» не принимается (200051) — ставится явный. В ответе идентификатора НЕТ, а снять запись можно только целиком (POST /trade/cancel-tpsl-by-order {orderId}).
   Поэтому несколько тейков = несколько ордеров входа («ног»): вход делится рыночными ордерами по долям тейков, у каждой ноги своя запись «стоп + её тейк» (хвост без тейка — только стоп).
   Идентификаторы составные: «legId:sl» — стоп ноги, «legId:tp:цена» — её тейк; id входа из нескольких ног — «id1+id2», его стоп — «id1+id2:sl» (жив, пока жива хоть одна нога со стопом).
   Изменить запись нельзя: адаптер снимает её и ставит заново (стоп первым в записи), а после частичного закрытия пересоздаёт запись на остаток;
   у уже открытой позиции (лимитка исполнилась) делить на ноги поздно: ставятся стоп и ПОСЛЕДНИЙ тейк на всю позицию, остальные тейки не ставятся (предупреждение в ответе);
 * закрытие: POST /trade/close-position-by-order {orderId, size} — закрывает ровно эту позицию (её подписчики закрываются пропорционально);
 * ордеров по id (order-detail) нет: исполнение ищется в висящих ордерах, в позиции по ордеру и в истории ордеров.

ВАЖНО: правила TP/SL выше проверены вживую пробами tools/blofin_copy_probe.py (--matrix, --matrix-contract); схема «нога на тейк» на живом счёте ещё не прогонялась — для этого tools/blofin_copy_scenarios.py. Тестовая позиция в /monitor на счёте лидера будет скопирована подписчиками —
для первой проверки берите минимальный размер и наблюдайте за позицией в самом BloFin.
"""
import time
from decimal import ROUND_DOWN, Decimal

from .blofin import NOT_FOUND_CODES, SETTLE, BlofinAdapter, BlofinError, _d, _f, margin_mode, round_step, text_num
from .tradelog import trade_error
from .trading import ExchangeError, NotConfigured

CP = "/api/v1/copytrading"


class BlofinCopyAdapter(BlofinAdapter):
    """BloFin Copy Trading (счёт лидера): позиции «по ордеру». Символ стратегии «BTC/USDT:USDT» -> контракт «BTC-USDT»."""
    label = "BloFin Copy"
    copy = True
    by_order = True
    reduce_flag = False
    DONE = ("filled", "canceled", "partially_canceled")
    PATHS = {"balance": f"{CP}/account/balance", "mode": f"{CP}/account/position-mode", "leverage": f"{CP}/account/leverage-info", "set_leverage": f"{CP}/account/set-leverage"}
    BALANCE_PARAMS = None

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._insts, self._insts_ts = None, 0.0                                 # список контрактов, доступных лидеру (читается раз в 10 минут)

    # ---------- рынки ----------
    def copy_instruments(self):
        """Контракты, которыми может торговать лидер (instIdList). None — список не прочитался: тогда не ограничиваем (решит биржа при ордере)."""
        if self._insts is not None and time.monotonic() - self._insts_ts < 600:
            return self._insts
        try:
            payload = self._get(f"{CP}/instruments", what="контракты copy trading", raw=True)
        except NotConfigured:
            raise
        except ExchangeError as e:
            self._log("copy_instruments_unreadable", "warn", error=str(e)[:200])
            return self._insts
        lst = payload.get("instIdList") if isinstance(payload, dict) else None
        if not isinstance(lst, list) or not lst:
            return self._insts
        self._insts, self._insts_ts = {str(x) for x in lst}, time.monotonic()
        return self._insts

    def _market(self, symbol, closing=False):
        m = super()._market(symbol, closing)
        if not closing:
            allowed = self.copy_instruments()
            if allowed is not None and m["instId"] not in allowed:
                raise ExchangeError(f"Контракт {m['instId']} недоступен в copy trading BloFin (лидер может торговать только контрактами из списка биржи) — вход невозможен.")
        return m

    def check_symbol(self, symbol):
        res = super().check_symbol(symbol)
        if res.get("ok") and res.get("instrument"):
            try:
                allowed = self.copy_instruments()
            except NotConfigured:
                allowed = None
            if allowed is not None and res["instrument"] not in allowed:
                return {**res, "ok": False, "note": f"контракт {res['instrument']} есть на BloFin, но недоступен в copy trading (лидер торгует только контрактами из списка биржи)"}
        return res

    # ---------- позиции «по ордеру» ----------
    def _positions_raw(self, inst_id=None, order_id=None):
        """Позиции по ордерам -> [{"inst", "side", "contracts" (Decimal > 0: сколько ещё можно закрыть), "id": orderId, ...}]. Закрытая позиция (availablePositions = 0) не берётся."""
        params = {}
        if inst_id:
            params["instId"] = inst_id
        if order_id:
            params["orderId"] = str(order_id)
        out = []
        for p in self._paged(f"{CP}/account/positions-by-order", params, "позиции", size=20):
            avail = _d(p.get("availablePositions"))
            left = avail if avail is not None else _d(p.get("positions"), Decimal(0))
            if not left:
                continue
            ps = str(p.get("positionSide") or "net").lower()
            side = ("long" if left > 0 else "short") if ps == "net" else ps
            out.append({"inst": p.get("instId"), "side": side, "contracts": abs(left), "entry": _f(p.get("averagePrice")), "mark": _f(p.get("markPrice")), "liq": None,
                        "pnl": _f(p.get("unrealizedPnl")), "lev": _f(p.get("leverage")), "margin": None, "id": str(p.get("orderId")), "created": int(_f(p.get("createTime"), 0) or 0)})
        return out

    def _by_order(self, m, side, entry=None, amount=None):
        """Позиция по ордеру: по id входа (entry); иначе — на стороне side та, чей объём ближе к amount (базовых единиц), а без amount — самая новая. None — такой позиции нет."""
        rows = [p for p in self._positions_raw(m["instId"]) if p["inst"] == m["instId"] and (side is None or p["side"] == side)]
        if entry is not None:
            return next((p for p in rows if p["id"] == str(entry)), None)
        if not rows:
            return None
        if amount:
            want = self._contracts(m, amount)
            return min(rows, key=lambda p: (abs(p["contracts"] - want), -p["created"]))
        return max(rows, key=lambda p: p["created"])

    # ---------- ордера и состояние ----------
    def _resting_rows(self, inst_id=None):
        rows = self._paged(f"{CP}/trade/orders-pending", {"instId": inst_id} if inst_id else {}, "ордера")
        for r in rows:
            if not r.get("instId") and r.get("symbol"):                          # в примере документации инструмент в поле symbol
                r["instId"] = r["symbol"]
        return rows

    def _history(self, inst_id=None, limit=20):
        rows = self._get(f"{CP}/trade/orders-history", {"instId": inst_id, "limit": str(limit)} if inst_id else {"limit": str(limit)}, "история ордеров") or []
        return [r for r in rows if isinstance(r, dict)]

    def fills(self, limit=20):
        out = []
        for t in self._history(limit=min(max(int(limit), 1), 20))[:limit]:
            filled = _d(t.get("filledSize"), Decimal(0))
            if filled <= 0:
                continue
            m = self._market_of(t.get("instId")) or {}
            cv = self._spec(m)["cv"] if m else Decimal(1)
            out.append({"symbol": f"{str(t.get('instId')).split('-')[0]}/{SETTLE}:{SETTLE}", "side": str(t.get("side") or ""), "amount": float(filled * cv), "price": _f(t.get("averagePrice")),
                        "fee": _f(t.get("fee")), "pnl": t.get("pnl") or None, "ts": int(_f(t.get("updateTime") or t.get("createTime"), 0) or 0) or None})
        return out

    def _detail(self, m, order_id=None, client_id=None):
        """Ордер по id: висящий, потом — позиция, которую он открыл, потом — история. None — биржа такого ордера не показывает (order-detail у copy trading нет)."""
        if not order_id:
            return None
        oid = str(order_id)
        for r in self._resting_rows(m["instId"]):
            if str(r.get("orderId")) == oid:
                state = str(r.get("state"))
                return {**r, "state": state if state in ("live", "partially_filled") else "live"}
        for p in self._get(f"{CP}/account/positions-by-order", {"orderId": oid}, "позиция ордера") or []:
            if isinstance(p, dict) and str(p.get("orderId")) == oid:
                return {"orderId": oid, "instId": p.get("instId"), "state": "filled", "filledSize": p.get("positions"), "size": p.get("positions"), "averagePrice": p.get("averagePrice")}
        return next((r for r in self._history(m["instId"]) if str(r.get("orderId")) == oid), None)

    def _reconcile(self, m, body, started_ms, before=None):
        """Ответа на ордер нет или в нём нет id (обрыв связи, нестандартный ответ): ищем ордер среди новых — сначала в ордерах и истории, потом среди позиций по ордерам (рыночный ордер
        уже стал позицией, её orderId — id ордера). before — id позиций до ордера: новая позиция той же стороны, которой там не было, и есть наш ордер (не зависит от часов и формата полей).
        Ровно один подходящий — наш; ни одного или несколько — не гадаем (второй ордер отправлять нельзя)."""
        try:
            rows = [*self._resting_rows(m["instId"]), *self._history(m["instId"])]
        except ExchangeError:
            rows = []
        found = {str(r.get("orderId")) for r in rows if int(_f(r.get("createTime"), 0) or 0) >= started_ms - 60000 and str(r.get("side")) == body.get("side")
                 and _d(r.get("size")) == _d(body.get("size")) and str(r.get("orderType") or body.get("orderType")) == body.get("orderType")}
        found.discard("None")
        if len(found) == 1:
            return next(iter(found))
        if body.get("orderType") == "market":
            ps = body.get("positionSide")
            side = ps if ps in ("long", "short") else ("long" if body.get("side") == "buy" else "short")
            want = _d(body.get("size"))
            try:
                mine = [p for p in self._positions_raw(m["instId"]) if p["inst"] == m["instId"] and p["side"] == side]
            except ExchangeError:
                mine = []
            if before is not None:
                fresh = {p["id"] for p in mine if p["id"] not in before and p["id"] != "None"}
                if len(fresh) == 1:
                    return next(iter(fresh))
                mine = [p for p in mine if p["id"] in fresh]                                      # несколько новых — сужаем по размеру и времени
            pos = {p["id"] for p in mine if p["created"] >= started_ms - 60000 and want is not None and p["contracts"] <= want and p["id"] != "None"}
            if len(pos) == 1:
                return next(iter(pos))
            found = found | pos
        self._log("order_unreconciled", "warn", candidates=len(found), side=body.get("side"), size=body.get("size"))
        return None

    @staticmethod
    def _order_id(data):
        """id ордера из ответа place-order. -> (orderId | None, clientOrderId). Принимает ответ целиком: на живом счёте Copy Trading ответ — {"orderId": "…", "msg": "success", "code": "0"} (id на верхнем уровне,
        без data), в документации — data[0].orderId; на всякий случай смотрим и вложенные объекты, и запасные имена полей."""
        if isinstance(data, dict):
            rows = [data, *(data["data"] if isinstance(data.get("data"), list) else [data.get("data")])]
        else:
            rows = data if isinstance(data, list) else [data]
        for r in rows:
            if isinstance(r, dict):
                for k in ("orderId", "order_id", "ordId"):
                    if r.get(k) not in (None, ""):
                        return str(r[k]), r.get("clientOrderId")
        return None, None

    def _place(self, m, body, what):
        started = int(self._now() * 1000)
        body = self._with_broker(dict(body))
        before = None
        if body.get("orderType") == "market":                                     # какие позиции были до ордера: если id в ответе не придёт, новая позиция — это наш ордер
            try:
                before = {p["id"] for p in self._positions_raw(m["instId"])}
            except ExchangeError:
                before = None
        try:
            data = self._request("POST", f"{CP}/trade/place-order", body=body, what=what, raw=True)       # ответ целиком: у Copy Trading id ордера лежит на верхнем уровне, а не в data
        except BlofinError:
            raise                                                                 # биржа ответила отказом: ордера нет
        except ExchangeError as e:
            found = self._reconcile(m, body, started, before)
            if found is None:
                raise
            self._log("order_reconciled", "warn", what=what, order=found, error=str(e)[:200])
            return {"orderId": found, "clientOrderId": None}
        order_id, client_id = self._order_id(data)
        if not order_id:                                                          # принят, а id в ответе нет: ордер на бирже мог исполниться — ищем его, второй не отправляем
            self._log("order_no_id", "warn", what=what, response=str(data)[:400])
            found = self._reconcile(m, body, started, before)
            if found is None:
                raise ExchangeError(f"BloFin принял ордер ({what}), но не вернул его идентификатор, и найти ордер среди новых не удалось — проверьте открытые ордера и позиции на BloFin: позиция могла открыться без стопа и тейков.")
            self._log("order_reconciled", "warn", what=what, order=found, error="в ответе нет orderId")
            return {"orderId": found, "clientOrderId": None}
        return {"orderId": order_id, "clientOrderId": client_id}

    def _market_order(self, m, side, contracts, reduce_only, what):
        if reduce_only:                                                           # у copy trading закрытие — отдельный запрос по позиции, а встречный ордер открыл бы новую позицию
            raise ExchangeError("BloFin copy trading: закрытие встречным ордером недопустимо (внутренняя ошибка) — позиции закрываются по ордеру входа.")
        return super()._market_order(m, side, contracts, False, what)

    def _leverage_body(self, inst, lev, mode, ps):
        body = {"instId": inst, "leverage": str(int(lev)), "marginMode": mode}
        if ps != "net" and mode == "isolated":                                    # положение стороны нужно только для isolated в long/short-режиме
            body["positionSide"] = ps
        return body

    def _cancel_resting(self, m, order_id):
        try:
            self._post(f"{CP}/trade/cancel-order", {"orderId": str(order_id)}, "снятие ордера")
            return 1
        except BlofinError as e:
            if e.code in NOT_FOUND_CODES:
                return 0
            d = self._detail(m, order_id=order_id)                                # отказ — а ордера в стакане уже нет (исполнен или снят): это не ошибка
            if d is None or str(d.get("state")) not in ("live", "partially_filled"):
                return 0
            raise

    # ---------- TP/SL позиции ----------
    # Проверено вживую: на ордер входа биржа принимает ровно ОДНУ запись TP/SL (стоп и тейк можно вместе, размер записи — вся позиция или её часть), вторая отвергается (200108) — и для записи
    # «по ордеру», и для записи «по контракту». Размер «-1» («вся позиция») у записи по ордеру не принимается (200051): ставится явный размер. Поэтому несколько тейков = несколько ордеров
    # входа («ног»): вход делится по долям тейков, у каждой ноги своя запись «стоп + её тейк». Идентификаторы составные (у биржи id записи нет):
    #   «legId:sl» — стоп ноги, «legId:tp:цена» — её тейк; у входа из нескольких ног id входа — «id1+id2+…», его стоп — «id1+id2:sl» (жив, пока жива хоть одна нога со стопом).
    def _tpsl_records(self, order_id):
        try:
            rows = self._get(f"{CP}/trade/pending-tpsl-by-order", {"orderId": str(order_id)}, "TP/SL позиции") or []
        except BlofinError as e:
            if e.code in NOT_FOUND_CODES:
                return []
            raise
        return [r for r in (rows if isinstance(rows, list) else [rows]) if isinstance(r, dict) and str(r.get("state") or "live") in ("live", "effective")]

    def _record(self, order_id):
        """Запись TP/SL позиции: {"sl": Decimal | None, "tp": Decimal | None, "size": Decimal | None}; None — записи нет."""
        rows = self._tpsl_records(order_id)
        if not rows:
            return None
        r = rows[0]
        sl, tp, size = _d(r.get("slTriggerPrice")), _d(r.get("tpTriggerPrice")), _d(r.get("size"))
        return {"sl": sl if sl and sl > 0 else None, "tp": tp if tp and tp > 0 else None, "size": size if size and size > 0 else None}

    @staticmethod
    def _sid(order_id):
        return f"{order_id}:sl"

    @staticmethod
    def _tid(order_id, price):
        return f"{order_id}:tp:{text_num(Decimal(str(price)))}"

    @staticmethod
    def alive(order_id, live):
        """Стоит ли ещё на бирже ордер с таким id (live — множество id из live_order_ids). Стоп входа из нескольких ног («id1+id2:sl») жив, пока жив стоп хоть одной ноги."""
        s = str(order_id)
        if s in live:
            return True
        head, _, tail = s.partition(":")
        return tail == "sl" and "+" in head and any(f"{x}:sl" in live for x in head.split("+"))

    def _tpsl_rows(self, inst_id=None):
        """TP/SL всех позиций в виде строк, какими их читает базовый адаптер: instId, tpslId (составной), side — сторона ЗАКРЫВАЮЩЕГО ордера, триггеры, размер."""
        out = []
        for p in self._positions_raw(inst_id):
            r = self._record(p["id"])
            if r is None:
                continue
            side = "sell" if p["side"] == "long" else "buy"
            size = text_num(r["size"]) if r["size"] else "-1"
            if r["sl"]:
                out.append({"instId": p["inst"], "orderId": p["id"], "tpslId": self._sid(p["id"]), "side": side, "size": size, "slTriggerPrice": text_num(r["sl"]), "tpTriggerPrice": None})
            if r["tp"]:
                out.append({"instId": p["inst"], "orderId": p["id"], "tpslId": self._tid(p["id"], r["tp"]), "side": side, "size": size, "slTriggerPrice": None, "tpTriggerPrice": text_num(r["tp"])})
        return out

    def _put_record(self, m, order_id, sl, tp, size):
        body = {"orderId": str(order_id), "size": text_num(size)}
        if sl:
            body["slTriggerPrice"] = self._price_text(m, sl)
        if tp:
            body["tpTriggerPrice"] = self._price_text(m, tp)
        self._post(f"{CP}/trade/place-tpsl-by-order", self._with_broker(body), "стоп и тейк" if sl and tp else "стоп" if sl else "тейк")

    def _cancel_all(self, order_id):
        """Снимает запись TP/SL позиции. Нечего снимать — не ошибка."""
        try:
            self._post(f"{CP}/trade/cancel-tpsl-by-order", {"orderId": str(order_id)}, "снятие TP/SL")
        except BlofinError as e:
            if e.code in NOT_FOUND_CODES or not self._tpsl_records(order_id):
                return
            raise

    def _set_record(self, m, order_id, sl, tp, size):
        """Новая запись позиции вместо прежней (у биржи нельзя добавить вторую и нельзя изменить: снимаем и ставим заново). Не вышло — возвращает прежнюю; не вернулась — позиция без защиты, и исключение об этом говорит."""
        old = self._record(order_id)
        if old is not None:
            self._cancel_all(order_id)
        if not sl and not tp:
            return
        try:
            self._put_record(m, order_id, sl, tp, size)
        except Exception as e:
            if old is None or not (old["sl"] or old["tp"]):
                raise
            try:
                self._put_record(m, order_id, old["sl"], old["tp"], old["size"] or size)
            except Exception as e2:
                raise ExchangeError(f"TP/SL позиции {order_id} сняты, а новые не встали ({e}); прежние вернуть не удалось ({e2}) — позиция БЕЗ защиты, поставьте стоп на BloFin вручную!") from e
            raise ExchangeError(f"TP/SL позиции {order_id} не переставлены ({e}); прежние возвращены.") from e

    def _expect_live(self, m, order_id, sl, tp, tries=3):
        """Запись только что поставленной защиты видна в списке позиции (иначе биржа приняла запрос, но защиты нет)."""
        want = (Decimal(self._price_text(m, sl)) if sl else None, Decimal(self._price_text(m, tp)) if tp else None)
        for attempt in range(tries):
            r = self._record(order_id)
            if r is not None and (r["sl"], r["tp"]) == want:
                return
            if attempt + 1 < tries:
                self._sleep(0.4)
        raise ExchangeError(f"BloFin принял стоп/тейк, но в списке TP/SL позиции их нет или цены другие (позиция {order_id})")

    def _legs_of(self, m, side, entry, amount=None):
        """Позиции входа: entry — id ноги или «id1+id2» (живые из них); без entry — одна позиция стороны (по объёму, иначе самая новая)."""
        if entry is None:
            pos = self._by_order(m, side, None, amount)
            return [pos] if pos else []
        rows = {p["id"]: p for p in self._positions_raw(m["instId"]) if p["inst"] == m["instId"] and (side is None or p["side"] == side)}
        return [rows[i] for i in str(entry).split("+") if i in rows]

    # ---------- вход рыночным ордером ----------
    def _legs_plan(self, m, symbol, contracts, takes):
        """Ноги входа [(контрактов, цена тейка | None, доля %)] и предупреждения: по ноге на тейк (доли — как у тейков), хвост без тейка (доли тейков меньше 100 %) — нога только со стопом."""
        s = self._spec(m)
        parts, warns = self._split_takes(m, symbol, contracts, takes)
        if not parts:
            return [(contracts, None, None)], warns
        legs = [(part, price, share) for price, share, part in parts]
        rest = contracts - sum(part for part, _, _ in legs)
        if rest > 0:
            if rest >= s["min"]:
                legs.append((rest, None, None))
            else:
                legs[-1] = (legs[-1][0] + rest, legs[-1][1], legs[-1][2])
        return legs, warns

    def _open_leg(self, m, side, contracts):
        """Рыночный ордер входа одной ноги. -> {"id", "contracts" (сколько открылось), "price"}; не исполнился — ExchangeError."""
        filled, avg, order_id = self._market_order(m, side, contracts, False, "вход")
        pos = self._by_order(m, side, order_id)
        if pos is not None:
            return {"id": order_id, "contracts": pos["contracts"], "price": pos["entry"] or avg}
        if filled is not None and filled > 0:
            return {"id": order_id, "contracts": filled, "price": avg}
        raise ExchangeError(f"BloFin: вход не исполнился ({m['instId']}, ордер {order_id}) — позиции нет.")

    def open_market(self, symbol, side, notional, leverage=1.0, stop=None, takes=None, own=False):
        self._check_size(notional)
        m = self._market(symbol)
        s = self._spec(m)
        base = self.base_of(symbol)
        ref = self._mark(m)
        self._levels(side, ref, stop, takes)
        lev_req = max(1.0, float(leverage))
        lev = max(1, int(min(lev_req, s["max_lev"])))
        contracts = self._contracts(m, notional / ref)
        if contracts <= 0 or contracts < s["min"]:
            raise ExchangeError(f"Объём {notional:.2f} $ меньше минимального ордера BloFin по {m['instId']}: {text_num(s['min'])} контракта = {text_num(s['min'] * s['cv'])} {base} ≈ {float(s['min'] * s['cv']) * ref:.2f} $.")
        if s["max_market"] is not None and contracts > s["max_market"]:
            raise ExchangeError(f"Объём {notional:.2f} $ ({text_num(contracts)} контрактов) больше лимита рыночного ордера BloFin по {m['instId']}: {text_num(s['max_market'])} контрактов.")
        self._account_mode()
        legs, warns = self._legs_plan(m, symbol, contracts, takes)
        self._log("order_request", kind="open", symbol=symbol, side=side, notional=notional, price=ref, leverage=lev, contracts=text_num(contracts), legs=len(legs), stop=stop, takes=takes)
        lev = self._set_leverage(m, lev, side)
        opened, failed = [], None
        for want, take, share in legs:
            try:
                leg = self._open_leg(m, side, want)
            except (NotConfigured, ExchangeError) as e:
                if not opened:
                    raise
                failed = e                                                          # часть ног уже открыта: защищаем их и сообщаем о недоборе, остальные не открываем
                trade_error("order_fail", e, user=self.user_id, kind="entry_leg", symbol=symbol, side=side, note="нога входа не открылась — остальные уже открыты")
                break
            opened.append({**leg, "take": take, "share": share})
        total = sum(l["contracts"] for l in opened)
        amount = float(total * s["cv"])
        price = float(sum(l["contracts"] * Decimal(str(l["price"] or ref)) for l in opened) / total)
        entry = "+".join(l["id"] for l in opened)
        self._log("order_ok", kind="entry", symbol=symbol, order=entry, filled=amount, price=price, leverage=lev, legs=len(opened))
        placed = self._protect_legs(m, symbol, side, opened, stop)
        out = {"status": "sent", "entry_order": entry, "symbol": symbol, "side": side, "amount": amount, "price": price, "notional": amount * price, "leverage": lev, "margin": amount * price / lev, "orders": placed}
        if lev != int(lev_req) and lev_req != lev:
            out.update(leverage_requested=lev_req, leverage_clamped=True)
        notes = []
        if total < contracts * Decimal("0.999"):
            self._log("partial_fill", "warn", symbol=symbol, wanted=text_num(contracts), filled=text_num(total))
            notes.append(f"исполнено {text_num(total)} из {text_num(contracts)} контрактов (частично)" + (f": {failed}" if failed else ""))
        if len(opened) > 1:
            notes.append(f"вход разделён на {len(opened)} ордера по долям тейков (биржа допускает на ордер одну запись TP/SL)")
        if notes:
            out["note"] = "; ".join(notes)
        if warns:
            out["warn"] = "; ".join(warns)
        return out

    def _protect_legs(self, m, symbol, side, legs, stop):
        """Запись «стоп + тейк ноги» у каждой открытой ноги и проверка по списку TP/SL. -> ордера защиты для ответа входа. Не встало — позиции без защиты не оставляем: закрываем ВСЕ ноги этого входа."""
        s = self._spec(m)
        entry = "+".join(l["id"] for l in legs)
        placed = []
        if stop:
            placed.append({"kind": "stop", "id": self._sid(entry), "price": stop, "amount": float(sum(l["contracts"] for l in legs) * s["cv"])})
        try:
            for l in legs:
                if not (stop or l["take"]):
                    continue
                self._set_record(m, l["id"], stop, l["take"], l["contracts"])
                self._expect_live(m, l["id"], stop, l["take"])
                if l["take"]:
                    placed.append({"kind": "take", "id": self._tid(l["id"], self._price_text(m, l["take"])), "price": l["take"], "share": float(l["share"] or 0), "amount": float(l["contracts"] * s["cv"])})
        except Exception as e:
            trade_error("order_fail", e, user=self.user_id, kind="stop_or_takes", symbol=symbol, side=side, order=entry, note="после входа защита не встала — закрываем позиции входа")
            errors = []
            for l in legs:
                try:
                    self._cancel_all(l["id"])
                    pos = self._by_order(m, side, l["id"])
                    if pos is not None:
                        self._close_order(m, symbol, pos, pos["contracts"])
                except Exception as e2:
                    errors.append(f"{l['id']}: {e2}")
            closed = ("позиция закрыта по рынку" if len(legs) == 1 else "позиции закрыты по рынку") if not errors else f"закрыть не удалось: {'; '.join(errors)}"
            raise ExchangeError(f"Вход выполнен, но стоп/тейки не поставлены ({e}); {closed}.") from e
        return placed

    # ---------- защита уже открытой позиции ----------
    def protect(self, symbol, side, amount, stop=None, takes=None, entry=None, own=False):
        """Стоп и тейк уже открытой позиции (лимитка исполнилась, позиция без защиты): позиция одна, а запись TP/SL на ордер одна — ставятся стоп и ПОСЛЕДНИЙ тейк на всю позицию,
        остальные тейки не ставятся (о чём предупреждение в ответе). Делить уже открытую позицию на ноги нельзя; ноги получаются только при входе рыночным ордером."""
        m = self._market(symbol, closing=True)
        if entry is not None and "+" in str(entry):
            raise ExchangeError("BloFin Copy: защита входа из нескольких ног ставится при самом входе — отдельно её поставить нельзя.")
        pos = self._by_order(m, side, entry, amount) if entry is not None else self._unprotected(m, side, amount)
        if pos is None:
            return {"status": "skipped", "note": "позиции на BloFin нет (или все позиции стороны уже со стопом и тейком) — стоп и тейк не ставились", "symbol": symbol}
        take, warns = None, []
        if takes:
            take = takes[-1][0]
            if len(takes) > 1 or Decimal(str(takes[-1][1])) < Decimal("99.9"):
                warns.append(f"BloFin допускает на позицию одну запись TP/SL: поставлены стоп и один тейк {take:g} на всю позицию, остальные тейки не ставились (частичные тейки работают при входе рыночным ордером)")
        self._log("order_request", kind="protect", symbol=symbol, side=side, amount=amount, order=pos["id"], stop=stop, takes=takes)
        leg = {"id": pos["id"], "contracts": pos["contracts"], "take": take, "share": 100.0 if take else None}
        placed = self._protect_legs(m, symbol, side, [leg], stop)
        self._log("order_ok", kind="protect", symbol=symbol, orders=placed)
        return {"status": "sent", "symbol": symbol, "orders": placed, **({"warn": "; ".join(warns)} if warns else {})}

    def _unprotected(self, m, side, amount=None):
        """Позиция стороны без TP/SL (только что исполнившаяся лимитка); несколько — та, чей объём ближе к amount."""
        rows = [p for p in self._positions_raw(m["instId"]) if p["inst"] == m["instId"] and p["side"] == side and self._record(p["id"]) is None]
        if not rows:
            return None
        if amount:
            want = self._contracts(m, amount)
            return min(rows, key=lambda p: (abs(p["contracts"] - want), -p["created"]))
        return max(rows, key=lambda p: p["created"])

    def live_order_ids(self, symbol):
        m = self._market(symbol, closing=True)
        return {str(o["tpslId"]) for o in self._tpsl_rows(m["instId"])}

    # ---------- перестановка стопа, снятие ----------
    def own_stop(self, symbol, side, amount, price, entry=None):
        """Стоп входа (его ног; без entry — позиции по объёму): прежний стоп заменяется, тейки ног сохраняются. id стопа не меняется: «entry:sl»."""
        m = self._market(symbol, closing=True)
        legs = self._legs_of(m, side, entry, amount)
        if not legs:
            raise ExchangeError("позиции на BloFin нет — стоп не поставлен")
        self._log("order_request", kind="own_stop", symbol=symbol, side=side, orders=[p["id"] for p in legs], stop=price)
        for p in legs:
            rec = self._record(p["id"]) or {"tp": None, "size": None}
            size = min(rec["size"], p["contracts"]) if rec["size"] else p["contracts"]
            self._set_record(m, p["id"], price, rec["tp"], size)
        self._log("order_ok", kind="own_stop", symbol=symbol, stop=price, orders=[p["id"] for p in legs])
        return {"status": "sent", "id": self._sid(str(entry) if entry is not None else legs[0]["id"]), "amount": float(sum(p["contracts"] for p in legs) * self._spec(m)["cv"]), "price": price}

    def cancel_ids(self, symbol, ids):
        """Снимает записи по id: «x:sl» убирает стоп (у входа из нескольких ног «a+b:sl» — у каждой ноги), «x:tp:цена» — тейк ноги; что осталось в записи — ставится заново. -> сколько id снято."""
        want = {str(i) for i in ids if i is not None}
        if not want:
            return 0
        m = self._market(symbol, closing=True)
        cuts = {}
        for i in want:
            head, _, tail = i.partition(":")
            for leg in head.split("+"):
                cuts.setdefault(leg, set()).add(tail)
        removed = set()                                                                # (нога, хвост id), которые действительно сняты
        for leg, tails in cuts.items():
            rec = self._record(leg)
            if rec is None:
                continue
            drop_sl = "sl" in tails and rec["sl"] is not None
            drop_tp = rec["tp"] is not None and f"tp:{text_num(rec['tp'])}" in tails
            if not (drop_sl or drop_tp):
                continue
            try:
                self._set_record(m, leg, None if drop_sl else rec["sl"], None if drop_tp else rec["tp"], rec["size"])
            except Exception as e:
                raise ExchangeError(f"TP/SL позиции {leg}: лишнее снять не удалось ({e}) — проверьте стоп и тейк на BloFin!") from e
            if drop_sl:
                removed.add((leg, "sl"))
            if drop_tp:
                removed.add((leg, f"tp:{text_num(rec['tp'])}"))
        n = sum(1 for i in want if any((leg, i.partition(":")[2]) in removed for leg in i.partition(":")[0].split("+")))
        self._log("order_ok", kind="cancel_ids", symbol=symbol, asked=len(want), removed=n)
        return n

    def _side_rows(self, m, side):
        return [p for p in self._positions_raw(m["instId"]) if p["inst"] == m["instId"] and (side is None or p["side"] == side)]

    def stop_prices(self, symbol, side):
        m = self._market(symbol, closing=True)
        return sorted({p for p in (self._trigger(o) or 0.0 for o in self._stops(m, side)) if p > 0})

    def clear_stops(self, symbol, side):
        m = self._market(symbol, closing=True)
        n = 0
        for p in self._side_rows(m, side):
            rec = self._record(p["id"])
            if rec and rec["sl"]:
                self._set_record(m, p["id"], None, rec["tp"], rec["size"])
                n += 1
        self._log("order_ok", kind="clear_stops", symbol=symbol, removed=n)
        return n

    def clear_orders(self, symbol, side):
        """Снимает все TP/SL позиций стороны (у copy trading есть только они: reduce-only ордеров нет)."""
        m = self._market(symbol, closing=True)
        n = 0
        for p in self._side_rows(m, side):
            rec = self._record(p["id"])
            if rec:
                self._cancel_all(p["id"])
                n += int(rec["sl"] is not None) + int(rec["tp"] is not None)
        self._log("order_ok", kind="clear_orders", symbol=symbol, removed=n)
        return n

    def set_stop(self, symbol, side, price):
        """Переставляет стоп у ВСЕХ позиций стороны по контракту; тейк каждой позиции сохраняется (позиции без записи получают стоп на весь объём)."""
        m = self._market(symbol, closing=True)
        rows = self._side_rows(m, side)
        if not rows:
            return {"status": "skipped", "note": "позиции на BloFin нет — стоп не переставлялся", "symbol": symbol}
        self._log("order_request", kind="move_stop", symbol=symbol, side=side, orders=[p["id"] for p in rows], stop=price)
        removed = 0
        for p in rows:
            rec = self._record(p["id"]) or {"sl": None, "tp": None, "size": None}
            removed += int(rec["sl"] is not None)
            size = min(rec["size"], p["contracts"]) if rec["size"] else p["contracts"]
            self._set_record(m, p["id"], price, rec["tp"], size)
        self._log("order_ok", kind="move_stop", symbol=symbol, stop=price, removed_old=removed, orders=[p["id"] for p in rows])
        return {"status": "sent", "symbol": symbol, "stop": price, "removed_old": removed, "order": ",".join(p["id"] for p in rows)}

    def _shrink(self, m, order_id, left):
        """После частичного закрытия запись TP/SL не должна быть больше остатка позиции: пересоздаём её на остаток (не вышло — только в журнал, позиция остаётся под прежней записью)."""
        try:
            rec = self._record(order_id)
            if rec and rec["size"] and rec["size"] > left:
                self._set_record(m, order_id, rec["sl"], rec["tp"], left)
        except Exception as e:                                                    # noqa: BLE001
            self._log("tpsl_shrink_failed", "warn", order=order_id, error=str(e)[:200])

    # ---------- закрытие ----------
    def _close_order(self, m, symbol, pos, contracts):
        """Закрывает contracts контрактов позиции по ордеру (её подписчики закрываются пропорционально). Исполнение проверяется по самой позиции."""
        s = self._spec(m)
        contracts = min(Decimal(contracts), pos["contracts"])
        if contracts <= 0 or (contracts < s["min"] and contracts < pos["contracts"]):
            return {"status": "skipped", "note": "закрываемая часть меньше минимального ордера биржи", "symbol": symbol}
        self._log("order_request", kind="close", symbol=symbol, side=pos["side"], order=pos["id"], contracts=text_num(contracts))
        self._post(f"{CP}/trade/close-position-by-order", self._with_broker({"orderId": pos["id"], "size": text_num(contracts)}), "закрытие позиции")
        left = pos["contracts"]
        for attempt in range(5):
            cur = self._by_order(m, pos["side"], pos["id"])
            left = cur["contracts"] if cur else Decimal(0)
            if pos["contracts"] - left >= contracts * Decimal("0.999") or attempt == 4:
                break
            self._sleep(0.4)
        closed = pos["contracts"] - left
        if closed <= 0:
            raise ExchangeError(f"BloFin: закрытие не исполнилось ({m['instId']}, позиция {pos['id']}) — позиция осталась открытой.")
        if closed < contracts * Decimal("0.999"):
            raise ExchangeError(f"BloFin: закрыто {text_num(closed)} из {text_num(contracts)} контрактов позиции {pos['id']} — остаток остался открытым.")
        if left > 0:
            self._shrink(m, pos["id"], left)
        self._log("order_ok", kind="close", symbol=symbol, order=pos["id"], closed=float(closed * s["cv"]))
        return {"status": "sent", "symbol": symbol, "closed": float(closed * s["cv"]), "order": pos["id"]}

    def close_market(self, symbol, side, share=1.0):
        """Закрывает долю share КАЖДОЙ позиции стороны по контракту (подписчики закрываются пропорционально). Без стороны (тестовая позиция) — единственную открытую сторону."""
        m = self._market(symbol, closing=True)
        rows = self._side_rows(m, None)
        if not side:
            sides = {p["side"] for p in rows}
            if len(sides) > 1:
                return {"status": "skipped", "note": f"по {m['instId']} открыты и лонг, и шорт — укажите сторону (закройте нужную позицию в мониторинге)", "symbol": symbol}
            side = next(iter(sides), None)
        mine = [p for p in rows if p["side"] == side] if side else []
        if not mine:
            other = sorted({p["side"] for p in rows})
            return {"status": "skipped", "note": (f"на бирже позиция {other[0]}, а закрывать нужно {side} — не трогаю" if other and side else "позиции на BloFin нет — закрывать нечего"), "symbol": symbol}
        part = min(1.0, max(0.0, float(share)))
        lot = self._spec(m)["lot"]
        closed, orders, errors = 0.0, [], []
        for p in sorted(mine, key=lambda x: x["created"]):
            want = p["contracts"] if part >= 0.999 else round_step(p["contracts"] * Decimal(str(part)), lot, ROUND_DOWN)
            try:
                res = self._close_order(m, symbol, p, want)
            except (NotConfigured, ExchangeError) as e:
                errors.append(str(e))
                continue
            if res.get("status") == "sent":
                closed += res["closed"]
                orders.append(res["order"])
                if part >= 0.999:                                                  # позиция закрыта целиком — её TP/SL больше не нужны (обычно биржа убирает их сама)
                    try:
                        self._cancel_all(p["id"])
                    except (NotConfigured, ExchangeError) as e:
                        self._log("clear_after_close_failed", "warn", symbol=symbol, order=p["id"], error=str(e)[:200])
        if errors and not orders:
            raise ExchangeError("; ".join(errors))
        if errors:
            raise ExchangeError(f"закрыто {len(orders)} из {len(mine)} позиций, остальные не закрылись: {'; '.join(errors)}")
        if not orders:
            return {"status": "skipped", "note": "закрываемая часть меньше минимального ордера биржи", "symbol": symbol}
        return {"status": "sent", "symbol": symbol, "closed": closed, "order": ",".join(orders)}

    def close_amount(self, symbol, side, amount, entry=None):
        """Закрывает amount (базовых единиц) ЭТОГО входа (entry — id ноги или «id1+id2»: ноги закрываются по очереди); без entry — позиций стороны, начиная с самой новой."""
        m = self._market(symbol, closing=True)
        want = self._contracts(m, amount)
        if entry is not None:
            rows = self._legs_of(m, side, entry)
            if not rows:
                return {"status": "skipped", "note": "позиции этого входа на BloFin нет — закрывать нечего", "symbol": symbol}
        else:
            rows = sorted(self._side_rows(m, side), key=lambda p: -p["created"])
            if not rows:
                return {"status": "skipped", "note": "позиции на BloFin нет — закрывать нечего", "symbol": symbol}
        closed, orders = 0.0, []
        for p in rows:
            if want <= 0:
                break
            res = self._close_order(m, symbol, p, min(want, p["contracts"]))
            if res.get("status") == "sent":
                closed += res["closed"]
                orders.append(res["order"])
                want -= min(want, p["contracts"])
        return {"status": "sent", "symbol": symbol, "closed": closed, "order": ",".join(orders)} if orders else {"status": "skipped", "note": "закрываемая часть меньше минимального ордера биржи", "symbol": symbol}

    def close_all(self):
        """Аварийно: все висящие ордера снимаются, TP/SL и позиции закрываются по одной (подписчики закрываются пропорционально)."""
        closed, errors, cancelled = [], [], 0
        self._log("close_all_start", "warn")
        try:
            resting = self._resting_rows()
        except (NotConfigured, ExchangeError) as e:
            resting = []
            errors.append(f"ордера счёта: {e}")
        for o in resting:
            m = self._market_of(o.get("instId"))
            try:
                if m is not None:
                    cancelled += self._cancel_resting(m, o.get("orderId"))
            except (NotConfigured, ExchangeError) as e:
                errors.append(f"{o.get('instId')}: ордер не снят — {e}")
        try:
            rows = self._positions_raw()
        except (NotConfigured, ExchangeError) as e:
            rows = []
            errors.append(f"состояние счёта: {e}")
        for p in rows:
            m = self._market_of(p["inst"])
            symbol = f"{str(p['inst']).split('-')[0]}/{SETTLE}:{SETTLE}"
            if m is None:
                errors.append(f"{p['inst']}: контракт не найден среди рынков BloFin")
                continue
            try:
                self._cancel_all(p["id"])
                cancelled += 1
            except (NotConfigured, ExchangeError) as e:
                errors.append(f"{p['inst']}: TP/SL не сняты — {e}")
            try:
                r = self._close_order(m, symbol, p, p["contracts"])
                closed.append({"symbol": symbol, "side": p["side"], "size": float(p["contracts"] * self._spec(m)["cv"]), "status": r.get("status", "sent")})
            except (NotConfigured, ExchangeError) as e:
                errors.append(f"{symbol}: {e}")
        self._log("close_all_done", "warn", closed=len(closed), cancelled=cancelled, errors=errors)
        return {"closed": closed, "cancelled": cancelled, "errors": errors}
