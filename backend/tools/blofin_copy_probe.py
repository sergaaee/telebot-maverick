"""Проба API BloFin Copy Trading: показывает СЫРЫЕ ответы биржи на ордера, позиции и TP/SL — чтобы сверить код бота с настоящим форматом.

Ключи берутся из переменных окружения (не из аргументов — они не попадают в историю команд и в чат):

    export BLOFIN_KEY=...  BLOFIN_SECRET=...  BLOFIN_PASSPHRASE=...
    cd backend
    python -m tools.blofin_copy_probe                      # безопасно: читает настройки и ставит лимитный ордер далеко от рынка (не исполнится) и сразу отменяет
    python -m tools.blofin_copy_probe --inst XAU-USDT      # другой контракт (из списка Copy Trading вашего счёта)
    python -m tools.blofin_copy_probe --market             # + РЕАЛЬНЫЙ рыночный ордер минимального размера и его закрытие (подписчики лидера скопируют сделку!)
    python -m tools.blofin_copy_probe --market --tpsl      # + стоп по ордеру на позицию, чтение и снятие записей TP/SL
    python -m tools.blofin_copy_probe --matrix             # РЕАЛЬНЫЕ мини-позиции: что биржа позволяет с TP/SL одной позиции (стоп+тейк вместе, несколько записей, частичные размеры)
    python -m tools.blofin_copy_probe --matrix-contract    # то же для TP/SL «по контракту» (place-tpsl-by-contract): несколько частичных тейков, снятие по одному

Весь вывод (в нём нет ни ключа, ни секрета, ни passphrase) можно присылать целиком. Адрес API — BLOFIN_API_URL (по умолчанию боевая сеть; у Copy Trading демо нет).
"""
import argparse
import json
import os
import sys
import time
import uuid
from decimal import Decimal
from urllib.parse import urlencode

from app.blofin import URLS, _requests_transport, round_step, sign, text_num

CP = "/api/v1/copytrading"


def find_id(payload, keys=("orderId", "order_id", "ordId")):
    """Первый встреченный id в ответе (в документации data[0].orderId; на случай другой формы смотрим и другие имена; keys — какие поля считать id)."""
    if isinstance(payload, dict):
        for k in keys:
            if payload.get(k) not in (None, ""):
                return str(payload[k])
        for v in payload.values():
            hit = find_id(v, keys)
            if hit:
                return hit
    elif isinstance(payload, list):
        for v in payload:
            hit = find_id(v, keys)
            if hit:
                return hit
    return None


class Probe:
    def __init__(self, key, secret, passphrase, base_url=None, transport=None, out=print, now=time.time):
        self.key, self.secret, self.passphrase = key, secret, passphrase
        self.base = (base_url or os.getenv("BLOFIN_API_URL") or URLS["live"]).rstrip("/")
        self.transport, self.out, self.now = transport or _requests_transport, out, now

    def call(self, title, method, path, params=None, body=None, private=True):
        query = urlencode({k: v for k, v in (params or {}).items() if v not in (None, "")})
        request_path = path + (f"?{query}" if query else "")
        body_text = "" if body is None else json.dumps(body)
        headers = {"Accept": "application/json", **({"Content-Type": "application/json"} if body is not None else {})}
        if private:
            ts, nonce = str(int(self.now() * 1000)), uuid.uuid4().hex
            headers.update({"ACCESS-KEY": self.key, "ACCESS-SIGN": sign(self.secret, request_path, method, ts, nonce, body_text), "ACCESS-TIMESTAMP": ts, "ACCESS-NONCE": nonce,
                            "ACCESS-PASSPHRASE": self.passphrase})
        try:
            status, payload, _ = self.transport(method, self.base + request_path, headers, body_text, 20)
        except Exception as e:                                                            # noqa: BLE001 — проба: показываем сбой и идём дальше
            status, payload = None, {"сбой запроса": f"{type(e).__name__}: {e}"}
        self.out(f"\n=== {title}\n{method} {request_path}" + (f"\nтело: {body_text}" if body_text else "") + f"\nHTTP {status}\n{json.dumps(payload, ensure_ascii=False, indent=2)}")
        return status, payload


def rows_of(payload):
    data = payload.get("data") if isinstance(payload, dict) else None
    return [r for r in (data if isinstance(data, list) else [data]) if isinstance(r, dict)]


def run(p, inst="BTC-USDT", market=False, tpsl=False, confirm=lambda text: False):
    out = p.out
    p.call("настройки счёта (роль лидера: roleType 1)", "GET", f"{CP}/config")
    p.call("баланс копи-счёта", "GET", f"{CP}/account/balance")
    _, mode_resp = p.call("режим позиций", "GET", f"{CP}/account/position-mode")
    mode = next((r.get("positionMode") for r in rows_of(mode_resp) if r.get("positionMode")), None)
    hedge = mode == "long_short_mode"
    _, lst = p.call("контракты, доступные лидеру", "GET", f"{CP}/instruments")
    _, spec_resp = p.call(f"параметры контракта {inst} (публично)", "GET", "/api/v1/market/instruments", {"instId": inst}, private=False)
    _, mark_resp = p.call(f"цена {inst} (публично)", "GET", "/api/v1/market/mark-price", {"instId": inst}, private=False)
    spec = next(iter(rows_of(spec_resp)), None)
    mark = next((r.get("markPrice") for r in rows_of(mark_resp) if r.get("markPrice")), None)
    if not spec or not mark:
        out("\nНе удалось прочитать параметры контракта или цену — дальше не иду.")
        return 1
    tick, size = Decimal(str(spec.get("tickSize") or "0.1")), text_num(spec.get("minSize") or "1")
    far = text_num(round_step(Decimal(str(mark)) * Decimal("0.5"), tick))                 # лимитная покупка вдвое ниже рынка: не исполнится
    ps = "long" if hedge else "net"
    base = {"instId": inst, "marginMode": os.getenv("BLOFIN_MARGIN_MODE") or "isolated", "positionSide": ps}
    out(f"\nРежим позиций: {mode}; контракт {inst}: мин. размер {size}, шаг цены {tick}, цена {mark}; лимитный ордер на покупку по {far}.")

    status, placed = p.call("1. ЛИМИТНЫЙ ордер далеко от рынка (не исполнится)", "POST", f"{CP}/trade/place-order", body={**base, "side": "buy", "orderType": "limit", "price": far, "size": size})
    _, pending = p.call("активные ордера", "GET", f"{CP}/trade/orders-pending", {"instId": inst})
    order_id = find_id(placed) or find_id(pending)
    out(f"\nid ордера: {order_id or 'НЕ НАЙДЕН'} (из ответа на ордер: {find_id(placed) or 'нет'})")
    if order_id:
        p.call("2. отмена ордера", "POST", f"{CP}/trade/cancel-order", body={"orderId": order_id})
    else:
        out("Ордер мог остаться на бирже — проверьте и отмените его в BloFin вручную.")

    if not market:
        out("\nГотово (безопасная часть). Рыночный ордер и TP/SL: добавьте --market [--tpsl].")
        return 0
    if not confirm(f"Откроется РЕАЛЬНАЯ позиция {inst} (лонг, {size} контр.) и сразу закроется. Подписчики лидера скопируют обе сделки. Продолжить?"):
        out("\nОтменено: рыночный ордер не отправлялся.")
        return 0
    _, before = p.call("позиции по ордерам до входа", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "limit": "20"})
    seen = {str(r.get("orderId")) for r in rows_of(before)}
    pos_id = None
    try:
        _, placed = p.call("3. РЫНОЧНЫЙ ордер", "POST", f"{CP}/trade/place-order", body={**base, "side": "buy", "orderType": "market", "size": size})
        _, after = p.call("позиции по ордерам после входа", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "limit": "20"})
        fresh = [r for r in rows_of(after) if str(r.get("orderId")) not in seen]
        pos_id = find_id(placed) or (str(fresh[0].get("orderId")) if len(fresh) == 1 else None)
        out(f"\nid позиции: {pos_id or 'НЕ НАЙДЕН'} (в ответе на ордер: {find_id(placed) or 'нет'}; новых позиций: {len(fresh)})")
        if pos_id and tpsl:
            stop = text_num(round_step(Decimal(str(mark)) * Decimal("0.5"), tick))
            st, resp = p.call("4. СТОП по ордеру, размер -1 (так «вся позиция» описана в документации)", "POST", f"{CP}/trade/place-tpsl-by-order", body={"orderId": pos_id, "slTriggerPrice": stop, "size": "-1"})
            if not (st == 200 and isinstance(resp, dict) and str(resp.get("code")) == "0"):          # живая биржа -1 не принимает (200051): бот ставит стоп явным размером позиции
                p.call("4б. СТОП по ордеру, размер = вся позиция явным числом", "POST", f"{CP}/trade/place-tpsl-by-order", body={"orderId": pos_id, "slTriggerPrice": stop, "size": size})
            top = text_num(round_step(Decimal(str(mark)) * Decimal("1.5"), tick))
            p.call("5. ТЕЙК по ордеру (только тейк, часть позиции)", "POST", f"{CP}/trade/place-tpsl-by-order", body={"orderId": pos_id, "tpTriggerPrice": top, "size": size})
            p.call("записи TP/SL позиции", "GET", f"{CP}/trade/pending-tpsl-by-order", {"orderId": pos_id})
            p.call("6. снятие всех записей TP/SL позиции", "POST", f"{CP}/trade/cancel-tpsl-by-order", body={"orderId": pos_id})
            p.call("записи TP/SL после снятия", "GET", f"{CP}/trade/pending-tpsl-by-order", {"orderId": pos_id})
    finally:
        if pos_id:                                                                           # позицию в любом случае закрываем
            _, cur = p.call("позиция перед закрытием", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "orderId": pos_id})
            row = next((r for r in rows_of(cur) if str(r.get("orderId")) == pos_id), None) or {}
            left = text_num(str(row.get("availablePositions") or row.get("positions") or size).lstrip("-"))
            p.call("7. закрытие позиции по ордеру", "POST", f"{CP}/trade/close-position-by-order", body={"orderId": pos_id, "size": left})
            p.call("позиции после закрытия", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "limit": "20"})
        else:
            out("\nПозиция могла открыться, а её id не найден — проверьте и закройте её в BloFin вручную.")
    out("\nГотово. Пришлите весь вывод целиком.")
    return 0


def matrix(p, inst="BTC-USDT", confirm=lambda text: False):
    """Что биржа позволяет с TP/SL одной позиции по ордеру. Открывает две минимальные позиции (две и один лот) и пробует: стоп отдельно, тейк отдельно, стоп и тейк одной записью,
    вторую запись, запись на часть позиции, частичное закрытие под записью, записи у соседней позиции. В конце всё снимается и закрывается. Каждый шаг печатается сырым ответом биржи."""
    out = p.out
    _, mode_resp = p.call("режим позиций", "GET", f"{CP}/account/position-mode")
    hedge = next((r.get("positionMode") for r in rows_of(mode_resp) if r.get("positionMode")), None) == "long_short_mode"
    _, spec_resp = p.call(f"параметры контракта {inst} (публично)", "GET", "/api/v1/market/instruments", {"instId": inst}, private=False)
    _, mark_resp = p.call(f"цена {inst} (публично)", "GET", "/api/v1/market/mark-price", {"instId": inst}, private=False)
    spec = next(iter(rows_of(spec_resp)), None)
    mark = next((r.get("markPrice") for r in rows_of(mark_resp) if r.get("markPrice")), None)
    if not spec or not mark:
        out("\nНе удалось прочитать параметры контракта или цену — дальше не иду.")
        return 1
    tick, mark = Decimal(str(spec.get("tickSize") or "0.1")), Decimal(str(mark))
    one = max(Decimal(str(spec.get("minSize") or "1")), Decimal(str(spec.get("lotSize") or "1")))
    two = one * 2
    px = lambda k: text_num(round_step(mark * Decimal(k), tick))                                    # noqa: E731
    base = {"instId": inst, "marginMode": os.getenv("BLOFIN_MARGIN_MODE") or "isolated", "positionSide": "long" if hedge else "net", "side": "buy", "orderType": "market"}
    out(f"\nРежим позиций: {'long/short' if hedge else 'нетто'}; контракт {inst}, цена {mark}; позиции: {text_num(two)} и {text_num(one)} контр. (лонг). Уровни: стоп {px('0.5')}, тейки {px('1.5')} и {px('1.6')}.")
    if not confirm(f"Откроются РЕАЛЬНЫЕ лонги {inst}: {text_num(two)} и {text_num(one)} контр., по ним пройдут пробные TP/SL, затем всё закроется. Подписчики лидера скопируют сделки. Продолжить?"):
        out("\nОтменено: ордера не отправлялись.")
        return 0
    results, opened = [], []

    def step(label, method, path, params=None, body=None):
        status, payload = p.call(label, method, path, params, body)
        code = str(payload.get("code")) if isinstance(payload, dict) else "?"
        if method == "POST":
            results.append((label, "ок" if status == 200 and code == "0" else f"ОТКАЗ {code}: {payload.get('msg') if isinstance(payload, dict) else payload}"))
        else:
            results.append((label, f"записей/строк: {len(rows_of(payload))}"))
        return status, payload

    def position(label, size):
        _, before = p.call("позиции до входа", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "limit": "20"})
        seen = {str(r.get("orderId")) for r in rows_of(before)}
        _, placed = step(label, "POST", f"{CP}/trade/place-order", body={**base, "size": text_num(size)})
        _, after = p.call("позиции после входа", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "limit": "20"})
        fresh = [str(r.get("orderId")) for r in rows_of(after) if str(r.get("orderId")) not in seen]
        oid = find_id(placed) or (fresh[0] if len(fresh) == 1 else None)
        if oid:
            opened.append(oid)
        return oid

    def put(label, oid, size, sl=None, tp=None):
        body = {"orderId": oid, "size": text_num(size), **({"slTriggerPrice": sl} if sl else {}), **({"tpTriggerPrice": tp} if tp else {})}
        return step(label, "POST", f"{CP}/trade/place-tpsl-by-order", body=body)

    def look(label, oid):
        return step(label, "GET", f"{CP}/trade/pending-tpsl-by-order", {"orderId": oid})

    def clear(label, oid):
        return step(label, "POST", f"{CP}/trade/cancel-tpsl-by-order", body={"orderId": oid})

    try:
        a = position("P: вход, две единицы", two)
        if not a:
            out("\nПозиция P: id не найден — дальше не иду, проверьте счёт вручную.")
            return 1
        # --- воспроизводим отказ из живого прогона: стоп на всю позицию, затем тейк на часть ---
        put("A1. стоп один, на всю позицию P", a, two, sl=px("0.5"))
        look("   записи P", a)
        put("A2. к нему тейк на часть (второй записью)  <- так был отказ 200108", a, one, tp=px("1.5"))
        clear("   снять все записи P", a)
        # --- одна запись «стоп+тейк» на всю позицию и вторая такая же ---
        put("A3. стоп и тейк ОДНОЙ записью, на всю позицию", a, two, sl=px("0.5"), tp=px("1.5"))
        look("   записи P", a)
        put("A4. ещё одна запись стоп+тейк на всю позицию (сумма размеров больше позиции)", a, two, sl=px("0.5"), tp=px("1.6"))
        clear("   снять все записи P", a)
        # --- гипотеза «сумма размеров записей не больше позиции»: два тейка частями, потом стоп ---
        put("C1. тейк на часть позиции (1 из 2)", a, one, tp=px("1.5"))
        put("C1б. второй тейк на другую часть (2 из 2): сумма = позиция", a, one, tp=px("1.6"))
        look("   записи P", a)
        put("C2. к двум тейкам стоп на всю позицию (сумма размеров больше позиции)", a, two, sl=px("0.5"))
        clear("   снять все записи P", a)
        # --- две записи «стоп+тейк», каждая на свою часть позиции ---
        put("C3. стоп+тейк одной записью на часть (1 из 2)", a, one, sl=px("0.5"), tp=px("1.5"))
        put("C3б. вторая запись стоп+тейк на другую часть (2 из 2)", a, one, sl=px("0.5"), tp=px("1.6"))
        look("   записи P", a)
        put("C4. третья запись (сумма размеров больше позиции)", a, one, sl=px("0.5"), tp=px("1.7"))
        step("A7. закрыть одну единицу P под этими записями", "POST", f"{CP}/trade/close-position-by-order", body={"orderId": a, "size": text_num(one)})
        look("   записи P после частичного закрытия", a)
        p.call("   позиция P после частичного закрытия", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "orderId": a})
        clear("   снять все записи P", a)
        put("B1. у P (остаток) запись стоп+тейк", a, one, sl=px("0.5"), tp=px("1.5"))
        b = position("Q: вторая позиция, одна единица", one)
        if b:
            put("B2. у соседней позиции Q своя запись стоп+тейк", b, one, sl=px("0.5"), tp=px("1.6"))
            look("   записи Q", b)
            look("   записи P (не должны измениться)", a)
    finally:
        for oid in opened:
            p.call("уборка: снять TP/SL", "POST", f"{CP}/trade/cancel-tpsl-by-order", body={"orderId": oid})
            _, cur = p.call("уборка: позиция", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "orderId": oid})
            row = next((r for r in rows_of(cur) if str(r.get("orderId")) == oid), None)
            if row:
                left = text_num(str(row.get("availablePositions") or row.get("positions")).lstrip("-"))
                p.call("уборка: закрыть", "POST", f"{CP}/trade/close-position-by-order", body={"orderId": oid, "size": left})
        _, rest = p.call("уборка: позиции контракта после закрытия", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "limit": "20"})
        if rows_of(rest):
            out("\n⚠️ На контракте остались позиции — закройте их в BloFin вручную.")
    out("\n━━ СВОДКА (что биржа приняла, а что отвергла)")
    for label, res in results:
        out(f"  {label}: {res}")
    out("\nГотово. Пришлите весь вывод целиком.")
    return 0


def matrix_contract(p, inst="BTC-USDT", confirm=lambda text: False):
    """TP/SL «по контракту» (place-tpsl-by-contract): несколько частичных тейков, снятие по одному (algoId), стоп на всю позицию и на часть, поведение при частичном закрытии позиции, две позиции
    одной стороны, соседство с записью по ордеру. Две минимальные позиции (две и один лот), в конце всё снимается и закрывается; ответы печатаются сырыми."""
    out = p.out
    _, mode_resp = p.call("режим позиций", "GET", f"{CP}/account/position-mode")
    hedge = next((r.get("positionMode") for r in rows_of(mode_resp) if r.get("positionMode")), None) == "long_short_mode"
    _, spec_resp = p.call(f"параметры контракта {inst} (публично)", "GET", "/api/v1/market/instruments", {"instId": inst}, private=False)
    _, mark_resp = p.call(f"цена {inst} (публично)", "GET", "/api/v1/market/mark-price", {"instId": inst}, private=False)
    spec = next(iter(rows_of(spec_resp)), None)
    mark = next((r.get("markPrice") for r in rows_of(mark_resp) if r.get("markPrice")), None)
    if not spec or not mark:
        out("\nНе удалось прочитать параметры контракта или цену — дальше не иду.")
        return 1
    tick, mark = Decimal(str(spec.get("tickSize") or "0.1")), Decimal(str(mark))
    one = max(Decimal(str(spec.get("minSize") or "1")), Decimal(str(spec.get("lotSize") or "1")))
    two = one * 2
    px = lambda k: text_num(round_step(mark * Decimal(k), tick))                                    # noqa: E731
    margin = os.getenv("BLOFIN_MARGIN_MODE") or "isolated"
    side_ps = "long" if hedge else "net"
    base = {"instId": inst, "marginMode": margin, "positionSide": side_ps, "side": "buy", "orderType": "market"}
    _, pend = p.call("записи TP/SL по контракту до начала", "GET", f"{CP}/trade/pending-tpsl-by-contract", {"instId": inst})
    _, pos0 = p.call("позиции по ордерам до начала", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "limit": "20"})
    if rows_of(pend) or rows_of(pos0):
        out(f"\nПо {inst} уже есть позиции или записи TP/SL по контракту — проба не начнёт, чтобы не задеть их. Возьмите другой контракт (--inst) или закройте их.")
        return 2
    out(f"\nРежим позиций: {'long/short' if hedge else 'нетто'}; контракт {inst}, цена {mark}; позиции: {text_num(two)} и {text_num(one)} контр. (лонг). Уровни: стоп {px('0.5')}, тейки {px('1.5')}, {px('1.6')}, {px('1.7')}.")
    if not confirm(f"Откроются РЕАЛЬНЫЕ лонги {inst}: {text_num(two)} и {text_num(one)} контр., по ним пройдут пробные TP/SL по контракту, затем всё закроется. Подписчики лидера скопируют сделки. Продолжить?"):
        out("\nОтменено: ордера не отправлялись.")
        return 0
    results, opened = [], []

    def step(label, method, path, params=None, body=None):
        status, payload = p.call(label, method, path, params, body)
        code = str(payload.get("code")) if isinstance(payload, dict) else "?"
        if method == "POST":
            results.append((label, "ок" if status == 200 and code == "0" else f"ОТКАЗ {code}: {payload.get('msg') if isinstance(payload, dict) else payload}"))
        else:
            results.append((label, f"записей/строк: {len(rows_of(payload))}"))
        return status, payload

    def position(label, size):
        _, before = p.call("позиции до входа", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "limit": "20"})
        seen = {str(r.get("orderId")) for r in rows_of(before)}
        _, placed = step(label, "POST", f"{CP}/trade/place-order", body={**base, "size": text_num(size)})
        _, after = p.call("позиции после входа", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "limit": "20"})
        fresh = [str(r.get("orderId")) for r in rows_of(after) if str(r.get("orderId")) not in seen]
        oid = find_id(placed) or (fresh[0] if len(fresh) == 1 else None)
        if oid:
            opened.append(oid)
        return oid

    def put(label, size, sl=None, tp=None):
        body = {"instId": inst, "marginMode": margin, "positionSide": side_ps, "size": size if isinstance(size, str) else text_num(size),
                **({"slTriggerPrice": sl} if sl else {}), **({"tpTriggerPrice": tp} if tp else {})}
        _, payload = step(label, "POST", f"{CP}/trade/place-tpsl-by-contract", body=body)
        return find_id(payload, ("algoId",))

    def look(label):
        return step(label, "GET", f"{CP}/trade/pending-tpsl-by-contract", {"instId": inst})

    def algos(trig):
        """algoId записей по контракту; trig — подстрока цены тейка/стопа, по которой выбрать запись (None — все)."""
        _, payload = p.call("   (чтение записей для выбора algoId)", "GET", f"{CP}/trade/pending-tpsl-by-contract", {"instId": inst})
        return [str(r.get("algoId")) for r in rows_of(payload) if r.get("algoId") and (trig is None or trig in (str(r.get("tpTriggerPrice")), str(r.get("slTriggerPrice"))))]

    def clear(label):
        ids = algos(None)
        for a in ids:
            step(f"{label} (algoId {a})", "POST", f"{CP}/trade/cancel-tpsl-by-contract", body={"algoId": a})
        if not ids:
            out(f"\n=== {label}: записей нет")

    try:
        a = position("P: вход, две единицы", two)
        if not a:
            out("\nПозиция P: id не найден — дальше не иду, проверьте счёт вручную.")
            return 1
        p.call("позиции по контракту (сырые)", "GET", f"{CP}/account/positions-by-contract", {"instId": inst})
        # --- частичные тейки по контракту БЕЗ стопа (раньше стоп на всю позицию стоял первым и мог мешать) ---
        put("D1. тейк на часть позиции (1 из 2), стопа нет", one, tp=px("1.5"))
        put("D2. второй тейк на другую часть (2 из 2): сумма = позиция", one, tp=px("1.6"))
        put("D3. третий тейк (сумма больше позиции)", one, tp=px("1.7"))
        look("   записи по контракту")
        victim = algos(px("1.5"))
        if victim:
            step(f"D4. снять ОДИН тейк по algoId {victim[0]}", "POST", f"{CP}/trade/cancel-tpsl-by-contract", body={"algoId": victim[0]})
            look("   записи по контракту после снятия одного тейка")
        put("D5. к тейкам стоп на часть позиции (1 из 2)", one, sl=px("0.5"))
        put("D6. стоп на всю позицию (сумма больше позиции)", two, sl=px("0.5"))
        look("   записи по контракту")
        clear("   снять записи")
        # --- стоп и тейк раздельными записями на части, вторая запись стопа ---
        put("D7. стоп на часть позиции (1 из 2), тейков нет", one, sl=px("0.5"))
        put("D8. к нему тейк на часть (1 из 2)", one, tp=px("1.5"))
        put("D9. второй стоп на другую часть (2 из 2)", one, sl=px("0.4"))
        look("   записи по контракту")
        clear("   снять записи")
        # --- две записи «стоп+тейк», каждая на свою часть позиции (так можно обойтись без всякого стопа на всю позицию) ---
        put("D10. запись стоп+тейк на часть позиции (1 из 2)", one, sl=px("0.5"), tp=px("1.5"))
        put("D11. вторая запись стоп+тейк на другую часть (2 из 2)", one, sl=px("0.5"), tp=px("1.6"))
        put("D12. третья запись стоп+тейк (сумма больше позиции)", one, sl=px("0.5"), tp=px("1.7"))
        look("   записи по контракту")
        clear("   снять записи")
        # --- стоп на всю позицию: размер -1 и явное число ---
        put("K1. стоп, размер -1 (так «вся позиция» описана в документации)", "-1", sl=px("0.5"))
        look("   записи по контракту")
        clear("   снять записи")
        put("K2. стоп, размер = вся позиция явным числом", two, sl=px("0.5"))
        put("K3. к нему тейк на часть (после стопа на всю позицию)", one, tp=px("1.5"))
        look("   записи по контракту")
        step("   записи этой позиции «по ордеру» (видны ли записи по контракту?)", "GET", f"{CP}/trade/pending-tpsl-by-order", {"orderId": a})
        step("K8. закрыть одну единицу P под этими записями", "POST", f"{CP}/trade/close-position-by-order", body={"orderId": a, "size": text_num(one)})
        look("   записи по контракту после частичного закрытия")
        clear("   снять записи")
        b = position("Q: вторая позиция той же стороны, одна единица", one)
        p.call("позиции по контракту (две позиции стороны)", "GET", f"{CP}/account/positions-by-contract", {"instId": inst})
        put("K9. стоп на всю сторону (остаток P + Q), размер явным числом", two, sl=px("0.5"))
        look("   записи по контракту")
        if a:
            step("K10. запись «по ордеру» у P при записи по контракту", "POST", f"{CP}/trade/place-tpsl-by-order", body={"orderId": a, "size": text_num(one), "slTriggerPrice": px("0.5")})
            look("   записи по контракту")
            step("   записи P «по ордеру»", "GET", f"{CP}/trade/pending-tpsl-by-order", {"orderId": a})
            step("   снять запись «по ордеру» у P", "POST", f"{CP}/trade/cancel-tpsl-by-order", body={"orderId": a})
    finally:
        try:
            clear("уборка: снять записи по контракту")
        except Exception as e:                                                                       # noqa: BLE001 — уборка не должна падать
            out(f"\n⚠️ уборка записей по контракту: {type(e).__name__}: {e}")
        for oid in opened:
            p.call("уборка: снять TP/SL по ордеру", "POST", f"{CP}/trade/cancel-tpsl-by-order", body={"orderId": oid})
            _, cur = p.call("уборка: позиция", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "orderId": oid})
            row = next((r for r in rows_of(cur) if str(r.get("orderId")) == oid), None)
            if row:
                left = text_num(str(row.get("availablePositions") or row.get("positions")).lstrip("-"))
                p.call("уборка: закрыть", "POST", f"{CP}/trade/close-position-by-order", body={"orderId": oid, "size": left})
        _, rest = p.call("уборка: позиции контракта после закрытия", "GET", f"{CP}/account/positions-by-order", {"instId": inst, "limit": "20"})
        _, left = p.call("уборка: записи по контракту после снятия", "GET", f"{CP}/trade/pending-tpsl-by-contract", {"instId": inst})
        if rows_of(rest) or rows_of(left):
            out("\n⚠️ На контракте остались позиции или записи TP/SL — снимите их в BloFin вручную.")
    out("\n━━ СВОДКА (что биржа приняла, а что отвергла)")
    for label, res in results:
        out(f"  {label}: {res}")
    out("\nГотово. Пришлите весь вывод целиком.")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--inst", default="BTC-USDT", help="контракт, например BTC-USDT или XAU-USDT (из списка Copy Trading)")
    ap.add_argument("--market", action="store_true", help="ещё и РЕАЛЬНЫЙ рыночный ордер минимального размера с закрытием")
    ap.add_argument("--tpsl", action="store_true", help="с --market: ещё стоп и тейк по ордеру, их чтение и снятие")
    ap.add_argument("--matrix", action="store_true", help="РЕАЛЬНЫЕ мини-позиции: что биржа позволяет с TP/SL одной позиции (стоп+тейк вместе, несколько записей, частичные размеры)")
    ap.add_argument("--matrix-contract", action="store_true", help="РЕАЛЬНЫЕ мини-позиции: TP/SL «по контракту» (несколько частичных тейков, снятие по одному)")
    a = ap.parse_args(argv)
    key, secret, passphrase = (os.getenv(k, "").strip() for k in ("BLOFIN_KEY", "BLOFIN_SECRET", "BLOFIN_PASSPHRASE"))
    if not (key and secret and passphrase):
        print("Задайте переменные окружения BLOFIN_KEY, BLOFIN_SECRET и BLOFIN_PASSPHRASE (export …) — в аргументах и в чат их не передавайте.")
        return 2
    if a.tpsl and not a.market:
        print("--tpsl работает только вместе с --market.")
        return 2
    if a.matrix_contract:
        return matrix_contract(Probe(key, secret, passphrase), a.inst, lambda text: input(f"\n⚠️ {text} [yes/нет]: ").strip().lower() == "yes")
    if a.matrix:
        return matrix(Probe(key, secret, passphrase), a.inst, lambda text: input(f"\n⚠️ {text} [yes/нет]: ").strip().lower() == "yes")
    return run(Probe(key, secret, passphrase), a.inst, a.market, a.tpsl, lambda text: input(f"\n⚠️ {text} [yes/нет]: ").strip().lower() == "yes")


if __name__ == "__main__":
    sys.exit(main())
