"""RISEx (risex.trade, полностью ончейн-биржа бессрочных контрактов на RISE Chain): адаптер торговли по публичному REST API (https://developer.rise.trade).

Только для режима TradFi (золото, серебро, нефть, ETF SPY / QQQ как замена индексам): в крипто-автомоде RISEx не участвует. Входит рыночным ордером или (если в конфиге включён вход лимиткой)
лимитным GTC-ордером на откат: после его исполнения бот ставит стоп и тейки от реальной цены; вход «по ходу цены» (пробой) ордера на бирже не ставит — бот ждёт цену сам.

Как это устроено на стороне RISEx (по документации и проверено на тестовой сети с одноразовым кошельком):
 * основной кошелёк (аккаунт) хранит средства и позиции, а ордера подписывает отдельный «ключ-подписант» (API-кошелёк): его создают на сайте RISEx, раздел API, и регистрируют на аккаунте.
   Боту нужны адрес аккаунта (он публичный) и приватный ключ подписанта: вывести средства этим ключом нельзя. Ключ основного кошелька бот не принимает;
 * каждое действие — EIP-712-подпись «VerifyWitness» ключом подписанта, где подписывается хэш действия (ордер, плечо, отмена); у подписи одноразовый номер (nonce: якорь + бит 0…207),
   поэтому повтор того же запроса второй раз не исполнится. Сервер сам платит газ;
 * размеры и цены ордера — целые «шаги» и «тики» рынка (step_size / step_price), рыночный ордер — это IOC с границей цены (проскальзывание), а не «любая цена»; в тонком стакане он может
   не исполниться (тогда биржа отвечает «Order not filled» и позиции нет);
 * стоп и тейк — отдельные TP/SL-ордера (триггерные, reduce-only, хранятся на сервере RISEx и срабатывают по ценам RISEx — марке). Стоп ставится «на всю позицию»
   (size_percent_bps = 10000 — он следует за размером позиции после частичных тейков), тейки — фиксированным размером. К ордеру на вход TP/SL по подписи прикрепить нельзя — ставятся после входа.
   Обёртка с доступом по JWT не используется;
 * позиция одна на рынок (кросс-маржа по умолчанию), шорт — отрицательный размер.

ВАЖНО: подписи, ордера, стоп и тейк, отмена, плечо и чтение позиций проверены на тестовой сети RISEx (https://api.testnet.rise.trade) одноразовым кошельком; на основной сети код с реальными деньгами
не запускался — сначала прогоните его на тестовой сети (при подключении выбирается сеть).
"""
import base64
import os
import re
import threading
import time
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal

from .tradelog import trade_error, trade_log
from .trading import DEFAULT_MAX_USD, ExchangeAdapter, ExchangeError, NotConfigured

URLS = {"mainnet": "https://api.rise.trade", "testnet": "https://api.testnet.rise.trade"}
NETS = {"mainnet": "основная сеть", "testnet": "тестовая сеть"}
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
KEY_RE = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
WAD = Decimal(10) ** 18
MAX_NONCE_INDEX = 207                   # бит nonce 0…207 включительно (208 и выше биржа отклоняет)
NONCE_TRIES = 3                         # сколько раз действие отправляется, если биржа отвергает номер подписи
QUOTE = "USDC"
SIDE_BUY, SIDE_SELL = 0, 1
ORDER_MARKET, ORDER_LIMIT = 0, 1
TIF_GTC, TIF_GTT, TIF_FOK, TIF_IOC = 0, 1, 2, 3
# числовые коды перечислений, которые входят в подпись TP/SL (подобраны на тестовой сети: неверный код — 403 «signature does not match signer»)
ENUM_SIDE = {"BUY": 0, "SELL": 1}
ENUM_STOP = {"TAKE_PROFIT": 0, "STOP_LOSS": 1}
ENUM_OPTION = {"LAST_TRADED_PRICE": 0, "MARK_PRICE": 1}
ENUM_TIF = {"GTC": 0, "GTT": 1, "FOK": 2, "IOC": 3}
ACCEPTED = "TPSL_ORDER_STATUS_ACCEPTED"

EIP712_DOMAIN = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"}, {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}]
T_WITNESS = [{"name": "account", "type": "address"}, {"name": "target", "type": "address"}, {"name": "hash", "type": "bytes32"}, {"name": "nonceAnchor", "type": "uint48"},
             {"name": "nonceBitmap", "type": "uint8"}, {"name": "deadline", "type": "uint32"}]
T_TPSL = [{"name": "account", "type": "address"}, {"name": "marketId", "type": "uint64"}, {"name": "side", "type": "uint8"}, {"name": "size", "type": "string"}, {"name": "stopType", "type": "uint8"},
          {"name": "stopPrice", "type": "string"}, {"name": "limitPrice", "type": "string"}, {"name": "orderType", "type": "uint8"}, {"name": "stopPriceOption", "type": "uint8"},
          {"name": "tif", "type": "uint8"}, {"name": "deadline", "type": "uint32"}, {"name": "sizePercentBps", "type": "uint32"}]
T_CANCEL_TPSL = [{"name": "account", "type": "address"}, {"name": "orderId", "type": "string"}, {"name": "deadline", "type": "uint32"}]
T_CANCEL_ALL_TPSL = [{"name": "account", "type": "address"}, {"name": "marketId", "type": "uint64"}, {"name": "deadline", "type": "uint32"}]

# понятные тексты для типичных ответов биржи: (часть сообщения, текст). Незнакомое показывается как есть.
ERRORS = (
    ("not registered", "аккаунт не зарегистрирован на RISEx (нужен депозит или зарегистрированный ключ API)"),
    ("SignerNotAuthorized", "ключ-подписант не авторизован на этом аккаунте — создайте API-кошелёк на RISEx (раздел API) и подключите заново: /risex"),
    ("signature does not match signer", "подпись не совпала с ключом-подписантом (ключ не от этого аккаунта?)"),
    ("not enough balance", "не хватает баланса / маржи"),
    ("InsufficientMargin", "не хватает маржи"),
    ("stop loss price must be", "цена стопа с неверной стороны от текущей цены контракта"),
    ("take profit price must be", "цена тейка с неверной стороны от текущей цены контракта"),
    ("reduce-only mode", "рынок RISEx сейчас в режиме «только закрытие»"),
    ("not available for trading", "рынок RISEx сейчас недоступен для торговли"),
    ("under maintenance", "RISEx на техническом обслуживании"),
    ("TAKE_PROFIT orders allowed", "достигнут лимит TAKE_PROFIT-ордеров на рынок (RISEX_MAX_TP_PER_MARKET)"),
    ("Maximum TP/SL", "достигнут лимит TP/SL-ордеров на позицию"),
    ("quota", "исчерпан лимит запросов RISEx"),
)


def explain(message):
    text = str(message or "")
    for part, ru in ERRORS:
        if part.lower() in text.lower():
            return f"{ru} [{text[:160]}]"
    return text[:300] or "ошибка"


class RisexError(ExchangeError):
    """Ошибка RISEx: код gRPC (InvalidArgument, FailedPrecondition …), HTTP-статус и исходный текст."""
    def __init__(self, msg, code=None, status=None, raw=""):
        super().__init__(msg)
        self.code, self.status, self.raw = code, status, raw or ""

    @property
    def nonce_problem(self):
        """Номер подписи занят / устарел / неверен: транзакция откатилась, ничего не исполнено — повторить с другим номером безопасно. Биржа говорит это по-разному:
        кодом («NonceUsed», «InvalidNonceIndex») или текстом («PlaceOrder reverted: permit nonce already used or stale (anchor=2, index=1, tx=0x…)»)."""
        low = self.raw.lower()
        return "nonce" in low and any(x in low for x in ("used", "stale", "invalid", "expired"))

    @property
    def used_nonce(self):
        """(якорь, бит) отвергнутого номера, если биржа назвала его в тексте ошибки: «anchor=2, index=1»."""
        m = re.search(r"anchor\s*[=:]\s*(\d+)\D{1,12}?index\s*[=:]\s*(\d+)", self.raw, re.I)
        return (int(m.group(1)), int(m.group(2))) if m else None


def _requests_transport(method, url, headers, params, body, timeout):
    import requests
    r = requests.request(method, url, headers=headers, params=params, json=body, timeout=timeout)
    try:
        payload = r.json() if (r.status_code != 204 and r.content) else None
    except ValueError:
        payload = None
    return r.status_code, payload, dict(r.headers)


def _d(x, default=None):
    try:
        return Decimal(str(x))
    except Exception:
        return default


def _f(x, default=None):
    v = _d(x)
    return float(v) if v is not None else default


def wad(raw):
    """Число из ответа на размещение ордера: целое в масштабе 1e18 («100000000000000000» = 0.1)."""
    v = _d(raw)
    return v / WAD if v is not None else Decimal(0)


def text_num(d):
    """Decimal -> строка без экспоненты и без лишних нулей (одна и та же строка идёт и в подпись, и в тело запроса)."""
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def round_step(value, step, mode=ROUND_DOWN):
    return (value / step).to_integral_value(rounding=mode) * step


def _w(v):
    return int(v).to_bytes(32, "big")


def _mask(addr):
    return f"{addr[:6]}…{addr[-4:]}" if addr and len(addr) > 12 else ""


class Nonces:
    """Выдача (якорь, бит) для подписей: состояние берётся с биржи (GET /v1/nonce-state), дальше счётчик ведётся локально; после любой ошибки номера или раз в TTL секунд — заново с биржи
    (аккаунтом можно торговать и с сайта, он расходует те же номера). Назад номер не идёт: ответ биржи про состояние может отставать от только что исполненных действий (после
    действия номер в ответе ещё прежний) — выданные номера запоминаются (floor), и свежее состояние берётся только если оно впереди."""
    def __init__(self, fetch, ttl=20.0, clock=time.monotonic):
        self.fetch, self.ttl, self.clock = fetch, ttl, clock
        self.state, self.ts, self.floor = None, 0.0, (0, 0)
        self.lock = threading.Lock()

    def take(self):
        with self.lock:
            if self.state is None or self.clock() - self.ts > self.ttl:
                self.state, self.ts = max(self.fetch(), self.floor), self.clock()
            anchor, idx = self.state
            if idx > MAX_NONCE_INDEX:
                anchor, idx = anchor + 1, 0
            self.state = self.floor = (anchor, idx + 1)
            return anchor, idx

    def invalidate(self, used=None):
        """Состояние читается с биржи заново. used — (якорь, бит), который биржа назвала занятым: он и всё до него выдано не будет, даже если биржа ещё отдаёт старое состояние."""
        with self.lock:
            self.state = None
            if used:
                self.floor = max(self.floor, (used[0], used[1] + 1))


class RisexClient:
    """REST-клиент RISEx с подписью действий (EIP-712). Сетевые вызовы — через transport(method, url, headers, params, body, timeout) -> (status, payload, headers): так он подменяется в тестах."""
    def __init__(self, account, signer_key, net="mainnet", base_url=None, transport=None, now=time.time, sleep=time.sleep):
        try:
            from eth_account import Account
            from eth_utils import keccak, to_checksum_address
        except ImportError as e:
            raise NotConfigured("Для RISEx нужна библиотека eth-account (pip install eth-account).") from e
        self._keccak = keccak
        self.net = net if net in URLS else "mainnet"
        self.base_url = (base_url or os.getenv("RISEX_API_URL") or URLS[self.net]).rstrip("/")
        self.account = to_checksum_address(account)
        self._key = Account.from_key(signer_key if str(signer_key).startswith("0x") else "0x" + str(signer_key))
        self.signer = self._key.address
        self._transport = transport or _requests_transport
        self._now, self._sleep = now, sleep
        self._domain_cache = self._router = None
        self.nonces = Nonces(self._fetch_nonce)
        self.user_id = None

    # ---------- HTTP ----------
    def _error(self, status, payload, what):
        err = (payload or {}).get("error") if isinstance(payload, dict) else None
        code = (err or {}).get("code") if isinstance(err, dict) else None
        msg = (err or {}).get("message") if isinstance(err, dict) else None
        raw = str(msg or payload or f"HTTP {status}")
        trade_log("exchange_fail", "error", user=self.user_id, exchange="risex", what=what, http=status, code=code, message=raw[:400])
        return RisexError(f"RISEx, {what}: {explain(raw)}", code, status, raw)

    def request(self, method, path, params=None, body=None, what="запрос", retry=True):
        """GET повторяется при сбое сети / 5xx / 429; POST — только при 429 (ордер не мог исполниться), иначе повтор мог бы открыть вторую позицию."""
        url = self.base_url + path
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        last = None
        for attempt in range(3):
            try:
                status, payload, rh = self._transport(method, url, headers, params, body, 30 if method == "POST" else 20)
            except Exception as e:
                last = e
                if method == "POST" or not retry:
                    break
                self._sleep(min(1.0 * (attempt + 1), 2.0))
                continue
            if status == 429 and attempt < 2:
                self._sleep(min(float((rh or {}).get("Retry-After") or (rh or {}).get("retry-after") or 1.1), 3.0))
                continue
            if status >= 500 and method == "GET" and retry and attempt < 2:
                last = ExchangeError(f"HTTP {status}")
                self._sleep(1.0)
                continue
            if status >= 400:
                raise self._error(status, payload, what)
            return (payload or {}).get("data", payload) if isinstance(payload, dict) else payload
        trade_error("exchange_fail", last or RuntimeError("нет ответа"), user=self.user_id, what=what, exchange="risex")
        raise ExchangeError(f"RISEx, {what}: нет ответа от биржи ({type(last).__name__ if last else 'ошибка'}: {str(last)[:150]})") from last

    def get(self, path, params=None, what="запрос"):
        return self.request("GET", path, params=params, what=what)

    def post(self, path, body, what="запрос"):
        return self.request("POST", path, body=body, what=what)

    # ---------- подписи ----------
    def domain(self):
        if self._domain_cache is None:
            from eth_utils import to_checksum_address
            d = self.get("/v1/auth/eip712-domain", what="параметры подписи")
            self._domain_cache = {"name": d["name"], "version": d["version"], "chainId": int(d["chain_id"]), "verifyingContract": to_checksum_address(d["verifying_contract"])}
        return self._domain_cache

    def router(self):
        if self._router is None:
            from eth_utils import to_checksum_address
            self._router = to_checksum_address(self.get("/v1/system/config", what="адреса контрактов")["addresses"]["router"])
        return self._router

    def _sign(self, primary, fields, message):
        from eth_account.messages import encode_typed_data
        typed = {"types": {"EIP712Domain": EIP712_DOMAIN, primary: fields}, "primaryType": primary, "domain": self.domain(), "message": message}
        return self._key.sign_message(encode_typed_data(full_message=typed))

    @staticmethod
    def _sig65(signed):
        """r ‖ s ‖ v (65 байт) в base64 — формат подписи TP/SL-запросов."""
        v = signed.v if signed.v in (27, 28) else signed.v + 27
        return base64.b64encode(signed.r.to_bytes(32, "big") + signed.s.to_bytes(32, "big") + bytes([v])).decode()

    @staticmethod
    def _sig_compact(signed):
        """EIP-2098 (64 байта: r ‖ yParityAndS) в base64 — формат подписи в permit."""
        s = signed.s.to_bytes(32, "big")
        if signed.v in (28, 1):
            s = bytes([s[0] | 0x80]) + s[1:]
        return base64.b64encode(signed.r.to_bytes(32, "big") + s).decode()

    def _fetch_nonce(self):
        st = self.get(f"/v1/nonce-state/{self.account}", what="номер подписи")
        return int(st["nonce_anchor"]), int(st["current_bitmap_index"])

    def action_hash(self, selector, *words):
        return self._keccak(self._keccak(selector.encode()) + b"".join(_w(x) for x in words))

    def permit(self, action_hash, anchor, idx):
        """Разрешение на действие: подпись «VerifyWitness» ключом-подписантом (target — адрес роутера, а не контракта подписей: иначе биржа восстановит случайный адрес)."""
        deadline = int(self._now()) + 300
        signed = self._sign("VerifyWitness", T_WITNESS, {"account": self.account, "target": self.router(), "hash": action_hash, "nonceAnchor": anchor, "nonceBitmap": idx, "deadline": deadline})
        return {"account": self.account, "signer": self.signer, "nonce_anchor": str(anchor), "nonce_bitmap_index": idx, "deadline": deadline, "signature": self._sig_compact(signed)}

    def permitted(self, path, action_hash, make_body, what):
        """Действие с permit: берёт свободный номер подписи; если биржа ответила, что номер занят / устарел / неверен (транзакция откатилась, ничего не исполнено), — берёт состояние заново
        (отвергнутый номер больше не выдаётся) и повторяет: до трёх попыток всего, номер могли занять и с сайта."""
        for attempt in range(NONCE_TRIES):
            anchor, idx = self.nonces.take()
            try:
                return self.post(path, make_body(self.permit(action_hash, anchor, idx)), what=what)
            except RisexError as e:
                if e.nonce_problem:
                    self.nonces.invalidate(e.used_nonce or (anchor, idx))
                    trade_log("risex_nonce_retry", "warn", user=self.user_id, what=what, anchor=anchor, index=idx, attempt=attempt + 1, message=e.raw[:200])
                    if attempt + 1 < NONCE_TRIES:
                        self._sleep(0.5)                                       # индексатор биржи успевает показать свежее состояние
                        continue
                raise
            except ExchangeError:
                self.nonces.invalidate()
                raise

    def signed_body(self, primary, fields, message, body):
        """Тело запроса для TP/SL: подпись типизированных данных (без permit) в поле signature."""
        signed = self._sign(primary, fields, message)
        return {**body, "signer": self.signer, "signature": self._sig65(signed), "deadline": message["deadline"]}


class RisexAdapter(ExchangeAdapter):
    """RISEx: торговля на подключённом аккаунте ключом-подписантом. Символ стратегии «XAU/USDT:USDT» -> рынок «XAU/USDC»."""
    name = "risex"
    label = "RISEx"
    quote = QUOTE
    real = True
    min_notional = 0.0               # минимум задаёт рынок (min_order_size × цена) — проверяется при размещении

    def __init__(self, account="", signer_key="", net="mainnet", max_usd=None, base_url=None, transport=None, markets_ttl=60.0, sleep=time.sleep):
        self.account_addr, self.signer_key = (account or "").strip(), (signer_key or "").strip()
        self.net = net if net in URLS else "mainnet"
        self.testnet = self.net == "testnet"
        self.max_usd = float(max_usd if max_usd is not None else (os.getenv("TRADE_MAX_USD") or DEFAULT_MAX_USD))
        self._base_url, self._transport = base_url, transport
        self._client = None
        self._markets = None
        self._markets_ts = 0.0
        self._markets_ttl = markets_ttl
        self._sleep = sleep
        self.user_id = None

    def describe(self):
        return {**super().describe(), "label": self.label, "net": self.net}

    def _log(self, event, level="info", **f):
        trade_log(event, level, user=self.user_id, exchange=self.name, testnet=self.testnet, net=self.net, **f)

    @staticmethod
    def slippage_pct():
        """Граница цены рыночного входа, % от марки (RISEX_SLIPPAGE_PCT, по умолчанию 1): дальше ордер не исполняется (IOC). Выход при необходимости расширяет границу."""
        try:
            return min(max(float(os.getenv("RISEX_SLIPPAGE_PCT") or 1.0), 0.05), 20.0)
        except ValueError:
            return 1.0

    # ---------- клиент ----------
    def client(self):
        if self._client is None:
            if not (ADDR_RE.match(self.account_addr) and KEY_RE.match(self.signer_key)):
                self._log("not_configured", "warn", account=bool(self.account_addr), key=bool(self.signer_key))
                raise NotConfigured("Счёт RISEx не подключён — отправьте боту /risex (адрес аккаунта и ключ API-кошелька).")
            c = RisexClient(self.account_addr, self.signer_key, self.net, self._base_url, self._transport)
            c.user_id = self.user_id
            self._client = c
        self._client.user_id = self.user_id
        return self._client

    # ---------- рынки ----------
    def markets(self, refresh=False):
        now = time.monotonic()
        if self._markets is None or refresh or now - self._markets_ts > self._markets_ttl:
            data = self.client().get("/v1/markets", what="рынки")
            self._markets = list((data or {}).get("markets") or [])
            self._markets_ts = now
        return self._markets

    @staticmethod
    def base_of(symbol):
        return symbol.split("/")[0].upper()

    @staticmethod
    def _name(m):
        return str(m.get("display_name") or (m.get("config") or {}).get("name") or "")

    def _find(self, symbol):
        base = self.base_of(symbol)
        found = [m for m in self.markets() if self._name(m).upper() == f"{base}/{QUOTE}" and "deprecated" not in self._name(m).lower()]
        found.sort(key=lambda m: (not m.get("active", True), not (m.get("config") or {}).get("unlocked", True)))      # рабочий рынок раньше выключенного (бывают дубли с одним названием)
        return found[0] if found else None

    def _market(self, symbol, closing=False):
        base = self.base_of(symbol)
        m = self._find(symbol)
        if m is None:
            near = sorted({self._name(x).split("/")[0] for x in self.markets() if (x.get("category") or "") in ("commodity", "index_etf", "stocks")})
            raise ExchangeError(f"На RISEx нет рынка {base}/{QUOTE} — вход по {symbol} невозможен." + (f" Есть: {', '.join(near[:40])}" if near else ""))
        cfg = m.get("config") or {}
        if not closing:
            if not m.get("active", True) or not cfg.get("unlocked", True):
                raise ExchangeError(f"Рынок {base} на RISEx сейчас закрыт для торговли.")
            if m.get("reduce_only"):
                raise ExchangeError(f"Рынок {base} на RISEx принимает только закрытие позиций.")
            if m.get("post_only"):
                raise ExchangeError(f"Рынок {base} на RISEx сейчас только для пассивных (post-only) ордеров — рыночный вход невозможен.")
        return m

    @staticmethod
    def _cfg(m):
        c = m.get("config") or {}
        return {"step": _d(c.get("step_size"), Decimal("0.0001")), "tick": _d(c.get("step_price"), Decimal("0.01")), "min_size": _d(c.get("min_order_size"), Decimal(0)),
                "max_lev": _f(c.get("max_leverage"), 1.0), "band": _f(c.get("match_price_band"), 0.02) or 0.02}

    def _fresh_mark(self, m):
        """Свежая марк-цена рынка (минуя 5-минутный кеш сервера)."""
        data = self.client().get("/v1/markets", params={"market_ids": str(m["market_id"]), "force_refresh": "true"}, what="цена")
        rows = (data or {}).get("markets") or []
        fresh = next((x for x in rows if str(x.get("market_id")) == str(m["market_id"])), None) or m
        price = _f(fresh.get("mark_price"), 0.0) or _f(fresh.get("last_price"), 0.0)
        if not price or price <= 0:
            raise ExchangeError("RISEx: нет текущей цены рынка")
        return price

    def last_price(self, symbol):
        return self._fresh_mark(self._market(symbol, closing=True))

    def check_symbol(self, symbol):
        base = self.base_of(symbol)
        m = self._find(symbol)
        if m is None:
            known = sorted({self._name(x).split("/")[0] for x in self.markets()})
            return {"ok": False, "symbol": base, "note": f"на RISEx нет рынка {base}/{QUOTE}; доступны: {', '.join(known[:50])}"}
        cfg = m.get("config") or {}
        note = ""
        if not m.get("active", True) or not cfg.get("unlocked", True):
            note = "рынок закрыт для торговли"
        elif m.get("reduce_only"):
            note = "рынок принимает только закрытие позиций"
        elif m.get("post_only"):
            note = "рынок только для пассивных (post-only) ордеров"
        try:
            price = self._fresh_mark(m)
        except ExchangeError:
            price = None
        return {"ok": True, "symbol": base, "price": price, "max_leverage": _f(cfg.get("max_leverage")), "note": note,
                "min_order": f"{cfg.get('min_order_size')} {base}" if cfg.get("min_order_size") else None}

    def min_order_value(self, symbol=None, price=None):
        m = self._market(symbol, closing=True)
        px = price or self._fresh_mark(m)
        return float(self._cfg(m)["min_size"]) * px

    # ---------- состояние счёта ----------
    def _portfolio(self):
        return self.client().get("/v1/portfolio/details", params={"account": self.client().account}, what="портфель") or {}

    def _market_by_id(self, market_id):
        return next((m for m in self.markets() if str(m.get("market_id")) == str(market_id)), None)

    def positions(self):
        out = []
        for p in (self._portfolio().get("positions") or []):
            size = _d(p.get("size"), Decimal(0))
            if not size:
                continue
            name = p.get("market_name") or self._name(self._market_by_id(p.get("market_id")) or {}) or f"?/{QUOTE}"
            long_ = size > 0                                      # сторона — по знаку размера (поле side в портфеле у шорта показывает 0)
            mark, entry = _f(p.get("mark_price")), _f(p.get("avg_entry_price"))
            liq = _f(p.get("liquidation_price"))
            out.append({"symbol": name, "side": "long" if long_ else "short", "size": float(abs(size)), "entry": entry, "mark": mark, "liq": liq if liq and liq > 0 else None,
                        "pnl_usd": _f(p.get("unrealized_pnl")), "leverage": _f(p.get("leverage")), "margin": _f(p.get("initial_margin_requirement")) or _f(p.get("margin_balance")),
                        "notional": float(abs(size)) * (mark or entry or 0.0), "id": p.get("market_id")})
        return out

    def account(self):
        s = self._portfolio().get("summary") or {}
        return {"equity": _f(s.get("total_account_value")) if s.get("total_account_value") not in (None, "") else _f(s.get("cross_margin_balance")),
                "free": _f(s.get("free_collateral")), "used": _f(s.get("total_initial_margin")), "balance": _f(s.get("usdc_balance")),
                "in_liquidation": bool(s.get("in_liquidation")), "risk": s.get("risk_level")}

    def _tpsl_orders(self, m=None, statuses=(ACCEPTED,)):
        params = {"account": self.client().account, "limit": 1000, "statuses": list(statuses)}
        if m is not None:
            params["market_id"] = str(m["market_id"])
        return list((self.client().get("/v1/orders/tpsl", params=params, what="TP/SL-ордера") or {}).get("orders") or [])

    @staticmethod
    def max_takes():
        """Сколько TAKE_PROFIT-ордеров биржа разрешает на один рынок (RISEX_MAX_TP_PER_MARKET, по умолчанию 10; 0 — не проверять)."""
        try:
            return max(0, int(float(os.getenv("RISEX_MAX_TP_PER_MARKET") or 10)))
        except ValueError:
            return 10

    def takes_cap(self, symbol, takes_count):
        """Не больше max_takes() TAKE_PROFIT-ордеров на рынок (в том числе чужих и от других входов): уже стоящие + тейки этого входа. Проверяется до ордера — иначе вход прошёл бы, а тейки
        биржа отвергла бы, и позицию пришлось бы закрывать. -> причина отказа или None. Не удалось прочитать ордера — исключение (вход не отправляется)."""
        limit = self.max_takes()
        if not limit or not takes_count:
            return None
        m = self._market(symbol)
        now = sum(1 for o in self._tpsl_orders(m) if o.get("stop_type") == "TAKE_PROFIT")
        if now + takes_count > limit:
            return (f"на RISEx по {self._name(m) or symbol} уже стоит {now} TAKE_PROFIT-ордеров, а этот вход добавит ещё {takes_count}: биржа разрешает не больше {limit} на рынок "
                    f"(RISEX_MAX_TP_PER_MARKET) — позиция не открыта. Войти получится, когда часть позиций закроется")
        return None

    def _resting(self, m=None):
        params = {"account": self.client().account, "limit": "100"}
        if m is not None:
            params["market_id"] = str(m["market_id"])
        return list((self.client().get("/v1/orders/open", params=params, what="ордера") or {}).get("orders") or [])

    def open_orders(self):
        out = []
        for o in self._tpsl_orders():
            m = self._market_by_id(o.get("market_id")) or {}
            kind = "take" if o.get("stop_type") == "TAKE_PROFIT" else "stop"
            out.append({"symbol": self._name(m) or f"?/{QUOTE}", "side": str(o.get("side") or "").lower(), "type": kind, "amount": _f(o.get("size")), "price": _f(o.get("stop_price")),
                        "trigger": _f(o.get("stop_price")), "reduce_only": True, "ts": int((_f(o.get("created_at"), 0) or 0) * 1000) or None})
        for o in self._resting():
            m = self._market_by_id(o.get("market_id")) or {}
            step, tick = self._cfg(m)["step"], self._cfg(m)["tick"]
            out.append({"symbol": self._name(m) or f"?/{QUOTE}", "side": "sell" if o.get("side") == SIDE_SELL else "buy", "type": "limit", "amount": float(Decimal(o.get("size_steps") or 0) * step),
                        "price": float(Decimal(o.get("price_ticks") or 0) * tick), "trigger": None, "reduce_only": bool(o.get("reduce_only")), "ts": None})
        return out

    def fills(self, limit=20):
        rows = (self.client().get("/v1/trade-history", params={"account": self.client().account, "limit": limit}, what="сделки") or {}).get("trades") or []
        out = []
        for t in rows[:limit]:
            m = self._market_by_id(t.get("market_id")) or {}
            ns = _f(t.get("time"), 0) or 0
            out.append({"symbol": self._name(m) or f"?/{QUOTE}", "side": str(t.get("side") or "").lower(), "amount": _f(t.get("size")), "price": _f(t.get("price")), "fee": _f(t.get("fee")),
                        "pnl": t.get("realized_pnl") or None, "ts": int(ns / 1e6) if ns else None})
        return out

    def _position(self, m, side=None):
        """Позиция на рынке m (и стороне side, если задана) из портфеля: {"size" (Decimal, >0), "side", "entry"} или None."""
        for p in (self._portfolio().get("positions") or []):
            size = _d(p.get("size"), Decimal(0))
            if size and str(p.get("market_id")) == str(m["market_id"]):
                s = "long" if size > 0 else "short"
                if side is None or side == s:
                    return {"size": abs(size), "side": s, "entry": _f(p.get("avg_entry_price"))}
        return None

    # ---------- ордера ----------
    def _check_size(self, notional):
        if notional > self.max_usd + 1e-9:
            raise ExchangeError(f"Объём {notional:.2f} $ больше лимита TRADE_MAX_USD={self.max_usd:g} $ — ордер не отправлен.")
        if notional <= 0:
            raise ExchangeError("Объём ордера должен быть больше нуля.")

    def _set_leverage(self, m, lev):
        c = self.client()
        mid = int(m["market_id"])
        h = c.action_hash("RISE_PERPS_UPDATE_LEVERAGE_V1", mid, int(lev))
        c.permitted("/v1/account/leverage", h, lambda permit: {"market_id": str(mid), "leverage": str(int(lev)), "permit_params": permit}, f"плечо {int(lev)}×")

    def _market_order(self, m, side, steps, ref, slip_pct, reduce_only=False, what="ордер"):
        """Рыночный ордер (IOC с границей цены slip_pct % от ref). -> (исполнено, средняя цена, ответ). Не исполнилось ничего — исполнено 0 (ордер при этом отправлен и отменён биржей)."""
        c = self.client()
        cfg = self._cfg(m)
        mid = int(m["market_id"])
        slip = min(max(slip_pct, 0.05), cfg["band"] * 100 * 0.9) / 100               # граница не шире допустимого биржей отклонения от марки (match_price_band)
        buy = (side == "long") != bool(reduce_only)                                    # вход лонг и закрытие шорта — покупка; вход шорт и закрытие лонга — продажа
        px =Decimal(str(ref)) * (Decimal(1) + Decimal(str(slip)) if buy else Decimal(1) - Decimal(str(slip)))
        ticks = int((px / cfg["tick"]).to_integral_value(rounding=ROUND_UP if buy else ROUND_DOWN))
        if not 0 < ticks <= 16_777_215:
            raise ExchangeError(f"Цена {px:g} не укладывается в шаг цены рынка — ордер не отправлен.")
        if not 0 < steps <= 4_294_967_295:
            raise ExchangeError("Размер ордера вне допустимых границ.")
        flags = (SIDE_BUY if buy else SIDE_SELL) | (int(bool(reduce_only)) << 2) | (ORDER_MARKET << 5) | (TIF_IOC << 6)
        order_data = (mid << 70) | (steps << 38) | (ticks << 14) | (flags << 6) | (1 << 1)
        h = c.action_hash("RISE_PERPS_PLACE_ORDER_V1", 0x01, order_data, 0, 0, 0)
        body = {"market_id": mid, "size_steps": steps, "price_ticks": ticks, "side": SIDE_BUY if buy else SIDE_SELL, "post_only": False, "reduce_only": bool(reduce_only), "stp_mode": 0,
                "order_type": ORDER_MARKET, "time_in_force": TIF_IOC}
        res = c.permitted("/v1/orders/place", h, lambda permit: {**body, "permit": permit}, what) or {}
        filled = wad(res.get("filled_quantity"))
        avg = wad(res.get("avg_filled_price"))
        return filled, (avg if avg > 0 else None), res

    def _fill_market(self, m, side, steps, ref, slip_pct, reduce_only, what, tries=3):
        """Рыночный ордер с повтором, если не исполнилось ничего (в стакане на миг не было заявок): ордер IOC без исполнения позиции не меняет, повторять безопасно. -> (исполнено, средняя цена, ответ)."""
        for attempt in range(tries):
            filled, avg, res = self._market_order(m, side, steps, ref, slip_pct, reduce_only, what)
            if filled > 0:
                return filled, avg, res
            self._log("order_unfilled", "warn", what=what, attempt=attempt + 1, message=res.get("message"))
            if attempt + 1 < tries:
                self._sleep(1.0)
        return Decimal(0), None, res

    def _levels(self, m, side, ref, stop, takes):
        """Проверка уровней перед входом: стоп и тейки должны лежать по свои стороны от цены (иначе биржа отвергла бы ордера уже после входа)."""
        d = 1 if side == "long" else -1
        if stop and (stop - ref) * d >= 0:
            raise ExchangeError(f"Стоп {stop:g} не по ту сторону от цены RISEx {ref:g} — вход не выполнен.")
        for price, _ in (takes or []):
            if (price - ref) * d <= 0:
                raise ExchangeError(f"Тейк {price:g} не по ту сторону от цены RISEx {ref:g} — вход не выполнен.")

    stackable = True

    def open_own(self, symbol, side, notional, leverage=1.0, stop=None, takes=None):
        return self.open_market(symbol, side, notional, leverage, stop, takes, own=True)

    def open_market(self, symbol, side, notional, leverage=1.0, stop=None, takes=None, own=False):
        self._check_size(notional)
        m = self._market(symbol)
        cfg = self._cfg(m)
        base = self.base_of(symbol)
        ref = self._fresh_mark(m)
        self._levels(m, side, ref, stop, takes)
        over = self.takes_cap(symbol, len(takes or []))                             # лимит тейков на рынок: проверяем до плеча и ордера
        if over:
            raise ExchangeError(over[0].upper() + over[1:])
        lev_req = max(1.0, float(leverage))
        lev = int(min(lev_req, cfg["max_lev"]))                                       # плечо — целое, не выше максимума рынка
        lev = max(1, lev)
        steps = int((Decimal(str(notional / ref)) / cfg["step"]).to_integral_value(rounding=ROUND_DOWN))
        size = Decimal(steps) * cfg["step"]
        if steps <= 0 or size < cfg["min_size"]:
            raise ExchangeError(f"Объём {notional:.2f} $ меньше минимального ордера RISEx по {base}: {cfg['min_size']:g} {base} ≈ {float(cfg['min_size']) * ref:.2f} $.")
        self._log("order_request", kind="open", symbol=symbol, side=side, notional=notional, price=ref, leverage=lev, size=float(size), stop=stop, takes=takes)
        self._set_leverage(m, lev)
        before = self._position(m, side)
        res = {}
        try:
            filled, avg, res = self._fill_market(m, side, steps, ref, self.slippage_pct(), False, "вход")
        except RisexError:
            raise                                                                   # биржа ответила отказом: ордер не исполнялся
        except ExchangeError as e:                                                  # ответа нет (обрыв связи): ордер мог дойти — сверяем позицию, а не открываем вторую
            now = self._position(m, side)
            gained = (now["size"] if now else Decimal(0)) - (before["size"] if before else Decimal(0))
            if gained <= 0:
                raise
            self._log("order_reconciled", "warn", symbol=symbol, error=str(e)[:200], gained=float(gained))
            filled, avg = gained, Decimal(str((now or {}).get("entry") or ref))
        if filled <= 0:
            now = self._position(m, side)
            gained = (now["size"] if now else Decimal(0)) - (before["size"] if before else Decimal(0))
            if gained <= 0:
                raise ExchangeError(f"RISEx: вход не исполнился — в стакане нет заявок в пределах {self.slippage_pct():g} % от цены {ref:g} (ордер IOC отменён биржей, позиции нет).")
            filled, avg = gained, Decimal(str((now or {}).get("entry") or ref))
        price = float(avg) if avg else ref
        self._log("order_ok", kind="entry", symbol=symbol, order=res.get("order_id"), filled=float(filled), price=price, leverage=lev)
        out = {"status": "sent", "entry_order": res.get("order_id"), "symbol": symbol, "side": side, "amount": float(filled), "price": price, "notional": float(filled) * price,
               "leverage": lev, "margin": float(filled) * price / lev, "orders": []}
        if lev != lev_req:
            out.update(leverage_requested=lev_req, leverage_clamped=True)
        if filled < size * Decimal("0.999"):
            self._log("partial_fill", "warn", symbol=symbol, wanted=float(size), filled=float(filled))
            out["note"] = f"исполнено {float(filled):g} из {float(size):g} {base} (частично, остальное в стакане не нашлось)"
        out["orders"], warns = self._protect(m, symbol, side, filled, stop, takes, own=own)
        if warns:
            out["warn"] = "; ".join(warns)
        return out

    # ---------- стоп и тейки ----------
    def _tpsl(self, m, side, kind, size, price, percent=False):
        """TP/SL-ордер на закрытие позиции side. kind — TAKE_PROFIT / STOP_LOSS; percent — стоп «на всю позицию» (следует за размером позиции). -> id ордера."""
        c = self.client()
        cfg = self._cfg(m)
        buy = side == "short"                                                       # закрывающий ордер: лонг закрывается продажей, шорт — покупкой
        order_side = "BUY" if buy else "SELL"
        mid = int(m["market_id"])
        stop_price = text_num(round_step(Decimal(str(price)), cfg["tick"], ROUND_HALF_UP))
        size_s = text_num(round_step(Decimal(str(size)), cfg["step"], ROUND_DOWN))
        if _d(size_s, Decimal(0)) <= 0:
            raise ExchangeError("размер TP/SL-ордера получился нулевым")
        bps = 10000 if percent else 0
        deadline = int(time.time()) + 300
        message = {"account": c.account, "marketId": mid, "side": ENUM_SIDE[order_side], "size": size_s, "stopType": ENUM_STOP[kind], "stopPrice": stop_price, "limitPrice": "0", "orderType": ORDER_MARKET,
                   "stopPriceOption": ENUM_OPTION["MARK_PRICE"], "tif": ENUM_TIF["IOC"], "deadline": deadline, "sizePercentBps": bps}
        body = {"account": c.account, "market_id": str(mid), "side": order_side, "size": size_s, "stop_type": kind, "order_type": "MARKET", "stop_price": stop_price, "limit_price": "0",
                "stop_price_option": "MARK_PRICE", "tif": "IOC", "size_percent_bps": bps}
        res = c.post("/v1/orders/tpsl", c.signed_body("PlaceTpslOrder", T_TPSL, message, body), what="стоп" if kind == "STOP_LOSS" else "тейк") or {}
        return res.get("order_id")

    def _protect(self, m, symbol, side, size, stop, takes, own=False):
        """Стоп (на всю позицию; own — на объём size, позиция одна из нескольких по тикеру) и тейки (долями размера входа). -> (поставленные ордера, предупреждения).
        Не встали — позицию без защиты не оставляем: закрываем по рынку (own — снимаются только поставленные сейчас ордера и закрывается только объём size)."""
        cfg = self._cfg(m)
        placed, warns = [], []
        try:
            if stop:
                placed.append({"kind": "stop", "id": self._tpsl(m, side, "STOP_LOSS", size, stop, percent=not own), "price": stop, "amount": float(size)})
            left = Decimal(str(size))
            plan = [(p, Decimal(str(sh))) for p, sh in (takes or [])]
            for i, (price, share) in enumerate(plan):
                part = round_step(Decimal(str(size)) * share / 100, cfg["step"], ROUND_DOWN)
                if i == len(plan) - 1 and sum(sh for _, sh in plan) >= Decimal("99.9"):
                    part = round_step(left, cfg["step"], ROUND_DOWN)                          # последний тейк — остаток (чтобы округление не оставило «пыль»)
                part = min(part, left)
                if part <= 0 or part < cfg["min_size"]:                                      # меньше минимального ордера биржа не примет: этот тейк пропускаем, его долю возьмёт последний
                    if part > 0:
                        self._log("take_skipped", "warn", symbol=symbol, price=price, part=float(part), min=float(cfg["min_size"]))
                        warns.append(f"тейк {price:g} пропущен: его доля {float(part):g} меньше минимального ордера RISEx {float(cfg['min_size']):g}")
                    continue
                placed.append({"kind": "take", "id": self._tpsl(m, side, "TAKE_PROFIT", part, price), "price": price, "share": float(share), "amount": float(part)})
                left -= part
        except Exception as e:
            trade_error("order_fail", e, user=self.user_id, kind="stop_or_takes", symbol=symbol, side=side, note="после входа защита не встала — закрываем позицию")
            try:
                if own:
                    self.cancel_ids(symbol, [x["id"] for x in placed if x.get("id") is not None])
                    self.close_amount(symbol, side, float(size))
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
            return {"status": "skipped", "note": "позиции на RISEx нет — стоп и тейки не ставились", "symbol": symbol}
        self._log("order_request", kind="protect", symbol=symbol, side=side, amount=amount, stop=stop, takes=takes)
        size = min(Decimal(str(amount)), pos["size"]) if amount else pos["size"]
        placed, warns = self._protect(m, symbol, side, size, stop, takes, own=own)
        self._log("order_ok", kind="protect", symbol=symbol, orders=placed)
        return {"status": "sent", "symbol": symbol, "orders": placed, **({"warn": "; ".join(warns)} if warns else {})}

    def live_order_ids(self, symbol):
        m = self._market(symbol, closing=True)
        return {str(o.get("order_id")) for o in self._tpsl_orders(m) if o.get("order_id") is not None}

    def own_stop(self, symbol, side, amount, price):
        m = self._market(symbol, closing=True)
        pos = self._position(m, side)
        if pos is None:
            raise ExchangeError("позиции на RISEx нет — стоп не поставлен")
        size = min(Decimal(str(amount)), pos["size"])
        self._log("order_request", kind="own_stop", symbol=symbol, side=side, amount=float(size), stop=price)
        oid = self._tpsl(m, side, "STOP_LOSS", size, price, percent=False)             # фиксированный объём: не «на всю позицию», иначе стоп задел бы чужие входы по тикеру
        self._log("order_ok", kind="own_stop", symbol=symbol, stop=price, amount=float(size), order=oid)
        return {"status": "sent", "id": oid, "amount": float(size), "price": price}

    def cancel_ids(self, symbol, ids):
        want = {str(i) for i in ids if i is not None}
        if not want:
            return 0
        n = 0
        for oid in want & self.live_order_ids(symbol):
            self._cancel_tpsl(oid)
            n += 1
        self._log("order_ok", kind="cancel_ids", symbol=symbol, asked=len(want), removed=n)
        return n

    def _stops(self, m, side):
        want = "BUY" if side == "short" else "SELL"
        return [o for o in self._tpsl_orders(m) if o.get("stop_type") == "STOP_LOSS" and o.get("side") == want]

    def stop_prices(self, symbol, side):
        m = self._market(symbol, closing=True)
        return sorted(p for p in (_f(o.get("stop_price"), 0.0) for o in self._stops(m, side)) if p > 0)

    def _cancel_tpsl(self, order_id):
        c = self.client()
        message = {"account": c.account, "orderId": order_id, "deadline": int(time.time()) + 300}
        c.post("/v1/orders/tpsl/cancel", c.signed_body("CancelTpslOrder", T_CANCEL_TPSL, message, {"order_id": order_id, "account": c.account}), what="отмена TP/SL")

    def _cancel_all_tpsl(self, m):
        c = self.client()
        mid = int(m["market_id"])
        message = {"account": c.account, "marketId": mid, "deadline": int(time.time()) + 300}
        res = c.post("/v1/orders/tpsl/cancel-all", c.signed_body("CancelAllTpslOrders", T_CANCEL_ALL_TPSL, message, {"account": c.account, "market_id": str(mid)}), what="отмена всех TP/SL") or {}
        return int(_f(res.get("cancelled_count"), 0) or 0)

    def _cancel_resting(self, m):
        """Снимает все обычные висящие ордера на рынке (лимитки; бот их не ставит, но на счёте они могли остаться)."""
        c = self.client()
        mid = int(m["market_id"])
        h = c.action_hash("RISE_PERPS_CANCEL_ALL_ORDERS_V1", mid)
        c.permitted("/v1/orders/cancel-all", h, lambda permit: {"permit": permit, "market_id": mid}, "отмена ордеров")

    def clear_stops(self, symbol, side):
        m = self._market(symbol, closing=True)
        stops = self._stops(m, side)
        for o in stops:
            self._cancel_tpsl(o["order_id"])
        self._log("order_ok", kind="clear_stops", symbol=symbol, removed=len(stops))
        return len(stops)

    def clear_orders(self, symbol, side):
        m = self._market(symbol, closing=True)
        n = self._cancel_all_tpsl(m) if self._tpsl_orders(m) else 0
        if self._resting(m):
            self._cancel_resting(m)
            n += 1
        self._log("order_ok", kind="clear_orders", symbol=symbol, removed=n)
        return n

    def set_stop(self, symbol, side, price):
        """Переставляет стоп: новый (на всю позицию) ставится ПЕРВЫМ, потом снимаются старые — позиция ни на миг не остаётся без стопа. Тейки не трогаются."""
        m = self._market(symbol, closing=True)
        pos = self._position(m, side)
        if pos is None:
            return {"status": "skipped", "note": "позиции на RISEx нет — стоп не переставлялся", "symbol": symbol}
        self._log("order_request", kind="move_stop", symbol=symbol, side=side, size=float(pos["size"]), stop=price)
        old = self._stops(m, side)
        new_id = self._tpsl(m, side, "STOP_LOSS", pos["size"], price, percent=True)
        for o in old:
            self._cancel_tpsl(o["order_id"])
        self._log("order_ok", kind="move_stop", symbol=symbol, stop=price, removed_old=len(old), order=new_id)
        return {"status": "sent", "symbol": symbol, "stop": price, "removed_old": len(old), "order": new_id}

    # ---------- закрытие ----------
    def close_market(self, symbol, side, share=1.0):
        m = self._market(symbol, closing=True)
        pos = self._position(m, side)
        if pos is None:
            return {"status": "skipped", "note": "позиции на RISEx нет — закрывать нечего", "symbol": symbol}
        cfg = self._cfg(m)
        part = min(1.0, max(0.0, float(share)))
        want = pos["size"] if part >= 0.999 else round_step(pos["size"] * Decimal(str(part)), cfg["step"], ROUND_DOWN)
        return self._reduce(m, symbol, side, pos, want, f"share={part:g}")

    def close_amount(self, symbol, side, amount):
        m = self._market(symbol, closing=True)
        pos = self._position(m, side)
        if pos is None:
            return {"status": "skipped", "note": "позиции на RISEx нет — закрывать нечего", "symbol": symbol}
        want = round_step(min(Decimal(str(amount)), pos["size"]), self._cfg(m)["step"], ROUND_DOWN)
        return self._reduce(m, symbol, side, pos, want, "amount")

    def _reduce(self, m, symbol, side, pos, want, how):
        """Закрытие по рынку (reduce-only) объёма want: сначала с обычной границей цены, остаток — с предельной (выход важнее проскальзывания). Чужие ордера не трогает."""
        cfg = self._cfg(m)
        steps = int((want / cfg["step"]).to_integral_value(rounding=ROUND_DOWN))
        if steps <= 0:
            return {"status": "skipped", "note": "закрываемая часть слишком мала", "symbol": symbol}
        ref = self._fresh_mark(m)
        self._log("order_request", kind="close", symbol=symbol, side=side, size=float(pos["size"]), want=float(want), how=how)
        done, order = Decimal(0), None
        for slip in (max(self.slippage_pct(), 1.0), cfg["band"] * 100 * 0.9):
            left = steps - int((done / cfg["step"]).to_integral_value(rounding=ROUND_DOWN))
            if left <= 0:
                break
            filled, _, res = self._fill_market(m, side, left, ref, slip, True, "закрытие", tries=2)
            done += filled
            order = res.get("order_id") or order
        if done <= 0:
            raise ExchangeError("RISEx: закрытие не исполнилось — в стакане нет заявок в пределах допустимого отклонения от цены (позиция осталась открытой).")
        if done < Decimal(steps) * cfg["step"] * Decimal("0.999"):
            raise ExchangeError(f"RISEx: закрыто {float(done):g} из {float(Decimal(steps) * cfg['step']):g} — остаток позиции остался открытым.")
        self._log("order_ok", kind="close", symbol=symbol, order=order, closed=float(done))
        return {"status": "sent", "symbol": symbol, "closed": float(done), "order": order}

    def close_all(self):
        """Аварийно: все TP/SL и обычные ордера счёта снимаются, все позиции закрываются по рынку."""
        closed, errors, cancelled = [], [], 0
        self._log("close_all_start", "warn")
        try:
            pos = self.positions()
            markets = {str(m["market_id"]): m for m in self.markets()}
        except (NotConfigured, ExchangeError) as e:
            pos, markets = [], {}
            errors.append(f"состояние счёта: {e}")
        for p in pos:
            m = markets.get(str(p.get("id")))
            try:
                if m is not None:
                    cancelled += self._cancel_all_tpsl(m)
                    if self._resting(m):
                        self._cancel_resting(m)
                        cancelled += 1
            except (NotConfigured, ExchangeError) as e:
                errors.append(f"{p['symbol']}: ордера не сняты — {e}")
            try:
                r = self.close_market(p["symbol"], p["side"], 1.0)
                closed.append({"symbol": p["symbol"], "side": p["side"], "size": p["size"], "status": r.get("status", "sent")})
            except (NotConfigured, ExchangeError) as e:
                errors.append(f"{p['symbol']}: {e}")
        try:                                                                         # лимитные входы на рынках, где позиции ещё нет, тоже снимаем: после «закрыть всё» ждущих ордеров быть не должно
            seen = {str(p.get("id")) for p in pos}
            waiting = {str(o.get("market_id")) for o in self._resting()} - seen
        except (NotConfigured, ExchangeError) as e:
            waiting = set()
            errors.append(f"ждущие ордера: {e}")
        for mid in sorted(waiting):
            m = markets.get(mid) or self._market_by_id(mid)
            try:
                if m is not None:
                    self._cancel_resting(m)
                    cancelled += 1
            except (NotConfigured, ExchangeError) as e:
                errors.append(f"{self._name(m) or mid}: ждущие ордера не сняты — {e}")
        self._log("close_all_done", "warn", closed=len(closed), cancelled=cancelled, errors=errors)
        return {"closed": closed, "cancelled": cancelled, "errors": errors}

    # ---------- лимитный вход (TradFi) ----------
    def place_limit_entry(self, symbol, side, notional, price, leverage=1.0):
        """Лимитный вход: GTC-ордер стоит в стакане RISEx, пока не исполнится или его не снимут. Стоп и тейки к нему не прикрепить — их ставит protect() после исполнения.
        Цена округляется в пользу счёта (покупка — вниз к шагу цены, продажа — вверх). -> {"order_id", "amount", "price", ...}."""
        self._check_size(notional)
        m = self._market(symbol)
        cfg = self._cfg(m)
        base = self.base_of(symbol)
        buy = side == "long"
        px = Decimal(str(price))
        ticks = int((px / cfg["tick"]).to_integral_value(rounding=ROUND_DOWN if buy else ROUND_UP))
        if not 0 < ticks <= 16_777_215:
            raise ExchangeError(f"Цена {px:g} не укладывается в шаг цены рынка — ордер не отправлен.")
        level = Decimal(ticks) * cfg["tick"]
        lev_req = max(1.0, float(leverage))
        lev = max(1, int(min(lev_req, cfg["max_lev"])))
        steps = int((Decimal(str(notional)) / level / cfg["step"]).to_integral_value(rounding=ROUND_DOWN))
        size = Decimal(steps) * cfg["step"]
        if steps <= 0 or size < cfg["min_size"]:
            raise ExchangeError(f"Объём {notional:.2f} $ меньше минимального ордера RISEx по {base}: {cfg['min_size']:g} {base} ≈ {float(cfg['min_size'] * level):.2f} $.")
        if steps > 4_294_967_295:
            raise ExchangeError("Размер ордера вне допустимых границ.")
        c = self.client()
        mid = int(m["market_id"])
        flags = (SIDE_BUY if buy else SIDE_SELL) | (ORDER_LIMIT << 5) | (TIF_GTC << 6)
        order_data = (mid << 70) | (steps << 38) | (ticks << 14) | (flags << 6) | (1 << 1)
        h = c.action_hash("RISE_PERPS_PLACE_ORDER_V1", 0x01, order_data, 0, 0, 0)
        body = {"market_id": mid, "size_steps": steps, "price_ticks": ticks, "side": SIDE_BUY if buy else SIDE_SELL, "post_only": False, "reduce_only": False, "stp_mode": 0,
                "order_type": ORDER_LIMIT, "time_in_force": TIF_GTC}
        self._log("order_request", kind="limit_entry", symbol=symbol, side=side, notional=notional, price=float(level), leverage=lev, size=float(size))
        self._set_leverage(m, lev)
        known = {str(o.get("order_id")) for o in self._resting(m)}
        try:
            res = c.permitted("/v1/orders/place", h, lambda permit: {**body, "permit": permit}, "лимитный вход") or {}
        except RisexError:
            raise                                                                   # биржа ответила отказом: ордера нет
        except ExchangeError as e:                                                  # ответа нет (обрыв связи): ордер мог встать — ищем новый такой же в стакане, а не ставим второй
            same = next((o for o in self._resting(m) if str(o.get("order_id")) not in known and o.get("side") == body["side"] and int(o.get("price_ticks") or 0) == ticks
                         and int(o.get("size_steps") or 0) == steps), None)
            if same is None:
                raise
            self._log("order_reconciled", "warn", symbol=symbol, error=str(e)[:200], order=same.get("order_id"))
            res = {"order_id": same.get("order_id")}
        order_id = res.get("order_id")
        if not order_id:
            raise ExchangeError("RISEx принял лимитный ордер, но не вернул его идентификатор — проверьте открытые ордера на RISEx и снимите лишний вручную.")
        self._log("order_ok", kind="limit_entry", symbol=symbol, order=order_id, price=float(level), leverage=lev, size=float(size))
        out = {"status": "sent", "order_id": order_id, "symbol": symbol, "side": side, "amount": float(size), "price": float(level), "notional": float(size * level), "leverage": lev,
               "margin": float(size * level) / lev}
        if lev != lev_req:
            out.update(leverage_requested=lev_req, leverage_clamped=True)
        return out

    def _order(self, order_id, m):
        """Ордер по id (None — биржа такого не знает)."""
        try:
            res = self.client().get(f"/v1/orders/by-id/{order_id}", params={"market_id": str(m["market_id"])}, what="ордер") or {}
        except RisexError as e:
            if e.status == 404 or "NotFound" in e.raw or "not found" in e.raw.lower():
                return None
            raise
        return res.get("order") or None

    def order_state(self, order_id, symbol):
        m = self._market(symbol, closing=True)
        o = self._order(order_id, m)
        if o is None:
            return {"status": "unknown", "filled": 0.0, "amount": 0.0, "avg": None}
        status = {"ORDER_STATUS_OPEN": "open", "ORDER_STATUS_FILLED": "filled", "ORDER_STATUS_CANCELLED": "canceled"}.get(str(o.get("status")), "unknown")
        filled = _f(o.get("filled_size"), 0.0) or 0.0
        return {"status": status, "filled": filled, "amount": _f(o.get("size"), 0.0) or 0.0, "avg": (_f(o.get("avg_price")) or None) if filled else None}

    def cancel_order_id(self, order_id, symbol):
        """Снимает один ордер (а не все на рынке: на том же рынке могут стоять лимитки других конфигов). Подпись коммитится на resting_order_id, его отдаёт сам ордер."""
        m = self._market(symbol, closing=True)
        o = self._order(order_id, m)
        if o is None or str(o.get("status")) != "ORDER_STATUS_OPEN":
            return {"status": "skipped", "note": "ордера в стакане уже нет (исполнен или снят)", "order_id": order_id}
        resting = o.get("resting_order_id")
        if not resting:
            raise ExchangeError("RISEx не отдал номер ордера в стакане — снять его автоматически не получилось.")
        c = self.client()
        mid = int(m["market_id"])
        h = c.action_hash("RISE_PERPS_CANCEL_ORDER_V1", mid, int(resting))
        c.permitted("/v1/orders/cancel", h, lambda permit: {"market_id": mid, "order_id": order_id, "permit": permit}, "отмена ордера")
        self._log("order_ok", kind="cancel_order", symbol=symbol, order=order_id)
        return {"status": "sent", "order_id": order_id}


def verify_risex(account, signer_key, net="mainnet", base_url=None, transport=None, user_id=None):
    """Проверяет присланные адрес аккаунта и ключ API-кошелька ПЕРЕД сохранением. -> {"account": адрес, "signer": адрес подписанта, "equity", "net"}; ValueError с понятным текстом.
    Ключ основного кошелька отклоняется: торговать нужно ключом отдельного API-кошелька, он не умеет выводить средства."""
    account, signer_key = (account or "").strip(), (signer_key or "").strip()
    if not ADDR_RE.match(account):
        raise ValueError("Адрес аккаунта RISEx — это 0x и 40 символов (адрес вашего основного кошелька, который виден на сайте RISEx).")
    if not KEY_RE.match(signer_key):
        raise ValueError("Приватный ключ API-кошелька — 64 шестнадцатеричных символа (с 0x или без): создайте API-кошелёк на сайте RISEx в разделе API и скопируйте его ключ.")
    if net not in URLS:
        raise ValueError("Сеть RISEx: mainnet или testnet.")
    try:
        c = RisexClient(account, signer_key, net, base_url, transport)
    except NotConfigured as e:
        raise ValueError(str(e))
    c.user_id = user_id
    trade_log("verify_start", user=user_id, exchange="risex", net=net, account=_mask(c.account), signer=_mask(c.signer))
    if c.signer.lower() == c.account.lower():
        raise ValueError("Это ключ основного кошелька: боту нужен ключ отдельного API-кошелька (раздел API на сайте RISEx) — он торгует, но не может выводить средства.")
    try:
        st = c.get("/v1/auth/session-key-status", params={"account": c.account, "signer": c.signer}, what="проверка ключа")
        status = int((st or {}).get("status", 0))
        if status != 1:
            raise ValueError({0: "Этот API-кошелёк не зарегистрирован на аккаунте: создайте его на сайте RISEx (раздел API) именно для этого аккаунта и пришлите его ключ.",
                              2: "Этот API-кошелёк отозван на RISEx: создайте новый (раздел API) и пришлите его ключ."}.get(status, f"Ключ API-кошелька на RISEx не активен ({(st or {}).get('status_description')})."))
        a = RisexAdapter(account, signer_key, net, base_url=base_url, transport=transport)
        a.user_id = user_id
        acc = a.account()
    except ValueError:
        raise
    except ExchangeError as e:
        raise ValueError(str(e))
    trade_log("verify_ok", user=user_id, exchange="risex", net=net, account=_mask(c.account), signer=_mask(c.signer), equity=acc.get("equity"))
    return {"account": c.account, "signer": c.signer, "equity": acc.get("equity"), "free": acc.get("free"), "net": net}
