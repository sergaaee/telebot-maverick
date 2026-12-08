"""BloFin Copy Trading: торговля с API-ключа СЧЁТА ЛИДЕРА-ТРЕЙДЕРА (copy trading), а не личного фьючерсного счёта (https://docs.blofin.com → Copy Trading).

Сделки лидера копируют подписчики: открыл позицию — открывается у них, закрыл — закрывается пропорционально. Поэтому здесь всё осторожнее, чем у личного счёта.

Чем copy trading отличается от личного счёта на уровне API (описание — в документации BloFin, раздел Copy Trading):
 * свои пути /api/v1/copytrading/*; ключ создаётся для copy trading и личными эндпоинтами не пользуется (и наоборот);
 * только USDT-контракты из списка GET /copytrading/instruments (не любой контракт биржи доступен лидеру);
 * позиции ведутся «ПО ОРДЕРУ»: каждый ордер входа — отдельная позиция со своим orderId, их по одному контракту и стороне может быть сколько угодно, и каждая живёт сама по себе
   (у каждой свой стоп, тейки и закрытие). Это и есть «multi-mode»: конфиги с разными направлениями и несколько входов одного конфига друг друга не трогают;
 * ордер: instId, marginMode, positionSide, side, orderType (market / limit / fok / ioc), size в контрактах, price (только для лимитных); reduceOnly и clientOrderId у copy trading нет;
 * стоп и тейки: POST /trade/place-tpsl-by-order {orderId, tpTriggerPrice, slTriggerPrice, size (-1 — вся позиция)}; в ответе идентификатора НЕТ, а снять можно только ВСЕ TP/SL позиции сразу
   (POST /trade/cancel-tpsl-by-order {orderId}). Поэтому идентификаторы здесь составные: «orderId:sl» — стоп позиции, «orderId:tp:цена» — её тейк; чтобы убрать один из них, адаптер читает
   список TP/SL позиции (GET /trade/pending-tpsl-by-order), снимает всё и сразу ставит заново то, что должно остаться (сначала стоп);
 * закрытие: POST /trade/close-position-by-order {orderId, size} — закрывает ровно эту позицию (её подписчики закрываются пропорционально);
 * ордеров по id (order-detail) нет: исполнение ищется в висящих ордерах, в позиции по ордеру и в истории ордеров.

ВАЖНО: код проверен на имитации API (по описанию из документации); на живом счёте лидера он не запускался. Тестовая позиция в /monitor на счёте лидера будет скопирована подписчиками —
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
    def _tpsl_records(self, order_id):
        rows = self._get(f"{CP}/trade/pending-tpsl-by-order", {"orderId": str(order_id)}, "TP/SL позиции") or []
        return [r for r in (rows if isinstance(rows, list) else [rows]) if isinstance(r, dict) and str(r.get("state") or "live") in ("live", "effective")]

    @staticmethod
    def _entries(records):
        """Записи TP/SL -> логические строки [{"kind": stop|take, "price": Decimal, "size": Decimal | None (вся позиция)}]. Запись сразу с тейком и стопом даёт две строки."""
        out = []
        for r in records:
            size = _d(r.get("size"))
            size = None if size is None or size < 0 else size
            sl, tp = _d(r.get("slTriggerPrice")), _d(r.get("tpTriggerPrice"))
            if sl and sl > 0:
                out.append({"kind": "stop", "price": sl, "size": None})                       # стоп — всегда на всю позицию: размер при перестановке берётся заново (позиция могла уменьшиться)
            if tp and tp > 0:
                out.append({"kind": "take", "price": tp, "size": size})
        return out

    @staticmethod
    def _eid(order_id, e):
        """Идентификатор TP/SL позиции (у биржи его нет): стоп — «orderId:sl», тейк — «orderId:tp:цена»."""
        return f"{order_id}:sl" if e["kind"] == "stop" else f"{order_id}:tp:{text_num(e['price'])}"

    def _tpsl_rows(self, inst_id=None):
        """TP/SL всех позиций в виде строк, какими их читает базовый адаптер: instId, tpslId (составной), side — сторона ЗАКРЫВАЮЩЕГО ордера, триггеры, размер."""
        out = []
        for p in self._positions_raw(inst_id):
            for r in self._tpsl_records(p["id"]):
                for e in self._entries([r]):
                    out.append({"instId": p["inst"], "orderId": p["id"], "tpslId": self._eid(p["id"], e), "side": "sell" if p["side"] == "long" else "buy",
                                "size": "-1" if e["size"] is None else text_num(e["size"]), "slTriggerPrice": text_num(e["price"]) if e["kind"] == "stop" else None,
                                "tpTriggerPrice": text_num(e["price"]) if e["kind"] == "take" else None, "createTime": r.get("createTime")})
        return out

    def _whole_size(self, m, order_id):
        """Сколько контрактов позиции сейчас можно закрыть (для стопа «на всю позицию»). None — позиция не нашлась."""
        pos = next((p for p in self._positions_raw(m["instId"], order_id) if p["id"] == str(order_id)), None)
        return pos["contracts"] if pos else None

    def _tpsl_order(self, m, order_id, kind, contracts, price, whole=None):
        """Стоп / тейк позиции: contracts — число контрактов (None — вся позиция: берём её текущий размер; в документации для этого «-1», но живая биржа отвечает на него
        «Amount of contracts must be positive integer» [200051] — «-1» остаётся запасным вариантом, если размер позиции узнать не удалось или биржа не приняла явный). -> составной id.
        whole — размер позиции, если он уже известен (иначе читается с биржи)."""
        trig = self._price_text(m, price)
        what = "стоп" if kind == "stop" else "тейк"
        key = "slTriggerPrice" if kind == "stop" else "tpTriggerPrice"
        sizes = [text_num(contracts)] if contracts is not None else []
        if contracts is None:
            size = whole if whole is not None else self._whole_size(m, order_id)
            sizes = ([text_num(size)] if size else []) + ["-1"]
        first = None
        for size in sizes:
            try:
                self._post(f"{CP}/trade/place-tpsl-by-order", self._with_broker({"orderId": str(order_id), "size": size, key: trig}), what)
                break
            except BlofinError as e:
                first = first or e
                if size == sizes[-1]:
                    raise first
        return self._eid(order_id, {"kind": kind, "price": Decimal(trig)})

    def _cancel_all(self, order_id):
        """Снимает ВСЕ TP/SL позиции (у биржи нет снятия по одной записи). Нечего снимать — не ошибка."""
        try:
            self._post(f"{CP}/trade/cancel-tpsl-by-order", {"orderId": str(order_id)}, "снятие TP/SL")
        except BlofinError as e:
            if e.code in NOT_FOUND_CODES or not self._tpsl_records(order_id):
                return
            raise

    def _replace(self, m, order_id, entries):
        """Ставит заново записи entries (стоп — первым: позиция должна быть защищена раньше всего). Не вышло — исключение с пояснением."""
        done = []
        for e in sorted(entries, key=lambda x: x["kind"] != "stop"):
            self._tpsl_order(m, order_id, e["kind"], e["size"], float(e["price"]))
            done.append(e)
        return done

    def _rewrite(self, m, order_id, keep, new_stop=None):
        """Новый набор TP/SL позиции: keep (+ новый стоп вместо прежних). Нечего менять местами — только ставит; иначе снимает всё и ставит заново (стоп первым). Не вышло — пробует вернуть прежнее."""
        old = self._entries(self._tpsl_records(order_id))
        if new_stop is not None and not any(e["kind"] == "stop" for e in old) and not any(e not in keep for e in old):
            self._tpsl_order(m, order_id, "stop", None, new_stop)                # стопа не было — просто добавляем, ничего не снимая
            return
        if old:
            self._cancel_all(order_id)
        want = ([{"kind": "stop", "price": Decimal(str(new_stop)), "size": None}] if new_stop is not None else []) + list(keep)
        try:
            self._replace(m, order_id, want)
        except Exception as e:
            try:
                self._replace(m, order_id, old)
            except Exception as e2:
                raise ExchangeError(f"TP/SL позиции {order_id} сняты, а новые не встали ({e}); прежние вернуть не удалось ({e2}) — позиция БЕЗ защиты, поставьте стоп на BloFin вручную!") from e
            raise ExchangeError(f"TP/SL позиции {order_id} не переставлены ({e}); прежние возвращены.") from e

    def _protect(self, m, symbol, side, contracts, stop, takes, own=False, entry=None):
        """Стоп (на всю позицию входа) и тейки (долями входа) — записи TP/SL этой позиции по ордеру. После постановки читаем список и убеждаемся, что всё встало.
        Не встало — позицию без защиты не оставляем: закрываем её по ордеру (только эту позицию)."""
        s = self._spec(m)
        order_id = entry
        if order_id is None:
            cand = self._by_order(m, side, None, float(contracts * s["cv"]))
            order_id = cand["id"] if cand else None
        if order_id is None:
            raise ExchangeError("BloFin: не удалось определить позицию (orderId) для стопа и тейков")
        placed = []
        parts, warns = self._split_takes(m, symbol, contracts, takes)
        try:
            if stop:
                placed.append({"kind": "stop", "id": self._tpsl_order(m, order_id, "stop", None, stop, whole=contracts), "price": stop, "amount": float(contracts * s["cv"])})
            for price, share, part in parts:
                placed.append({"kind": "take", "id": self._tpsl_order(m, order_id, "take", part, price), "price": price, "share": float(share), "amount": float(part * s["cv"])})
            self._expect_live(order_id, [x["id"] for x in placed])
        except Exception as e:
            trade_error("order_fail", e, user=self.user_id, kind="stop_or_takes", symbol=symbol, side=side, order=order_id, note="после входа защита не встала — закрываем позицию")
            try:
                self._cancel_all(order_id)
                pos = self._by_order(m, side, order_id)
                if pos is not None:
                    self._close_order(m, symbol, pos, pos["contracts"])
                closed = "позиция закрыта по рынку"
            except Exception as e2:
                closed = f"закрыть не удалось: {e2}"
            raise ExchangeError(f"Вход выполнен, но стоп/тейки не поставлены ({e}); {closed}.") from e
        return placed, warns

    def _expect_live(self, order_id, ids, tries=3):
        """Все ли только что поставленные TP/SL видны в списке позиции (иначе биржа приняла запрос, но защиты нет)."""
        missing = list(ids)
        for attempt in range(tries):
            live = {self._eid(order_id, e) for e in self._entries(self._tpsl_records(order_id))}
            missing = [i for i in ids if i not in live]
            if not missing:
                return
            if attempt + 1 < tries:
                self._sleep(0.4)
        raise ExchangeError(f"BloFin принял стоп/тейки, но в списке TP/SL позиции их нет: {', '.join(missing)}")

    def protect(self, symbol, side, amount, stop=None, takes=None, entry=None):
        m = self._market(symbol, closing=True)
        pos = self._by_order(m, side, entry, amount) if entry is not None else self._unprotected(m, side, amount)
        if pos is None:
            return {"status": "skipped", "note": "позиции на BloFin нет (или все позиции стороны уже со стопом и тейками) — стоп и тейки не ставились", "symbol": symbol}
        self._log("order_request", kind="protect", symbol=symbol, side=side, amount=amount, order=pos["id"], stop=stop, takes=takes)
        placed, warns = self._protect(m, symbol, side, pos["contracts"], stop, takes, entry=pos["id"])
        self._log("order_ok", kind="protect", symbol=symbol, orders=placed)
        return {"status": "sent", "symbol": symbol, "orders": placed, **({"warn": "; ".join(warns)} if warns else {})}

    def _unprotected(self, m, side, amount=None):
        """Позиция стороны без TP/SL (только что исполнившаяся лимитка); несколько — та, чей объём ближе к amount."""
        rows = [p for p in self._positions_raw(m["instId"]) if p["inst"] == m["instId"] and p["side"] == side and not self._tpsl_records(p["id"])]
        if not rows:
            return None
        if amount:
            want = self._contracts(m, amount)
            return min(rows, key=lambda p: (abs(p["contracts"] - want), -p["created"]))
        return max(rows, key=lambda p: p["created"])

    def live_order_ids(self, symbol):
        m = self._market(symbol, closing=True)
        return {str(o["tpslId"]) for o in self._tpsl_rows(m["instId"])}

    def own_stop(self, symbol, side, amount, price, entry=None):
        """Стоп позиции по ордеру (прежний стоп этой позиции заменяется, тейки сохраняются). id стопа не меняется: «orderId:sl»."""
        m = self._market(symbol, closing=True)
        pos = self._by_order(m, side, entry, amount)
        if pos is None:
            raise ExchangeError("позиции на BloFin нет — стоп не поставлен")
        self._log("order_request", kind="own_stop", symbol=symbol, side=side, order=pos["id"], contracts=text_num(pos["contracts"]), stop=price)
        keep = [e for e in self._entries(self._tpsl_records(pos["id"])) if e["kind"] == "take"]
        self._rewrite(m, pos["id"], keep, new_stop=price)
        self._log("order_ok", kind="own_stop", symbol=symbol, stop=price, order=pos["id"])
        return {"status": "sent", "id": self._eid(pos["id"], {"kind": "stop"}), "amount": float(pos["contracts"] * self._spec(m)["cv"]), "price": price}

    def cancel_ids(self, symbol, ids):
        want = {str(i) for i in ids if i is not None}
        if not want:
            return 0
        m = self._market(symbol, closing=True)
        live = {str(o["tpslId"]) for o in self._tpsl_rows(m["instId"])}
        kill = want & live
        n = 0
        for order_id in sorted({i.split(":")[0] for i in kill}):
            entries = self._entries(self._tpsl_records(order_id))
            keep = [e for e in entries if self._eid(order_id, e) not in kill]
            self._cancel_all(order_id)
            if keep:
                try:
                    self._replace(m, order_id, keep)
                except Exception as e:
                    raise ExchangeError(f"TP/SL позиции {order_id}: лишние сняты, а оставшиеся не поставлены заново ({e}) — проверьте стоп и тейки на BloFin!") from e
            n += len([i for i in kill if i.split(":")[0] == order_id])
        self._log("order_ok", kind="cancel_ids", symbol=symbol, asked=len(want), removed=n)
        return n

    def _side_rows(self, m, side):
        return [p for p in self._positions_raw(m["instId"]) if p["inst"] == m["instId"] and (side is None or p["side"] == side)]

    def stop_prices(self, symbol, side):
        m = self._market(symbol, closing=True)
        return sorted({p for p in (self._trigger(o) or 0.0 for o in self._stops(m, side)) if p > 0})

    def clear_stops(self, symbol, side):
        m = self._market(symbol, closing=True)
        n = self.cancel_ids(symbol, [o["tpslId"] for o in self._stops(m, side)])
        self._log("order_ok", kind="clear_stops", symbol=symbol, removed=n)
        return n

    def clear_orders(self, symbol, side):
        """Снимает все TP/SL позиций стороны (у copy trading есть только они: reduce-only ордеров нет)."""
        m = self._market(symbol, closing=True)
        n = 0
        for p in self._side_rows(m, side):
            had = len(self._tpsl_records(p["id"]))
            self._cancel_all(p["id"])
            n += had
        self._log("order_ok", kind="clear_orders", symbol=symbol, removed=n)
        return n

    def set_stop(self, symbol, side, price):
        """Переставляет стоп у ВСЕХ позиций стороны по контракту; тейки каждой позиции сохраняются."""
        m = self._market(symbol, closing=True)
        rows = self._side_rows(m, side)
        if not rows:
            return {"status": "skipped", "note": "позиции на BloFin нет — стоп не переставлялся", "symbol": symbol}
        self._log("order_request", kind="move_stop", symbol=symbol, side=side, orders=[p["id"] for p in rows], stop=price)
        removed = 0
        for p in rows:
            old = self._entries(self._tpsl_records(p["id"]))
            removed += len([e for e in old if e["kind"] == "stop"])
            self._rewrite(m, p["id"], [e for e in old if e["kind"] == "take"], new_stop=price)
        self._log("order_ok", kind="move_stop", symbol=symbol, stop=price, removed_old=removed, orders=[p["id"] for p in rows])
        return {"status": "sent", "symbol": symbol, "stop": price, "removed_old": removed, "order": ",".join(p["id"] for p in rows)}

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
        """Закрывает amount (базовых единиц) ЭТОЙ позиции (entry — id входа); без entry — позиций стороны, начиная с самой новой."""
        m = self._market(symbol, closing=True)
        want = self._contracts(m, amount)
        if entry is not None:
            pos = self._by_order(m, side, entry)
            if pos is None:
                return {"status": "skipped", "note": "позиции этого входа на BloFin нет — закрывать нечего", "symbol": symbol}
            return self._close_order(m, symbol, pos, min(want, pos["contracts"]))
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
