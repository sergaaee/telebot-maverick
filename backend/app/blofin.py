"""BloFin (blofin.com): адаптер торговли USDT-фьючерсами по публичному API с ключом, секретом и passphrase (https://docs.blofin.com).

Как это устроено на стороне BloFin:
 * каждый приватный запрос подписывается: base64(hex(HMAC-SHA256(секрет, путь_с_запросом + МЕТОД + время_мс + nonce + тело))), заголовки ACCESS-KEY / -SIGN / -TIMESTAMP / -NONCE / -PASSPHRASE;
   время должно отличаться от биржевого не больше чем на минуту, nonce не повторяется;
 * ответ — {"code": "0", "msg": ..., "data": ...}; ошибка — код не «0» (а у ордеров ещё и внутри data[i].code);
 * размер ордера — в КОНТРАКТАХ: один контракт = contractValue базового актива (XAU-USDT: 0.001 унции, BTC-USDT: 0.001 BTC, SOL-USDT: 1 SOL); шаг — lotSize, минимум — minSize;
 * режим позиций счёта читается у биржи: net_mode — одна нетто-позиция на контракт (positionSide "net"); long_short_mode («multi-mode», хеджирование) — лонг и шорт по одному контракту
   живут отдельно и независимо (positionSide "long" / "short"): конфиги с разными направлениями не закрывают друг друга, у каждой стороны свои стоп и тейки;
 * стоп и тейки — отдельные TP/SL-ордера (POST /trade/order-tpsl: триггер по цене, исполнение по рынку, размер в контрактах или -1 — «вся позиция»), у каждого свой tpslId;
 * сеть выбирается при подключении: live (боевая) или demo (демо-торговля на виртуальные деньги, отдельный хост и отдельные ключи).

Символ стратегии «BTC/USDT:USDT» превращается в инструмент «BTC-USDT»: ищется живой бессрочный линейный контракт с этой базой и расчётом в USDT. Для TradFi это XAU, XAG, CL, SPY, QQQ (см. tradfi/tickers.py).

ВАЖНО: код проверен на имитации API (тесты; поля ответов и коды ошибок сверены с описанием BloFin в ccxt и MCP-сервере BloFin) и на публичных данных живой биржи (рынки, цены) —
приватная часть (ордера, TP/SL, позиции) на живом счёте не запускалась: сначала прогоните её на ДЕМО-счёте (тестовая позиция в /monitor → BloFin → Тест).
"""
import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
import uuid
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal
from urllib.parse import urlencode

from .tradelog import trade_error, trade_log
from .trading import DEFAULT_MAX_USD, ExchangeAdapter, ExchangeError, NotConfigured

URLS = {"live": "https://openapi.blofin.com", "demo": "https://demo-trading-openapi.blofin.com"}
NETS = {"live": "БОЕВАЯ сеть", "demo": "демо-торговля (виртуальные деньги)"}
KEY_RE = re.compile(r"^[A-Za-z0-9_\-]{16,64}$")
SECRET_RE = re.compile(r"^[A-Za-z0-9_\-+/=]{16,128}$")
PASS_RE = re.compile(r"^\S{1,64}$")
SETTLE = "USDT"

# понятные тексты для кодов ошибок BloFin (коды сверены по ccxt и документации); незнакомый код показывается как есть
ERRORS = {
    "152401": "API-ключ не найден — проверьте ключ и сеть (боевая и демо — разные ключи)",
    "152402": "срок действия API-ключа истёк — создайте новый",
    "152404": "ключу не разрешена эта операция — нужен ключ с правом торговли (Transaction), а не только чтения",
    "152405": "время на сервере бота расходится с биржей больше чем на минуту — проверьте часы сервера",
    "152406": "IP сервера бота не входит в белый список ключа — добавьте его в настройках ключа BloFin или снимите ограничение",
    "152407": "повторный nonce запроса — повторю",
    "152408": "неверная passphrase ключа",
    "152409": "подпись не прошла — проверьте секрет ключа",
    "152410": "время запроса должно быть в миллисекундах",
    "152011": "ключ типа Transaction не принимает brokerId — уберите BLOFIN_BROKER_ID из настроек сервера",
    "152012": "ключ привязан к брокеру и требует brokerId — задайте BLOFIN_BROKER_ID в настройках сервера",
    "152013": "brokerId не совпадает с брокером, к которому привязан ключ (BLOFIN_BROKER_ID)",
    "152014": "такого инструмента нет на BloFin",
    "150003": "повторный clientOrderId",
    "150004": "не хватает баланса для ордера",
    "103003": "не хватает USDT-маржи на счёте",
    "102005": "позиция уже закрыта",
    "102022": "позиции по этому контракту нет — reduce-only ордер не принят",
    "102015": "объём больше лимита рыночного ордера на этом контракте",
    "102014": "объём больше лимита лимитного ордера на этом контракте",
    "542": "объём больше лимита ордера на этом контракте",
    "102037": "тейк лонга должен быть выше текущей цены",
    "102038": "стоп лонга должен быть ниже текущей цены",
    "102039": "тейк шорта должен быть ниже текущей цены",
    "102040": "стоп шорта должен быть выше текущей цены",
    "102064": "цена покупки вне допустимого коридора биржи",
    "102065": "цена продажи вне допустимого коридора биржи",
    "102068": "ордер уже исполнен, снят или не существует",
    "102089": "режим позиций на счёте не совпадает с ордером (net / long-short) — бот перечитает режим при следующей попытке; если режим меняли вручную, повторите",
    "110006": "есть висящие cross-ордера — их нужно снять перед сменой плеча",
    "110019": "плечо не изменить, пока есть ордера или позиции — снимите их",
    "152001": "в запросе не хватает параметра",
    "152002": "параметр запроса указан неверно",
    "152005": "ошибка параметров запроса",
    "152006": "в пакете больше 20 ордеров",
    "152420": "дубль ордера в пакете",
    "152421": "requestId уже использован",
    "429": "слишком частые запросы к BloFin",
}
NOT_FOUND_CODES = ("102068", "102067", "102005")      # «ордер уже исполнен / снят / не найден»: для снятия это не ошибка


class BlofinError(ExchangeError):
    """Биржа ответила отказом (ордер не принят / запрос не выполнен): с кодом, HTTP-статусом и телом ответа."""
    def __init__(self, msg, code=None, status=None, raw=""):
        super().__init__(msg)
        self.code, self.status, self.raw = (str(code) if code is not None else None), status, raw


_local = threading.local()


def _session():
    """Сессия requests своего потока: чтения (GET) идут по уже открытому соединению. Раньше каждый запрос открывал новое — TCP и TLS до биржи заново, на дальнем сервере это
    1–2 с на каждое чтение при проходе автоторговли раз в 10 с. Сессия на поток, а не общая: соединения не делятся между потоками."""
    session = getattr(_local, "session", None)
    if session is None:
        import requests
        session = _local.session = requests.Session()
    return session


def _requests_transport(method, url, headers, body, timeout):
    import requests
    kw = {"headers": headers, "data": body if body else None, "timeout": timeout}
    if method == "GET":                                            # ордера (POST, DELETE) по-прежнему идут по новому соединению: оборванное из пула не должно сорвать ордер
        try:
            r = _session().request(method, url, **kw)
        except requests.exceptions.ConnectionError as e:
            if isinstance(e, requests.exceptions.ConnectTimeout):
                raise
            _local.session = None                                  # сервер закрыл соединение из пула: чтение безопасно повторить на новом
            r = requests.request(method, url, **kw)
    else:
        r = requests.request(method, url, **kw)
    try:
        payload = r.json() if r.content else None
    except ValueError:
        payload = None
    return r.status_code, payload, dict(r.headers)


def _d(x, default=None):
    try:
        if x in (None, ""):
            return default
        return Decimal(str(x))
    except Exception:
        return default


def _f(x, default=None):
    v = _d(x)
    return float(v) if v is not None else default


def text_num(d):
    """Decimal -> строка без экспоненты и лишних нулей (так числа уходят в запрос)."""
    d = Decimal(d)
    if d == 0:
        return "0"
    s = format(d.normalize(), "f")
    return s


def round_step(value, step, mode=ROUND_DOWN):
    step = Decimal(step)
    return (Decimal(value) / step).to_integral_value(rounding=mode) * step if step > 0 else Decimal(value)


def sign(secret, path, method, timestamp, nonce, body=""):
    """Подпись запроса BloFin: base64 от hex-строки HMAC-SHA256 по «путь_с_запросом + МЕТОД + время + nonce + тело»."""
    digest = hmac.new(secret.encode(), f"{path}{method}{timestamp}{nonce}{body}".encode(), hashlib.sha256).hexdigest()
    return base64.b64encode(digest.encode()).decode()


def pack_secret(secret, passphrase, copy=False):
    """Секрет и passphrase хранятся вместе одной зашифрованной строкой (в базе под ключ шифруется целиком). copy — ключ счёта copy trading (лид-трейдера), а не личного."""
    return json.dumps({"s": secret, "p": passphrase, **({"c": 1} if copy else {})}, separators=(",", ":"))


def unpack_secret(blob):
    try:
        d = json.loads(blob or "")
        if isinstance(d, dict):
            return str(d.get("s") or ""), str(d.get("p") or "")
    except ValueError:
        pass
    return str(blob or ""), ""


def unpack_copy(blob):
    """Ключ из базы — от счёта copy trading (лид-трейдера)? Личные ключи и старые записи без флага — нет."""
    try:
        d = json.loads(blob or "")
        return bool(isinstance(d, dict) and d.get("c"))
    except ValueError:
        return False


def _mask(key):
    return f"{key[:4]}…{key[-4:]}" if key and len(key) > 10 else ""


def _walk_strings(x):
    if isinstance(x, dict):
        for k, v in x.items():
            yield str(k)
            yield from _walk_strings(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _walk_strings(v)
    elif x is not None:
        yield str(x)


def broker_id():
    """BLOFIN_BROKER_ID — только если ключ привязан к брокеру (тип «брокерский»); обычному ключу Transaction brokerId не нужен и даже вреден. По умолчанию не задаётся."""
    return (os.getenv("BLOFIN_BROKER_ID") or "").strip() or None


def margin_mode():
    """Режим маржи ордеров: isolated (по умолчанию — риск ограничен маржой позиции) или cross (BLOFIN_MARGIN_MODE)."""
    return "cross" if (os.getenv("BLOFIN_MARGIN_MODE") or "").strip().lower() == "cross" else "isolated"


class BlofinAdapter(ExchangeAdapter):
    """BloFin: торговля на подключённом счёте. Символ стратегии «XAU/USDT:USDT» -> контракт «XAU-USDT»."""
    name = "blofin"
    label = "BloFin"
    quote = SETTLE
    real = True
    min_notional = 0.0               # минимум задаёт контракт (minSize × contractValue × цена) — проверяется при размещении
    copy = False                     # True (BlofinCopyAdapter) — ключ счёта copy trading: свои пути /api/v1/copytrading/*, позиции «по ордеру»
    by_order = False                 # True — у каждой позиции свой id (orderId входа): стоп, тейки и закрытие адресуются по нему (entry=...)
    reduce_flag = True               # слать ли reduceOnly в обычных ордерах (у copy trading такого параметра нет)
    DONE = ("filled", "canceled")    # состояния ордера, после которых ждать его исполнения больше не нужно
    PATHS = {"balance": "/api/v1/account/balance", "mode": "/api/v1/account/position-mode", "leverage": "/api/v1/account/leverage-info", "set_leverage": "/api/v1/account/set-leverage"}
    BALANCE_PARAMS = {"productType": "USDT-FUTURES"}

    def __init__(self, api_key="", secret="", net="demo", passphrase=None, max_usd=None, base_url=None, transport=None, markets_ttl=60.0, sleep=time.sleep, now=time.time):
        self.api_key = (api_key or "").strip()
        if passphrase is None:                                                  # из базы приходит одна строка с секретом и passphrase
            secret, passphrase = unpack_secret(secret)
        self.secret, self.passphrase = (secret or "").strip(), (passphrase or "").strip()
        self.net = net if net in URLS else "live"                               # неизвестную сеть считаем боевой (осторожнее)
        self.testnet = self.net == "demo"
        self.max_usd = float(max_usd if max_usd is not None else (os.getenv("TRADE_MAX_USD") or DEFAULT_MAX_USD))
        self.base_url = (base_url or os.getenv("BLOFIN_API_URL") or URLS[self.net]).rstrip("/")
        self._transport = transport or _requests_transport
        self._markets = None
        self._markets_ts = 0.0
        self._markets_ttl = markets_ttl
        self._sleep, self._now = sleep, now
        self._mode, self._mode_ts = None, 0.0                                   # режим позиций счёта: "net" | "hedge" (читается у биржи раз в 10 минут)
        self._lev = {}                                                          # instId -> (время, плечо): плечо читаем у биржи не чаще раза в минуту
        self.user_id = None

    def describe(self):
        return {**super().describe(), "label": self.label, "net": self.net, "copy": self.copy}

    def _log(self, event, level="info", **f):
        trade_log(event, level, user=self.user_id, exchange=self.name, testnet=self.testnet, net=self.net, **f)

    # ---------- HTTP ----------
    def _request(self, method, path, params=None, body=None, what="запрос", private=True, tries=None, raw=False):
        """Запрос к BloFin. -> поле data ответа. Чтение при сбое сети / 5xx повторяется; запись — нет (ордер мог дойти: это решает вызывающий), кроме 429 (запрос не обработан)."""
        if private and not (self.api_key and self.secret and self.passphrase):
            self._log("not_configured", "warn", key=bool(self.api_key), secret=bool(self.secret), passphrase=bool(self.passphrase))
            raise NotConfigured("Счёт BloFin не подключён — отправьте боту /blofin (API-ключ, секрет и passphrase).")
        query = urlencode({k: v for k, v in (params or {}).items() if v not in (None, "")})
        request_path = path + (f"?{query}" if query else "")
        body_text = "" if body is None else json.dumps(body)
        attempts = tries or (3 if method == "GET" else 2)
        last = None
        for attempt in range(attempts):
            headers = {"Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            if private:
                ts, nonce = str(int(self._now() * 1000)), uuid.uuid4().hex
                headers.update({"ACCESS-KEY": self.api_key, "ACCESS-SIGN": sign(self.secret, request_path, method, ts, nonce, body_text), "ACCESS-TIMESTAMP": ts,
                                "ACCESS-NONCE": nonce, "ACCESS-PASSPHRASE": self.passphrase})
            try:
                status, payload, rh = self._transport(method, self.base_url + request_path, headers, body_text, 20)
            except Exception as e:                                               # сеть / таймаут
                last = e
                if method == "GET" and attempt + 1 < attempts:
                    self._sleep(min(1.0 * (attempt + 1), 2.0))
                    continue
                break
            if status == 429 and attempt + 1 < attempts:
                self._sleep(1.0)
                continue
            if status >= 500 and method == "GET" and attempt + 1 < attempts:
                last = ExchangeError(f"HTTP {status}")
                self._sleep(1.0)
                continue
            code = payload.get("code") if isinstance(payload, dict) else None
            if status >= 400 or (code is not None and str(code) != "0"):
                inner = next((r for r in ((payload or {}).get("data") if isinstance(payload, dict) and isinstance((payload or {}).get("data"), list) else [])
                              if isinstance(r, dict) and str(r.get("code") or "0") != "0"), None)
                raise self._error(status, inner or payload, what)               # у ордеров причина отказа лежит внутри data[i] — общий код только «All operations failed»
            data = payload.get("data") if isinstance(payload, dict) else None
            for row in (data if isinstance(data, list) else [data]):           # ордера: отказ может прийти внутри data[i].code при общем code = 0
                if isinstance(row, dict) and str(row.get("code") or "0") != "0":
                    raise self._error(status, row, what)
            return payload if raw else data
        trade_error("exchange_fail", last or RuntimeError("нет ответа"), user=self.user_id, what=what, exchange=self.name)
        raise ExchangeError(f"{self.label}, {what}: нет ответа от биржи ({type(last).__name__ if last else 'ошибка'}: {str(last)[:150]})") from last

    def _error(self, status, payload, what):
        code = str(payload.get("code")) if isinstance(payload, dict) and payload.get("code") not in (None, "") else None
        msg = (payload.get("msg") if isinstance(payload, dict) else None) or ""
        if code is None and status:
            code = str(status)
        if code == "102089":
            self._mode = None                                                     # режим позиций мог смениться — при следующем запросе читаем его заново
        text = ERRORS.get(code) or ({401: "ключ, секрет или passphrase не подошли", 403: "доступ запрещён (ключ без права торговли или IP не в белом списке)"}.get(status)
                                    if (code or "") in ("401", "403") else None) or (str(msg)[:200] if msg else f"HTTP {status}")
        trade_log("exchange_fail", "error", user=self.user_id, exchange=self.name, what=what, http=status, code=code, message=str(msg)[:300] or None)
        return BlofinError(f"{self.label}, {what}: {text}" + (f" [{code}]" if code and code not in text else ""), code, status, str(msg)[:300])

    def _get(self, path, params=None, what="запрос", private=True, raw=False):
        return self._request("GET", path, params=params, what=what, private=private, raw=raw)

    def _post(self, path, body, what="запрос"):
        return self._request("POST", path, body=body, what=what)

    def _paged(self, path, params, what, size=100):
        """Постраничное чтение (до size строк на страницу; следующая — after = id последней)."""
        out, after = [], None
        for _ in range(10):
            page = self._get(path, {**params, "limit": str(size), **({"after": after} if after else {})}, what) or []
            out += page
            if len(page) < size:
                break
            after = next((page[-1].get(k) for k in ("tpslId", "orderId") if page[-1].get(k)), None)
            if not after:
                break
        return out

    # ---------- рынки ----------
    def markets(self, refresh=False):
        now = time.monotonic()
        if self._markets is None or refresh or now - self._markets_ts > self._markets_ttl:
            self._markets = list(self._get("/api/v1/market/instruments", what="рынки", private=False) or [])
            self._markets_ts = now
        return self._markets

    @staticmethod
    def base_of(symbol):
        return symbol.split("/")[0].upper()

    def _find(self, symbol):
        base = self.base_of(symbol)
        found = [m for m in self.markets() if str(m.get("baseCurrency") or "").upper() == base and m.get("settleCurrency") == SETTLE
                 and str(m.get("contractType") or "linear") == "linear" and str(m.get("instType") or "SWAP") == "SWAP"]
        found.sort(key=lambda m: (m.get("state") != "live", m.get("instId") != f"{base}-{SETTLE}"))
        return found[0] if found else None

    def _market(self, symbol, closing=False):
        base = self.base_of(symbol)
        m = self._find(symbol)
        if m is None:
            raise ExchangeError(f"На BloFin нет USDT-контракта {base}-{SETTLE} — вход по {symbol} невозможен.")
        if not closing:
            if m.get("state") not in (None, "", "live"):
                raise ExchangeError(f"Контракт {m['instId']} на BloFin сейчас не торгуется (состояние: {m.get('state')}).")
            if m.get("apiPermission") == "reduce_only":
                raise ExchangeError(f"Контракт {m['instId']} на BloFin принимает только закрытие позиций (reduce-only).")
        return m

    @staticmethod
    def _spec(m):
        return {"cv": _d(m.get("contractValue"), Decimal(1)), "lot": _d(m.get("lotSize"), Decimal("0.1")), "min": _d(m.get("minSize"), Decimal(0)), "tick": _d(m.get("tickSize"), Decimal("0.01")),
                "max_lev": _f(m.get("maxLeverage"), 1.0), "max_market": _d(m.get("maxMarketSize"), None)}

    def _mark(self, m):
        rows = self._get("/api/v1/market/mark-price", {"instId": m["instId"]}, "цена", private=False) or []
        row = rows[0] if rows else {}
        price = _f(row.get("markPrice")) or _f(row.get("indexPrice"))
        if not price or price <= 0:
            rows = self._get("/api/v1/market/tickers", {"instId": m["instId"]}, "цена", private=False) or []
            price = _f((rows[0] if rows else {}).get("last"))
        if not price or price <= 0:
            raise ExchangeError("BloFin: нет текущей цены контракта")
        return price

    def last_price(self, symbol):
        return self._mark(self._market(symbol, closing=True))

    def check_symbol(self, symbol):
        base = self.base_of(symbol)
        m = self._find(symbol)
        if m is None:
            total = len({str(x.get("baseCurrency")) for x in self.markets() if x.get("settleCurrency") == SETTLE})
            return {"ok": False, "symbol": base, "note": f"на BloFin нет USDT-контракта {base}-{SETTLE}; USDT-контрактов всего {total}"}
        note = ""
        if m.get("state") not in (None, "", "live"):
            note = f"контракт не торгуется ({m.get('state')})"
        elif m.get("apiPermission") == "reduce_only":
            note = "контракт принимает только закрытие позиций (reduce-only)"
        try:
            price = self._mark(m)
        except ExchangeError:
            price = None
        s = self._spec(m)
        return {"ok": True, "symbol": base, "price": price, "max_leverage": s["max_lev"], "note": note, "min_order": f"{text_num(s['min'] * s['cv'])} {base}", "instrument": m["instId"]}

    def min_order_value(self, symbol=None, price=None):
        m = self._market(symbol, closing=True)
        s = self._spec(m)
        return float(s["min"] * s["cv"]) * (price or self._mark(m))

    # ---------- состояние счёта ----------
    def _positions_raw(self, inst_id=None):
        """Позиции с биржи -> [{"inst", "side", "contracts" (Decimal > 0), ...}]. net_mode: сторона — по знаку размера; режим хеджирования: по positionSide."""
        out = []
        for p in (self._get("/api/v1/account/positions", {"instId": inst_id} if inst_id else None, "позиции") or []):
            n = _d(p.get("positions"), Decimal(0))
            if not n:
                continue
            ps = str(p.get("positionSide") or "net")
            side = ("long" if n > 0 else "short") if ps == "net" else ps
            out.append({"inst": p.get("instId"), "side": side, "contracts": abs(n), "entry": _f(p.get("averagePrice")), "mark": _f(p.get("markPrice")), "liq": _f(p.get("liquidationPrice")),
                        "pnl": _f(p.get("unrealizedPnl")), "lev": _f(p.get("leverage")), "margin": _f(p.get("margin")) or _f(p.get("initialMargin")), "id": p.get("positionId")})
        return out

    def _market_of(self, inst_id):
        return next((m for m in self.markets() if m.get("instId") == inst_id), None)

    @staticmethod
    def _merge(rows):
        """Несколько строк позиции одной стороны по одному контракту (в long/short-режиме биржа может вести их отдельно) -> одна: объём складывается, цена входа — средняя взвешенная."""
        if len(rows) == 1:
            return rows[0]
        total = sum(r["contracts"] for r in rows)
        entry = sum((r["entry"] or 0.0) * float(r["contracts"]) for r in rows) / float(total) if total else rows[0]["entry"]
        add = lambda k: sum(r[k] for r in rows if r[k] is not None) if any(r[k] is not None for r in rows) else None        # noqa: E731
        return {**rows[0], "contracts": total, "entry": entry or rows[0]["entry"], "pnl": add("pnl"), "margin": add("margin"), "id": ",".join(str(r["id"]) for r in rows if r["id"])}

    def _grouped(self, inst_id=None):
        """Позиции с биржи, сгруппированные по (контракт, сторона)."""
        groups = {}
        for p in self._positions_raw(inst_id):
            groups.setdefault((p["inst"], p["side"]), []).append(p)
        return [self._merge(rows) for rows in groups.values()]

    def positions(self):
        out = []
        for p in self._grouped():
            m = self._market_of(p["inst"]) or {}
            cv = self._spec(m)["cv"] if m else Decimal(1)
            size = float(p["contracts"] * cv)
            mark = p["mark"] or p["entry"] or 0.0
            out.append({"symbol": f"{str(p['inst']).split('-')[0]}/{SETTLE}:{SETTLE}", "side": p["side"], "size": size, "entry": p["entry"], "mark": p["mark"], "liq": p["liq"] if p["liq"] and p["liq"] > 0 else None,
                        "pnl_usd": p["pnl"], "leverage": p["lev"], "margin": p["margin"], "notional": size * mark, "id": p["id"]})
        return out

    def account(self):
        data = self._get(self.PATHS["balance"], self.BALANCE_PARAMS, "счёт") or {}
        d = data[0] if isinstance(data, list) and data else data if isinstance(data, dict) else {}
        details = d.get("details") or []
        row = next((x for x in details if str(x.get("currency")) == SETTLE), details[0] if details else {})
        equity = _f(d.get("totalEquity"))
        if equity is None:
            equity = _f(row.get("equityUsd"), None) if row.get("equityUsd") not in (None, "") else _f(row.get("equity"))
        return {"equity": equity, "free": _f(row.get("available")) if row.get("available") not in (None, "") else _f(row.get("availableEquity")), "used": _f(row.get("frozen")),
                "balance": _f(row.get("balance")), "isolated_equity": _f(d.get("isolatedEquity"))}

    def _tpsl_rows(self, inst_id=None):
        return self._paged("/api/v1/trade/orders-tpsl-pending", {"instId": inst_id} if inst_id else {}, "TP/SL-ордера")

    @staticmethod
    def _kind(o):
        return "stop" if _f(o.get("slTriggerPrice")) else "take" if _f(o.get("tpTriggerPrice")) else "other"

    @staticmethod
    def _trigger(o):
        return _f(o.get("slTriggerPrice")) or _f(o.get("tpTriggerPrice"))

    def _resting_rows(self, inst_id=None):
        return self._paged("/api/v1/trade/orders-pending", {"instId": inst_id} if inst_id else {}, "ордера")

    def open_orders(self):
        out = []
        for o in self._tpsl_rows():
            m = self._market_of(o.get("instId")) or {}
            size = _d(o.get("size"))
            out.append({"symbol": f"{str(o.get('instId')).split('-')[0]}/{SETTLE}:{SETTLE}", "side": str(o.get("side") or ""), "type": self._kind(o), "amount": float(size * self._spec(m)["cv"]) if (size and size > 0 and m) else None,
                        "price": self._trigger(o), "trigger": self._trigger(o), "reduce_only": True, "ts": int(_f(o.get("createTime"), 0) or 0) or None})
        for o in self._resting_rows():
            m = self._market_of(o.get("instId")) or {}
            size = _d(o.get("size"), Decimal(0))
            out.append({"symbol": f"{str(o.get('instId')).split('-')[0]}/{SETTLE}:{SETTLE}", "side": str(o.get("side") or ""), "type": str(o.get("orderType") or "limit"), "amount": float(size * self._spec(m)["cv"]) if m else None,
                        "price": _f(o.get("price")), "trigger": None, "reduce_only": str(o.get("reduceOnly")).lower() == "true", "ts": int(_f(o.get("createTime"), 0) or 0) or None})
        return out

    def fills(self, limit=20):
        rows = self._get("/api/v1/trade/fills-history", {"limit": str(min(max(int(limit), 1), 100))}, "сделки") or []
        out = []
        for t in rows[:limit]:
            m = self._market_of(t.get("instId")) or {}
            cv = self._spec(m)["cv"] if m else Decimal(1)
            size = _d(t.get("fillSize"))
            out.append({"symbol": f"{str(t.get('instId')).split('-')[0]}/{SETTLE}:{SETTLE}", "side": str(t.get("side") or ""), "amount": float(size * cv) if size is not None else None,
                        "price": _f(t.get("fillPrice")), "fee": _f(t.get("fee")), "pnl": t.get("fillPnl") or None, "ts": int(_f(t.get("ts"), 0) or 0) or None})
        return out

    def _position(self, m, side=None):
        """Позиция на контракте m (и стороне side, если задана): {"contracts" (Decimal > 0), "side", "entry"} или None."""
        for p in self._grouped(m["instId"]):
            if p["inst"] == m["instId"] and (side is None or p["side"] == side):
                return p
        return None

    # ---------- настройки счёта ----------
    def _account_mode(self):
        """Режим позиций счёта: «net» (одна нетто-позиция на контракт) или «hedge» (long_short_mode: лонг и шорт по одному контракту — независимые позиции). Читается у биржи раз в 10 минут."""
        if self._mode and time.monotonic() - self._mode_ts < 600:
            return self._mode
        data = self._get(self.PATHS["mode"], what="режим позиций") or {}
        row = data[0] if isinstance(data, list) and data else data
        mode = row.get("positionMode") if isinstance(row, dict) else None
        self._mode, self._mode_ts = ("hedge" if mode == "long_short_mode" else "net"), time.monotonic()
        return self._mode

    @property
    def hedge(self):
        """True — на счёте включён long/short-режим: позиции в разные стороны по одному контракту независимы, встречная позиция не мешает входу (manage.preflight_open, autotrade.stack_check).
        Режим не прочитался — считаем нетто (осторожнее: встречная позиция тогда мешает входу)."""
        try:
            return self._account_mode() == "hedge"
        except (NotConfigured, ExchangeError):
            return False

    def _ps(self, side):
        """positionSide ордеров: в нетто-режиме «net», в long/short-режиме — сторона позиции."""
        return side if self._account_mode() == "hedge" else "net"

    def _set_leverage(self, m, lev, side=None):
        """Плечо контракта (в long/short-режиме — отдельно для стороны): читаем текущее и меняем, только если оно другое. Биржа не даёт менять плечо при висящих ордерах —
        для позиции, которая уже есть, это не помеха (остаётся её плечо)."""
        inst, mode, ps = m["instId"], margin_mode(), self._ps(side)
        key = (inst, ps)
        hit = self._lev.get(key)
        if hit and time.monotonic() - hit[0] < 60 and hit[1] == lev:
            return lev
        cur = None
        try:
            info = self._get(self.PATHS["leverage"], {"instId": inst, "marginMode": mode}, "плечо") or {}
            rows = info if isinstance(info, list) else [info]
            row = next((r for r in rows if isinstance(r, dict) and r.get("positionSide") == ps), rows[0] if rows else {})
            cur = _f((row or {}).get("leverage")) if isinstance(row, dict) else None
        except BlofinError:
            cur = None
        if cur is not None and int(cur) == int(lev):
            self._lev[key] = (time.monotonic(), lev)
            return lev
        try:
            self._post(self.PATHS["set_leverage"], self._leverage_body(inst, lev, mode, ps), f"плечо {int(lev)}×")
        except BlofinError as e:
            if e.code in ("110006", "110019"):                                          # биржа не даёт менять плечо, пока по контракту есть ордера или позиции
                if self._position(m, side) is not None:                                 # позиция уже открыта — работаем с её текущим плечом
                    self._log("leverage_kept", "warn", inst=inst, wanted=lev, have=cur, error=str(e)[:200])
                    return int(cur) if cur else lev
                if cur is not None and int(cur) <= int(lev):                            # стоп / тейки соседней позиции держат плечо: оно не выше нужного — безопаснее, входим с ним
                    self._log("leverage_kept", "warn", inst=inst, wanted=lev, have=cur, error=str(e)[:200])
                    return int(cur)
            raise
        self._lev[key] = (time.monotonic(), lev)
        return lev

    def _leverage_body(self, inst, lev, mode, ps):
        return {"instId": inst, "leverage": str(int(lev)), "marginMode": mode, "positionSide": ps}

    # ---------- ордера ----------
    def _check_size(self, notional):
        if notional > self.max_usd + 1e-9:
            raise ExchangeError(f"Объём {notional:.2f} $ больше лимита TRADE_MAX_USD={self.max_usd:g} $ — ордер не отправлен.")
        if notional <= 0:
            raise ExchangeError("Объём ордера должен быть больше нуля.")

    def _contracts(self, m, base_amount):
        """Количество базового актива -> число контрактов, округлённое вниз до шага."""
        s = self._spec(m)
        return round_step(Decimal(str(base_amount)) / s["cv"], s["lot"], ROUND_DOWN)

    def _price_text(self, m, price):
        return text_num(round_step(Decimal(str(price)), self._spec(m)["tick"], ROUND_HALF_UP))

    def _levels(self, side, ref, stop, takes):
        """Стоп и тейки должны лежать по свои стороны от цены, иначе биржа отвергла бы TP/SL уже после входа."""
        d = 1 if side == "long" else -1
        if stop and (stop - ref) * d >= 0:
            raise ExchangeError(f"Стоп {stop:g} не по ту сторону от цены BloFin {ref:g} — вход не выполнен.")
        for price, _ in (takes or []):
            if (price - ref) * d <= 0:
                raise ExchangeError(f"Тейк {price:g} не по ту сторону от цены BloFin {ref:g} — вход не выполнен.")

    def _with_broker(self, body):
        b = broker_id()
        if b:
            body["brokerId"] = b
        return body

    def _detail(self, m, order_id=None, client_id=None):
        """Ордер по id (или clientOrderId); None — биржа такого не знает."""
        params = {"instId": m["instId"]}
        if order_id:
            params["orderId"] = str(order_id)
        elif client_id:
            params["clientOrderId"] = client_id
        else:
            return None
        try:
            data = self._get("/api/v1/trade/order-detail", params, "ордер")
        except BlofinError as e:
            if e.code in NOT_FOUND_CODES or e.status == 404:
                return None
            raise
        row = data[0] if isinstance(data, list) and data else data
        return row if isinstance(row, dict) and row.get("orderId") else None

    def _place(self, m, body, what):
        """Размещение ордера. Нет ответа (обрыв связи) — ордер мог дойти: по clientOrderId ищем его на бирже, а не отправляем второй. -> {"orderId", "clientOrderId"}."""
        cid = "mv" + uuid.uuid4().hex[:24]
        body = self._with_broker({**body, "clientOrderId": cid})
        try:
            data = self._post("/api/v1/trade/order", body, what)
        except BlofinError:
            raise                                                                     # биржа ответила отказом: ордера нет
        except ExchangeError as e:
            found = self._detail(m, client_id=cid)
            if found is None:
                raise
            self._log("order_reconciled", "warn", what=what, order=found.get("orderId"), error=str(e)[:200])
            return {"orderId": found.get("orderId"), "clientOrderId": cid}
        row = data[0] if isinstance(data, list) and data else data
        order_id = (row or {}).get("orderId") if isinstance(row, dict) else None
        if not order_id:
            raise ExchangeError(f"BloFin принял ордер ({what}), но не вернул его идентификатор — проверьте открытые ордера и позиции на BloFin.")
        return {"orderId": str(order_id), "clientOrderId": cid}

    def _settle(self, m, order, tries=5):
        """Исполнение рыночного ордера: (исполнено контрактов, средняя цена, состояние). Состояние None — биржа детали ордера не отдала (вызывающий сверит позицию)."""
        d = None
        for attempt in range(tries):
            d = self._detail(m, order_id=order["orderId"])
            if d is not None and str(d.get("state")) in self.DONE:
                break
            if attempt + 1 < tries:
                self._sleep(0.4)
        if d is None:
            return Decimal(0), None, None
        avg = _f(d.get("averagePrice"))
        return _d(d.get("filledSize"), Decimal(0)), (avg if avg and avg > 0 else None), str(d.get("state"))

    def _market_order(self, m, side, contracts, reduce_only, what):
        """Рыночный ордер на contracts контрактов. side — сторона ПОЗИЦИИ (вход: long = покупка; закрытие long = продажа). -> (исполнено, средняя цена, id ордера)."""
        buy = (side == "long") != bool(reduce_only)
        ps = self._ps(side)
        body = {"instId": m["instId"], "marginMode": margin_mode(), "positionSide": ps, "side": "buy" if buy else "sell", "orderType": "market", "size": text_num(contracts)}
        if ps == "net" and self.reduce_flag:                                           # в long/short-режиме закрытие задаёт сторона позиции + противоположное направление ордера, а размер не больше позиции мы считаем сами
            body["reduceOnly"] = "true" if reduce_only else "false"
        order = self._place(m, body, what)
        filled, avg, state = self._settle(m, order)
        if state is None:
            return None, None, order["orderId"]
        return filled, avg, order["orderId"]

    stackable = True

    def open_own(self, symbol, side, notional, leverage=1.0, stop=None, takes=None):
        return self.open_market(symbol, side, notional, leverage, stop, takes, own=True)

    def open_market(self, symbol, side, notional, leverage=1.0, stop=None, takes=None, own=False):
        self._check_size(notional)
        m = self._market(symbol)
        s = self._spec(m)
        base = self.base_of(symbol)
        ref = self._mark(m)
        self._levels(side, ref, stop, takes)
        lev_req = max(1.0, float(leverage))
        lev = max(1, int(min(lev_req, s["max_lev"])))                                 # плечо — целое, не выше максимума контракта
        contracts = self._contracts(m, notional / ref)
        if contracts <= 0 or contracts < s["min"]:
            raise ExchangeError(f"Объём {notional:.2f} $ меньше минимального ордера BloFin по {m['instId']}: {text_num(s['min'])} контракта = {text_num(s['min'] * s['cv'])} {base} ≈ {float(s['min'] * s['cv']) * ref:.2f} $.")
        if s["max_market"] is not None and contracts > s["max_market"]:
            raise ExchangeError(f"Объём {notional:.2f} $ ({text_num(contracts)} контрактов) больше лимита рыночного ордера BloFin по {m['instId']}: {text_num(s['max_market'])} контрактов.")
        self._account_mode()
        self._log("order_request", kind="open", symbol=symbol, side=side, notional=notional, price=ref, leverage=lev, contracts=text_num(contracts), stop=stop, takes=takes)
        lev = self._set_leverage(m, lev, side)
        before = self._position(m, side)
        filled, avg, order_id = self._market_order(m, side, contracts, False, "вход")
        if filled is None or filled <= 0:                                             # деталей ордера нет или ничего не исполнилось — истина в позиции
            now = self._position(m, side)
            gained = (now["contracts"] if now else Decimal(0)) - (before["contracts"] if before else Decimal(0))
            if gained <= 0:
                raise ExchangeError(f"BloFin: вход не исполнился ({m['instId']}, ордер {order_id}) — позиции нет.")
            filled, avg = gained, (now or {}).get("entry")
        price = avg or ref
        amount = float(filled * s["cv"])
        self._log("order_ok", kind="entry", symbol=symbol, order=order_id, filled=amount, price=price, leverage=lev)
        out = {"status": "sent", "entry_order": order_id, "symbol": symbol, "side": side, "amount": amount, "price": price, "notional": amount * price, "leverage": lev, "margin": amount * price / lev, "orders": []}
        if lev != int(lev_req) and lev_req != lev:
            out.update(leverage_requested=lev_req, leverage_clamped=True)
        if filled < contracts * Decimal("0.999"):
            self._log("partial_fill", "warn", symbol=symbol, wanted=text_num(contracts), filled=text_num(filled))
            out["note"] = f"исполнено {text_num(filled)} из {text_num(contracts)} контрактов (частично)"
        out["orders"], warns = self._protect(m, symbol, side, filled, stop, takes, own=own, entry=order_id)
        if warns:
            out["warn"] = "; ".join(warns)
        return out

    # ---------- стоп и тейки ----------
    def _tpsl(self, m, side, kind, contracts, price):
        """TP/SL-ордер на закрытие позиции side. kind — stop / take; contracts — число контрактов (None — «вся позиция», -1). -> id ордера (tpslId)."""
        body = {"instId": m["instId"], "marginMode": margin_mode(), "positionSide": self._ps(side), "side": "buy" if side == "short" else "sell", "size": "-1" if contracts is None else text_num(contracts),
                "reduceOnly": "true"}
        trig = self._price_text(m, price)
        body.update({"slTriggerPrice": trig, "slOrderPrice": "-1"} if kind == "stop" else {"tpTriggerPrice": trig, "tpOrderPrice": "-1"})
        data = self._post("/api/v1/trade/order-tpsl", self._with_broker(body), "стоп" if kind == "stop" else "тейк")
        row = data[0] if isinstance(data, list) and data else data
        oid = (row or {}).get("tpslId") if isinstance(row, dict) else None
        if not oid:
            raise ExchangeError(f"BloFin принял {'стоп' if kind == 'stop' else 'тейк'}, но не вернул его идентификатор.")
        return str(oid)

    def _split_takes(self, m, symbol, contracts, takes):
        """Тейки долями входа: [(цена, доля %, контрактов)] и предупреждения. Доля меньше минимального ордера пропускается (её берёт последний тейк); последний — остаток, чтобы округление не оставило «пыль»."""
        s = self._spec(m)
        parts, warns, left = [], [], Decimal(contracts)
        plan = [(p, Decimal(str(sh))) for p, sh in (takes or [])]
        for i, (price, share) in enumerate(plan):
            part = round_step(Decimal(contracts) * share / 100, s["lot"], ROUND_DOWN)
            if i == len(plan) - 1 and sum(sh for _, sh in plan) >= Decimal("99.9"):
                part = round_step(left, s["lot"], ROUND_DOWN)
            part = min(part, left)
            if part <= 0 or part < s["min"]:                                          # меньше минимального ордера биржа не примет: тейк пропускаем, его долю возьмёт последний
                self._log("take_skipped", "warn", symbol=symbol, price=price, part=text_num(part), min=text_num(s["min"]))
                warns.append(f"тейк {price:g} пропущен: его доля {text_num(part)} контракта меньше минимального ордера BloFin {text_num(s['min'])}")
                continue
            parts.append((price, share, part))
            left -= part
        return parts, warns

    def _protect(self, m, symbol, side, contracts, stop, takes, own=False, entry=None):
        """Стоп (на всю позицию; own — на число контрактов этого входа: позиция одна из нескольких по тикеру) и тейки (долями входа). -> (поставленные ордера, предупреждения).
        Не встали — позицию без защиты не оставляем: закрываем по рынку (own — снимаются только поставленные сейчас ордера и закрывается только объём этого входа)."""
        s = self._spec(m)
        placed = []
        parts, warns = self._split_takes(m, symbol, contracts, takes)
        try:
            if stop:
                placed.append({"kind": "stop", "id": self._tpsl(m, side, "stop", contracts if own else None, stop), "price": stop, "amount": float(contracts * s["cv"])})
            for price, share, part in parts:
                placed.append({"kind": "take", "id": self._tpsl(m, side, "take", part, price), "price": price, "share": float(share), "amount": float(part * s["cv"])})
        except Exception as e:
            trade_error("order_fail", e, user=self.user_id, kind="stop_or_takes", symbol=symbol, side=side, note="после входа защита не встала — закрываем позицию")
            try:
                if own:
                    self.cancel_ids(symbol, [x["id"] for x in placed if x.get("id") is not None])
                    self.close_amount(symbol, side, float(contracts * s["cv"]))
                else:
                    self.close_market(symbol, side, 1.0)
                closed = "позиция закрыта по рынку"
            except Exception as e2:
                closed = f"закрыть не удалось: {e2}"
            raise ExchangeError(f"Вход выполнен, но стоп/тейки не поставлены ({e}); {closed}.") from e
        return placed, warns

    def protect(self, symbol, side, amount, stop=None, takes=None, own=False):
        m = self._market(symbol, closing=True)
        pos = self._position(m, side)
        if pos is None:
            return {"status": "skipped", "note": "позиции на BloFin нет — стоп и тейки не ставились", "symbol": symbol}
        self._log("order_request", kind="protect", symbol=symbol, side=side, amount=amount, stop=stop, takes=takes)
        contracts = min(self._contracts(m, amount), pos["contracts"]) if amount else pos["contracts"]
        placed, warns = self._protect(m, symbol, side, contracts, stop, takes, own=own)
        self._log("order_ok", kind="protect", symbol=symbol, orders=placed)
        return {"status": "sent", "symbol": symbol, "orders": placed, **({"warn": "; ".join(warns)} if warns else {})}

    def live_order_ids(self, symbol):
        m = self._market(symbol, closing=True)
        return {str(o.get("tpslId")) for o in self._tpsl_rows(m["instId"]) if o.get("tpslId")}

    def own_stop(self, symbol, side, amount, price):
        m = self._market(symbol, closing=True)
        pos = self._position(m, side)
        if pos is None:
            raise ExchangeError("позиции на BloFin нет — стоп не поставлен")
        contracts = min(self._contracts(m, amount), pos["contracts"])
        if contracts <= 0:
            raise ExchangeError("размер стопа получился нулевым")
        self._log("order_request", kind="own_stop", symbol=symbol, side=side, contracts=text_num(contracts), stop=price)
        oid = self._tpsl(m, side, "stop", contracts, price)                              # фиксированный объём: не «вся позиция», иначе стоп задел бы чужие входы по тикеру
        self._log("order_ok", kind="own_stop", symbol=symbol, stop=price, contracts=text_num(contracts), order=oid)
        return {"status": "sent", "id": oid, "amount": float(contracts * self._spec(m)["cv"]), "price": price}

    def _cancel_tpsl(self, m, order_id):
        """Снимает один TP/SL-ордер; «уже исполнен / снят» — не ошибка. -> 1 / 0."""
        try:
            self._post("/api/v1/trade/cancel-tpsl", [{"tpslId": str(order_id), "instId": m["instId"]}], "снятие TP/SL")
            return 1
        except BlofinError as e:
            if e.code in NOT_FOUND_CODES:
                return 0
            raise

    def cancel_ids(self, symbol, ids):
        want = {str(i) for i in ids if i is not None}
        if not want:
            return 0
        m = self._market(symbol, closing=True)
        n = 0
        for oid in want & self.live_order_ids(symbol):
            n += self._cancel_tpsl(m, oid)
        self._log("order_ok", kind="cancel_ids", symbol=symbol, asked=len(want), removed=n)
        return n

    def _stops(self, m, side):
        want = "buy" if side == "short" else "sell"
        return [o for o in self._tpsl_rows(m["instId"]) if self._kind(o) == "stop" and str(o.get("side")) == want]

    def stop_prices(self, symbol, side):
        m = self._market(symbol, closing=True)
        return sorted(p for p in (self._trigger(o) or 0.0 for o in self._stops(m, side)) if p > 0)

    def clear_stops(self, symbol, side):
        m = self._market(symbol, closing=True)
        n = sum(self._cancel_tpsl(m, o["tpslId"]) for o in self._stops(m, side))
        self._log("order_ok", kind="clear_stops", symbol=symbol, removed=n)
        return n

    def clear_orders(self, symbol, side):
        """Снимает ВСЕ висящие reduce-only ордера закрытия позиции side: TP/SL (стопы и тейки) и обычные reduce-only ордера."""
        m = self._market(symbol, closing=True)
        want = "buy" if side == "short" else "sell"
        n = sum(self._cancel_tpsl(m, o["tpslId"]) for o in self._tpsl_rows(m["instId"]) if str(o.get("side")) == want)
        for o in self._resting_rows(m["instId"]):
            if str(o.get("reduceOnly")).lower() == "true" and str(o.get("side")) == want:
                n += self._cancel_resting(m, o.get("orderId"))
        self._log("order_ok", kind="clear_orders", symbol=symbol, removed=n)
        return n

    def _cancel_resting(self, m, order_id):
        try:
            self._post("/api/v1/trade/cancel-order", {"instId": m["instId"], "orderId": str(order_id)}, "снятие ордера")
            return 1
        except BlofinError as e:
            if e.code in NOT_FOUND_CODES:
                return 0
            raise

    def set_stop(self, symbol, side, price):
        """Переставляет стоп: новый (на всю позицию) ставится ПЕРВЫМ, потом снимаются старые — позиция ни на миг не остаётся без стопа. Тейки не трогаются."""
        m = self._market(symbol, closing=True)
        pos = self._position(m, side)
        if pos is None:
            return {"status": "skipped", "note": "позиции на BloFin нет — стоп не переставлялся", "symbol": symbol}
        self._log("order_request", kind="move_stop", symbol=symbol, side=side, contracts=text_num(pos["contracts"]), stop=price)
        old = self._stops(m, side)
        new_id = self._tpsl(m, side, "stop", None, price)
        for o in old:
            self._cancel_tpsl(m, o["tpslId"])
        self._log("order_ok", kind="move_stop", symbol=symbol, stop=price, removed_old=len(old), order=new_id)
        return {"status": "sent", "symbol": symbol, "stop": price, "removed_old": len(old), "order": new_id}

    # ---------- закрытие ----------
    def close_market(self, symbol, side, share=1.0):
        m = self._market(symbol, closing=True)
        if self._account_mode() == "hedge":                                             # long/short-режим: лонг и шорт — отдельные позиции, закрывается только указанная сторона
            if not side:                                                                # сторона не названа (тестовая позиция): закрываем единственную; открыты обе — не гадаем
                sides = {p["side"] for p in self._grouped(m["instId"]) if p["inst"] == m["instId"]}
                if len(sides) > 1:
                    return {"status": "skipped", "note": f"по {m['instId']} открыты и лонг, и шорт — укажите сторону (закройте нужную позицию в мониторинге)", "symbol": symbol}
                side = next(iter(sides), None)
            pos = self._position(m, side) if side else None
        else:
            pos = self._position(m)
        if pos is None:
            return {"status": "skipped", "note": "позиции на BloFin нет — закрывать нечего", "symbol": symbol}
        if side and pos["side"] != side:                                                # на бирже позиция в другую сторону — чужую не трогаем
            return {"status": "skipped", "note": f"на бирже позиция {pos['side']}, а закрывать нужно {side} — не трогаю", "symbol": symbol}
        part = min(1.0, max(0.0, float(share)))
        want = pos["contracts"] if part >= 0.999 else round_step(pos["contracts"] * Decimal(str(part)), self._spec(m)["lot"], ROUND_DOWN)
        res = self._reduce(m, symbol, pos["side"], want, f"share={part:g}")
        if part >= 0.999 and res.get("status") == "sent":                               # позиция закрыта целиком — висящие стопы и тейки больше не нужны
            try:
                self.clear_orders(symbol, pos["side"])
            except (NotConfigured, ExchangeError) as e:
                self._log("clear_after_close_failed", "warn", symbol=symbol, error=str(e)[:200])
        return res

    def close_amount(self, symbol, side, amount):
        m = self._market(symbol, closing=True)
        pos = self._position(m, side)
        if pos is None:
            return {"status": "skipped", "note": "позиции на BloFin нет — закрывать нечего", "symbol": symbol}
        want = min(self._contracts(m, amount), pos["contracts"])
        return self._reduce(m, symbol, side, want, "amount")

    def _reduce(self, m, symbol, side, contracts, how):
        """Закрытие по рынку (reduce-only) contracts контрактов. Чужие ордера не трогает."""
        s = self._spec(m)
        if contracts <= 0 or contracts < s["min"]:
            return {"status": "skipped", "note": "закрываемая часть меньше минимального ордера биржи", "symbol": symbol}
        self._log("order_request", kind="close", symbol=symbol, side=side, contracts=text_num(contracts), how=how)
        filled, _, order_id = self._market_order(m, side, contracts, True, "закрытие")
        if filled is None:                                                              # деталей нет: смотрим, что осталось от позиции
            left = self._position(m, side)
            if left is not None and left["contracts"] >= contracts * Decimal("0.999") and left["contracts"] > 0:
                filled = Decimal(0)
            else:
                filled = contracts
        if filled <= 0:
            raise ExchangeError(f"BloFin: закрытие не исполнилось ({m['instId']}, ордер {order_id}) — позиция осталась открытой.")
        if filled < contracts * Decimal("0.999"):
            raise ExchangeError(f"BloFin: закрыто {text_num(filled)} из {text_num(contracts)} контрактов — остаток позиции остался открытым.")
        closed = float(filled * s["cv"])
        self._log("order_ok", kind="close", symbol=symbol, order=order_id, closed=closed)
        return {"status": "sent", "symbol": symbol, "closed": closed, "order": order_id}

    def close_all(self):
        """Аварийно: все TP/SL и обычные ордера счёта снимаются, все позиции закрываются по рынку."""
        closed, errors, cancelled = [], [], 0
        self._log("close_all_start", "warn")
        try:
            pos = self.positions()
        except (NotConfigured, ExchangeError) as e:
            pos = []
            errors.append(f"состояние счёта: {e}")
        try:
            tpsl, resting = self._tpsl_rows(), self._resting_rows()
        except (NotConfigured, ExchangeError) as e:
            tpsl, resting = [], []
            errors.append(f"ордера счёта: {e}")
        for o in tpsl:
            m = self._market_of(o.get("instId"))
            try:
                if m is not None:
                    cancelled += self._cancel_tpsl(m, o["tpslId"])
            except (NotConfigured, ExchangeError) as e:
                errors.append(f"{o.get('instId')}: TP/SL не снят — {e}")
        for o in resting:                                                                # лимитные входы тоже снимаем: после «закрыть всё» ждущих ордеров быть не должно
            m = self._market_of(o.get("instId"))
            try:
                if m is not None:
                    cancelled += self._cancel_resting(m, o.get("orderId"))
            except (NotConfigured, ExchangeError) as e:
                errors.append(f"{o.get('instId')}: ордер не снят — {e}")
        for p in pos:
            try:
                r = self.close_market(p["symbol"], p["side"], 1.0)
                closed.append({"symbol": p["symbol"], "side": p["side"], "size": p["size"], "status": r.get("status", "sent")})
            except (NotConfigured, ExchangeError) as e:
                errors.append(f"{p['symbol']}: {e}")
        self._log("close_all_done", "warn", closed=len(closed), cancelled=cancelled, errors=errors)
        return {"closed": closed, "cancelled": cancelled, "errors": errors}

    # ---------- лимитный вход ----------
    def place_limit_entry(self, symbol, side, notional, price, leverage=1.0):
        """Лимитный вход: GTC-ордер стоит в стакане BloFin, пока не исполнится или его не снимут. Стоп и тейки к нему не прикрепить — их ставит protect() после исполнения.
        Цена округляется в пользу счёта (покупка — вниз к шагу цены, продажа — вверх). -> {"order_id", "amount", "price", ...}."""
        self._check_size(notional)
        m = self._market(symbol)
        s = self._spec(m)
        base = self.base_of(symbol)
        buy = side == "long"
        level = round_step(Decimal(str(price)), s["tick"], ROUND_DOWN if buy else ROUND_UP)
        if level <= 0:
            raise ExchangeError(f"Цена {price:g} не подходит под шаг цены контракта — ордер не отправлен.")
        lev_req = max(1.0, float(leverage))
        lev = max(1, int(min(lev_req, s["max_lev"])))
        contracts = self._contracts(m, Decimal(str(notional)) / level)
        if contracts <= 0 or contracts < s["min"]:
            raise ExchangeError(f"Объём {notional:.2f} $ меньше минимального ордера BloFin по {m['instId']}: {text_num(s['min'] * s['cv'])} {base} ≈ {float(s['min'] * s['cv'] * level):.2f} $.")
        if s["max_market"] is not None and contracts > s["max_market"]:
            raise ExchangeError(f"Объём {notional:.2f} $ больше лимита ордера BloFin по {m['instId']}.")
        self._account_mode()
        self._log("order_request", kind="limit_entry", symbol=symbol, side=side, notional=notional, price=float(level), leverage=lev, contracts=text_num(contracts))
        lev = self._set_leverage(m, lev, side)
        ps = self._ps(side)
        body = {"instId": m["instId"], "marginMode": margin_mode(), "positionSide": ps, "side": "buy" if buy else "sell", "orderType": "limit", "price": text_num(level), "size": text_num(contracts)}
        if ps == "net" and self.reduce_flag:
            body["reduceOnly"] = "false"
        order = self._place(m, body, "лимитный вход")
        amount = float(contracts * s["cv"])
        self._log("order_ok", kind="limit_entry", symbol=symbol, order=order["orderId"], price=float(level), leverage=lev, contracts=text_num(contracts))
        out = {"status": "sent", "order_id": order["orderId"], "symbol": symbol, "side": side, "amount": amount, "price": float(level), "notional": amount * float(level), "leverage": lev,
               "margin": amount * float(level) / lev}
        if lev != int(lev_req) and lev != lev_req:
            out.update(leverage_requested=lev_req, leverage_clamped=True)
        return out

    def order_state(self, order_id, symbol):
        m = self._market(symbol, closing=True)
        d = self._detail(m, order_id=order_id)
        if d is None:
            return {"status": "unknown", "filled": 0.0, "amount": 0.0, "avg": None}
        cv = self._spec(m)["cv"]
        status = {"live": "open", "effective": "open", "partially_filled": "open", "filled": "filled", "canceled": "canceled", "partially_canceled": "canceled"}.get(str(d.get("state")), "unknown")
        filled = float((_d(d.get("filledSize"), Decimal(0))) * cv)
        avg = _f(d.get("averagePrice"))
        return {"status": status, "filled": filled, "amount": float((_d(d.get("size"), Decimal(0))) * cv), "avg": avg if (filled and avg and avg > 0) else None}

    def cancel_order_id(self, order_id, symbol):
        """Снимает один ордер (а не все на контракте: на том же контракте могут стоять лимитки других конфигов)."""
        m = self._market(symbol, closing=True)
        d = self._detail(m, order_id=order_id)
        if d is None or str(d.get("state")) not in ("live", "partially_filled"):
            return {"status": "skipped", "note": "ордера в стакане уже нет (исполнен или снят)", "order_id": order_id}
        n = self._cancel_resting(m, order_id)
        self._log("order_ok", kind="cancel_order", symbol=symbol, order=order_id)
        return {"status": "sent" if n else "skipped", "order_id": order_id}


def verify_blofin(api_key, secret, passphrase, net="demo", base_url=None, transport=None, user_id=None, sleep=time.sleep, copy=False):
    """Проверяет присланные ключ, секрет и passphrase BloFin ПЕРЕД сохранением. -> {"account": {...}, "permissions": ...}; ValueError с понятным текстом.
    Проверяется: подпись и passphrase (запросом баланса), режим позиций (net или long/short — принимаются оба; результат в position_mode), права ключа (запрос /user/query-apikey: ключ только для чтения или с правом вывода / перевода
    отклоняется; если биржа не отдала права в понятном виде — ключ принимается, а в журнале остаётся запись).
    copy=True — ключ счёта copy trading: баланс и режим читаются из /copytrading/*, а в настройках счёта (GET /copytrading/config) должна быть роль «трейдер» (roleType = 1): подписчик торговать не может.
    В ответе тогда ещё "copy": True и "nick" — ник лидера."""
    api_key, secret, passphrase = (api_key or "").strip(), (secret or "").strip(), (passphrase or "").strip()
    if net not in URLS:
        raise ValueError("Сеть BloFin: live (боевая) или demo (демо-торговля).")
    if not KEY_RE.match(api_key):
        raise ValueError("API-ключ BloFin — это 16–64 латинские буквы, цифры и дефисы (создаётся на blofin.com → APIs → Create API Key).")
    if not SECRET_RE.match(secret):
        raise ValueError("Секрет BloFin (Secret Key) — это 16–128 латинских букв и цифр; он показывается один раз при создании ключа.")
    if not PASS_RE.match(passphrase):
        raise ValueError("Passphrase — слово, которое вы задали при создании ключа (до 64 символов, без пробелов).")
    trade_log("verify_start", user=user_id, exchange="blofin", net=net, api_key=_mask(api_key), copy=bool(copy))
    if copy:
        from .blofin_copy import BlofinCopyAdapter
        a = BlofinCopyAdapter(api_key, secret, net, passphrase=passphrase, base_url=base_url, transport=transport, sleep=sleep)
    else:
        a = BlofinAdapter(api_key, secret, net, passphrase=passphrase, base_url=base_url, transport=transport, sleep=sleep)
    a.user_id = user_id
    nick = None
    try:
        acc = a.account()
        mode = a._account_mode()
        if copy:
            cfg = a._get("/api/v1/copytrading/config", what="настройки copy trading") or {}
            cfg = cfg[0] if isinstance(cfg, list) and cfg else cfg
            if isinstance(cfg, dict):
                nick = cfg.get("nickName") or None
                if str(cfg.get("roleType")) != "1":
                    raise ValueError("Этот счёт copy trading — не лидер-трейдер (роль «General user»): торговать им нельзя, а подписчикам ордера не копируются. Нужен ключ счёта трейдера (Copy Trading → Become a trader → API).")
    except (NotConfigured, ExchangeError) as e:
        raise ValueError(str(e))
    perms = None
    try:
        info = a._get("/api/v1/user/query-apikey", what="права ключа")
    except (NotConfigured, ExchangeError) as e:
        info = None
        trade_log("verify_role", "warn", user=user_id, exchange="blofin", net=net, note=f"права ключа не прочитались: {str(e)[:200]}")
    row = info[0] if isinstance(info, list) and info else info
    if isinstance(row, dict):
        perms = {k: v for k, v in row.items() if k not in ("apiKey", "secretKey", "passphrase")}
        trade_log("verify_role", user=user_id, exchange="blofin", net=net, permissions=str(perms)[:400])
        if str(row.get("readOnly")).lower() in ("1", "true"):
            raise ValueError("Это ключ только для чтения (Read only): торговать им нельзя. Создайте ключ с правом торговли (Transaction) и БЕЗ права вывода средств.")
        words = [w.lower() for w in _walk_strings({k: v for k, v in perms.items() if k.lower() not in ("apiname", "uid", "ips", "ip", "remark")})]
        if any("withdraw" in w for w in words):
            raise ValueError("У ключа есть право вывода средств — такой ключ не принимается. Создайте новый ключ API без права Withdraw (только торговля фьючерсами).")
        if any("transfer" in w for w in words) and net == "live":
            raise ValueError("У ключа есть право переводов (Transfer) — такой ключ не принимается. Создайте новый ключ API только с правом торговли.")
    trade_log("verify_ok", user=user_id, exchange="blofin", net=net, api_key=_mask(api_key), equity=acc.get("equity"))
    return {"account": acc, "permissions": perms, "net": net, "position_mode": mode, "copy": bool(copy), "nick": nick}
