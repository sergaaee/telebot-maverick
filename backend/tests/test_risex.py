"""RISEx (только для TradFi): адаптер на имитации публичного API с настоящей проверкой подписей (EIP-712: permit «VerifyWitness» и TP/SL-запросы), проверка ключа, рынки и позиции."""
import base64
from decimal import Decimal

import pytest

pytest.importorskip("eth_account")
from eth_account import Account                                  # noqa: E402
from eth_account.messages import encode_typed_data               # noqa: E402
from eth_utils import keccak, to_checksum_address                # noqa: E402

from app import manage                                           # noqa: E402
from app.risex import RisexAdapter, RisexError, explain, verify_risex   # noqa: E402
from app.trading import DryRunAdapter, ExchangeError, NotConfigured, adapter_for   # noqa: E402
from test_auth import auth_env  # noqa: E402,F401

MAIN_KEY, SIGNER_KEY = "0x" + "11" * 32, "0x" + "22" * 32
ACC = Account.from_key(MAIN_KEY).address
SIGNER = Account.from_key(SIGNER_KEY).address
VERIFYING = to_checksum_address("0x" + "aa" * 20)
ROUTER = to_checksum_address("0x" + "bb" * 20)
WAD = 10 ** 18
XAU, XAG, DEAD = "24", "25", "99"

# типы подписей записаны здесь заново (по документации RISEx), а не берутся из кода адаптера: тест ловит расхождение между телом запроса и тем, что подписано
T_DOMAIN = [{"name": "name", "type": "string"}, {"name": "version", "type": "string"}, {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}]
T_WITNESS = [("account", "address"), ("target", "address"), ("hash", "bytes32"), ("nonceAnchor", "uint48"), ("nonceBitmap", "uint8"), ("deadline", "uint32")]
T_PLACE_TPSL = [("account", "address"), ("marketId", "uint64"), ("side", "uint8"), ("size", "string"), ("stopType", "uint8"), ("stopPrice", "string"), ("limitPrice", "string"),
                ("orderType", "uint8"), ("stopPriceOption", "uint8"), ("tif", "uint8"), ("deadline", "uint32"), ("sizePercentBps", "uint32")]
T_CANCEL_TPSL = [("account", "address"), ("orderId", "string"), ("deadline", "uint32")]
T_CANCEL_ALL_TPSL = [("account", "address"), ("marketId", "uint64"), ("deadline", "uint32")]


def fields(spec):
    return [{"name": n, "type": t} for n, t in spec]


def w(v):
    return int(v).to_bytes(32, "big")


def action_hash(selector, *words):
    return keccak(keccak(selector.encode()) + b"".join(w(x) for x in words))


def recover(primary, spec, message, v, r, s):
    typed = {"types": {"EIP712Domain": T_DOMAIN, primary: fields(spec)}, "primaryType": primary,
             "domain": {"name": "RISEx", "version": "1", "chainId": 11155931, "verifyingContract": VERIFYING}, "message": message}
    return Account.recover_message(encode_typed_data(full_message=typed), vrs=(v, r, s))


def market(mid, name, step, tick, min_size, lev, mark, **kw):
    return {"market_id": mid, "display_name": name, "category": kw.pop("category", "commodity"), "active": kw.pop("active", True), "reduce_only": kw.pop("reduce_only", False),
            "post_only": kw.pop("post_only", False), "mark_price": str(mark), "last_price": str(mark),
            "config": {"name": name, "step_size": step, "step_price": tick, "min_order_size": min_size, "max_leverage": str(lev), "match_price_band": "0.05", "unlocked": kw.pop("unlocked", True)}}


class FakeRisex:
    """Имитация RISEx: рынки, позиции, TP/SL-ордера, номера подписей (повтор номера — ошибка), проверка каждой подписи. Вызывается как transport(method, url, headers, params, body, timeout)."""
    base = "https://api.testnet.rise.trade"

    def __init__(self):
        self.markets = {XAU: market(XAU, "XAU/USDC", "0.001", "0.1", "0.1", 20, "3639.0"), XAG: market(XAG, "XAG/USDC", "0.01", "0.001", "1", 10, "45.5"),
                        DEAD: market(DEAD, "SPY/USDC", "0.01", "0.01", "1", 10, "500", category="index_etf", active=False)}
        self.marks = {XAU: Decimal("3639.0"), XAG: Decimal("45.5")}
        self.pos = {}                                   # market_id -> {"size": signed Decimal, "entry": Decimal}
        self.tpsl, self.calls, self.used = [], [], set()
        self.anchor, self.stale_nonce, self.mainnet_text, self.all_used = 5, 0, False, False
        self.liquidity = {XAU: True, XAG: True}
        self.unfilled = 0                               # сколько ближайших рыночных ордеров биржа «не исполнит» (нет заявок в стакане)
        self.fail_tpsl = None
        self.registered = 1                             # статус ключа-подписанта: 0 нет, 1 активен, 2 отозван
        self.rest, self.orders = {}, {}                 # стоящие в стакане лимитные ордера (как отдаёт /v1/orders/open) и все ордера по id (как отдаёт /v1/orders/by-id)
        self.equity = Decimal("1000")
        self.n = 100
        self.leverage = {}

    # ----- служебное -----
    def writes(self, path=None):
        return [c for c in self.calls if c["method"] == "POST" and (path is None or c["path"] == path)]

    def nxt(self):
        return max([i for a, i in self.used if a == self.anchor] + [-1]) + 1

    def err(self, status, code, message):
        return status, {"error": {"code": code, "message": message}}, {}

    def ok(self, data):
        return 200, {"data": data, "request_id": "r"}, {}

    def check_permit(self, permit, expected_hash):
        """Подпись permit: восстанавливается подписант и сверяется с зарегистрированным; номер подписи расходуется один раз."""
        try:
            sig = base64.b64decode(permit["signature"])
            assert len(sig) == 64
            r, s = int.from_bytes(sig[:32], "big"), bytearray(sig[32:])
            v = 28 if s[0] & 0x80 else 27
            s[0] &= 0x7F
            msg = {"account": ACC, "target": ROUTER, "hash": expected_hash, "nonceAnchor": int(permit["nonce_anchor"]), "nonceBitmap": int(permit["nonce_bitmap_index"]), "deadline": int(permit["deadline"])}
            who = recover("VerifyWitness", T_WITNESS, msg, v, r, int.from_bytes(s, "big"))
        except Exception as e:                                                 # noqa: BLE001
            return self.err(400, "InvalidArgument", f"bad permit: {e}")
        if who != SIGNER or permit["signer"] != SIGNER or permit["account"] != ACC:
            return self.err(403, "PermissionDenied", "signature does not match signer")
        key = (int(permit["nonce_anchor"]), int(permit["nonce_bitmap_index"]))
        if key in self.used or self.all_used:
            if self.mainnet_text:                                              # так отвечает основная сеть: текст транзакции без кода «NonceUsed»
                return self.err(400, "FailedPrecondition", f"PlaceOrder reverted: permit nonce already used or stale (anchor={key[0]}, index={key[1]}, tx=0x61ee3e28)")
            return self.err(400, "FailedPrecondition", "NonceUsed")
        self.used.add(key)
        return None

    def check_typed(self, primary, spec, message, body):
        sig = base64.b64decode(body["signature"])
        assert len(sig) == 65 and sig[64] in (27, 28)
        who = recover(primary, spec, message, sig[64], int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:64], "big"))
        if who != SIGNER or body["signer"] != SIGNER:
            return self.err(403, "PermissionDenied", "signature does not match signer")
        return None

    def position_rows(self):
        out = []
        for mid, p in self.pos.items():
            if p["size"] == 0:
                continue
            m = self.markets[mid]
            out.append({"market_id": mid, "market_name": m["display_name"], "size": format(p["size"], "f"), "avg_entry_price": format(p["entry"], "f"), "mark_price": format(self.marks[mid], "f"),
                        "leverage": str(self.leverage.get(mid, 1)), "liquidation_price": "0", "unrealized_pnl": format((self.marks[mid] - p["entry"]) * p["size"], "f"),
                        "initial_margin_requirement": "10", "side": 0})
        return out

    # ----- запросы -----
    def __call__(self, method, url, headers, params, body, timeout):
        path = url[len(self.base):]
        self.calls.append({"method": method, "path": path, "params": params, "body": body})
        try:
            fn = self.routes(method, path)
        except KeyError:
            return self.err(404, "NotFound", f"no route {method} {path}")
        return fn(params or {}, body)

    def routes(self, method, path):
        if method == "GET":
            if path.startswith("/v1/nonce-state/"):
                return self.r_nonce
            if path.startswith("/v1/orders/by-id/"):
                return lambda p, b: self.r_by_id(path.rsplit("/", 1)[1], p)
            return {"/v1/auth/eip712-domain": self.r_domain, "/v1/system/config": self.r_config, "/v1/markets": self.r_markets, "/v1/portfolio/details": self.r_portfolio,
                    "/v1/orders/tpsl": self.r_tpsl_list, "/v1/orders/open": self.r_open, "/v1/trade-history": lambda p, b: self.ok({"trades": []}),
                    "/v1/auth/session-key-status": lambda p, b: self.ok({"status": self.registered})}[path]
        return {"/v1/account/leverage": self.r_leverage, "/v1/orders/place": self.r_place, "/v1/orders/tpsl": self.r_tpsl_place, "/v1/orders/tpsl/cancel": self.r_tpsl_cancel,
                "/v1/orders/tpsl/cancel-all": self.r_tpsl_cancel_all, "/v1/orders/cancel-all": self.r_cancel_all, "/v1/orders/cancel": self.r_cancel}[path]

    def r_domain(self, p, b):
        return self.ok({"name": "RISEx", "version": "1", "chain_id": "11155931", "verifying_contract": VERIFYING})

    def r_config(self, p, b):
        return self.ok({"addresses": {"router": ROUTER}})

    def r_nonce(self, p, b):
        idx = self.nxt()
        if self.stale_nonce:                                                   # кто-то (сайт) уже занял номер: бот узнаёт об этом только из ошибки
            self.stale_nonce -= 1
            idx = max(0, idx - 1)
        return self.ok({"nonce_anchor": str(self.anchor), "current_bitmap_index": idx})

    def r_markets(self, p, b):
        rows = [dict(m, mark_price=str(self.marks.get(mid, m["mark_price"]))) for mid, m in self.markets.items()]
        if p.get("market_ids"):
            rows = [m for m in rows if m["market_id"] == str(p["market_ids"])]
        return self.ok({"markets": rows})

    def r_portfolio(self, p, b):
        used = Decimal(10) * len([1 for x in self.pos.values() if x["size"]])
        return self.ok({"summary": {"total_account_value": str(self.equity), "cross_margin_balance": str(self.equity), "free_collateral": str(self.equity - used), "total_initial_margin": str(used),
                                    "usdc_balance": str(self.equity)}, "positions": self.position_rows()})

    def r_leverage(self, p, b):
        bad = self.check_permit(b["permit_params"], action_hash("RISE_PERPS_UPDATE_LEVERAGE_V1", int(b["market_id"]), int(b["leverage"])))
        if bad:
            return bad
        if int(b["leverage"]) > float(self.markets[b["market_id"]]["config"]["max_leverage"]):
            return self.err(400, "InvalidArgument", "leverage exceeds market maximum")
        self.leverage[b["market_id"]] = int(b["leverage"])
        return self.ok({})

    def r_place(self, p, b):
        flags = b["side"] | (b["post_only"] << 1) | (int(b["reduce_only"]) << 2) | (b["stp_mode"] << 3) | (b["order_type"] << 5) | (b["time_in_force"] << 6)
        order_data = (b["market_id"] << 70) | (b["size_steps"] << 38) | (b["price_ticks"] << 14) | (flags << 6) | (1 << 1)
        bad = self.check_permit(b["permit"], action_hash("RISE_PERPS_PLACE_ORDER_V1", 1, order_data, 0, 0, 0))
        if bad:
            return bad
        mid = str(b["market_id"])
        m = self.markets[mid]
        step, tick = Decimal(m["config"]["step_size"]), Decimal(m["config"]["step_price"])
        size, bound, buy = b["size_steps"] * step, b["price_ticks"] * tick, b["side"] == 0
        mark = self.marks[mid]
        if b["order_type"] == 1:                                               # лимитка: стоит в стакане или (если пересекает цену) исполняется сразу
            return self.place_limit(mid, b, size, bound, buy, mark)
        if abs(bound / mark - 1) > Decimal(m["config"]["match_price_band"]):
            return self.err(400, "InvalidArgument", "price outside match price band")
        cur = self.pos.get(mid, {"size": Decimal(0), "entry": mark})
        if b["reduce_only"]:
            if cur["size"] == 0 or (cur["size"] > 0) == buy:
                return self.err(400, "FailedPrecondition", "reduce-only order would increase position")
            size = min(size, abs(cur["size"]))
        crossed = (mark <= bound) if buy else (mark >= bound)
        if self.unfilled > 0 or not self.liquidity.get(mid, True) or not crossed:
            self.unfilled = max(0, self.unfilled - 1)
            return self.ok({"order_id": "9", "filled_quantity": "0", "avg_filled_price": "0", "message": "Order not filled"})
        signed = size if buy else -size
        new = cur["size"] + signed
        entry = mark if cur["size"] == 0 or (cur["size"] > 0) == buy else cur["entry"]
        if cur["size"] != 0 and (cur["size"] > 0) == buy:
            entry = (cur["entry"] * abs(cur["size"]) + mark * size) / (abs(cur["size"]) + size)
        self.pos[mid] = {"size": new, "entry": entry if new != 0 else mark}
        self.n += 1
        return self.ok({"order_id": str(self.n), "filled_quantity": str(int(size * WAD)), "avg_filled_price": str(int(mark * WAD))})

    def r_tpsl_place(self, p, b):
        if self.fail_tpsl:
            return self.err(400, "InvalidArgument", self.fail_tpsl)
        enums = {"side": {"BUY": 0, "SELL": 1}, "stop": {"TAKE_PROFIT": 0, "STOP_LOSS": 1}, "opt": {"LAST_TRADED_PRICE": 0, "MARK_PRICE": 1}, "tif": {"GTC": 0, "GTT": 1, "FOK": 2, "IOC": 3}}
        msg = {"account": ACC, "marketId": int(b["market_id"]), "side": enums["side"][b["side"]], "size": b["size"], "stopType": enums["stop"][b["stop_type"]], "stopPrice": b["stop_price"],
               "limitPrice": b["limit_price"], "orderType": 0 if b["order_type"] == "MARKET" else 1, "stopPriceOption": enums["opt"][b["stop_price_option"]], "tif": enums["tif"][b["tif"]],
               "deadline": b["deadline"], "sizePercentBps": b["size_percent_bps"]}
        bad = self.check_typed("PlaceTpslOrder", T_PLACE_TPSL, msg, b)
        if bad:
            return bad
        mid, mark, price = b["market_id"], self.marks[b["market_id"]], Decimal(b["stop_price"])
        close_long = b["side"] == "SELL"
        stop = b["stop_type"] == "STOP_LOSS"
        if stop == close_long and price >= mark or stop != close_long and price <= mark:
            return self.err(400, "InvalidArgument", ("stop loss" if stop else "take profit") + " price must be on the other side of mark price")
        if Decimal(b["size"]) <= 0:
            return self.err(400, "InvalidArgument", "invalid size: 0")
        self.n += 1
        self.tpsl.append({"order_id": str(self.n), "market_id": mid, "side": b["side"], "size": b["size"], "stop_type": b["stop_type"], "stop_price": b["stop_price"],
                          "size_percent_bps": b["size_percent_bps"], "status": "TPSL_ORDER_STATUS_ACCEPTED"})
        return self.ok({"order_id": str(self.n)})

    def r_tpsl_list(self, p, b):
        rows = [o for o in self.tpsl if not p.get("market_id") or o["market_id"] == str(p["market_id"])]
        return self.ok({"orders": rows})

    def r_tpsl_cancel(self, p, b):
        msg = {"account": ACC, "orderId": b["order_id"], "deadline": b["deadline"]}
        bad = self.check_typed("CancelTpslOrder", T_CANCEL_TPSL, msg, b)
        if bad:
            return bad
        self.tpsl = [o for o in self.tpsl if o["order_id"] != b["order_id"]]
        return self.ok({})

    def r_tpsl_cancel_all(self, p, b):
        msg = {"account": ACC, "marketId": int(b["market_id"]), "deadline": b["deadline"]}
        bad = self.check_typed("CancelAllTpslOrders", T_CANCEL_ALL_TPSL, msg, b)
        if bad:
            return bad
        n = len([o for o in self.tpsl if o["market_id"] == b["market_id"]])
        self.tpsl = [o for o in self.tpsl if o["market_id"] != b["market_id"]]
        return self.ok({"cancelled_count": n})

    def r_cancel_all(self, p, b):
        bad = self.check_permit(b["permit"], action_hash("RISE_PERPS_CANCEL_ALL_ORDERS_V1", int(b["market_id"])))
        if bad:
            return bad
        for oid in [o for o, r in self.rest.items() if str(r["market_id"]) == str(b["market_id"])]:
            self.orders[oid]["status"] = "ORDER_STATUS_CANCELLED"
            del self.rest[oid]
        return self.ok({})

    # ----- лимитные ордера -----
    def fill_position(self, mid, buy, size, price):
        cur = self.pos.get(mid, {"size": Decimal(0), "entry": price})
        signed = size if buy else -size
        new = cur["size"] + signed
        entry = price if cur["size"] == 0 or (cur["size"] > 0) != buy else (cur["entry"] * abs(cur["size"]) + price * size) / (abs(cur["size"]) + size)
        self.pos[mid] = {"size": new, "entry": entry if new != 0 else price}

    def place_limit(self, mid, b, size, bound, buy, mark):
        self.n += 1
        oid = "0x" + format(self.n, "048x")
        self.orders[oid] = {"id": oid, "market_id": mid, "side": "BUY" if buy else "SELL", "size": format(size, "f"), "price": format(bound, "f"), "status": "ORDER_STATUS_OPEN",
                            "filled_size": "0", "avg_price": "0", "resting_order_id": str(self.n), "type": "LIMIT"}
        if (mark <= bound) if buy else (mark >= bound):                        # пересекает цену: исполняется сразу, по марке
            self.fill(oid, mark)
        else:
            self.rest[oid] = {"order_id": oid, "wide_order_id": str(self.n * 2), "resting_order_id": str(self.n), "market_id": int(mid), "account": ACC, "side": b["side"], "size_steps": b["size_steps"],
                              "price_ticks": b["price_ticks"], "order_type": 1, "time_in_force": 0, "post_only": False, "reduce_only": False, "client_order_id": ""}
        return self.ok({"order_id": oid, "filled_quantity": ""})

    def fill(self, oid, price=None):
        """Тест: ордер исполнился (по своей цене или по price)."""
        o = self.orders[oid]
        price = Decimal(price) if price is not None else Decimal(o["price"])
        self.fill_position(o["market_id"], o["side"] == "BUY", Decimal(o["size"]), price)
        o.update(status="ORDER_STATUS_FILLED", filled_size=o["size"], avg_price=format(price, "f"))
        self.rest.pop(oid, None)

    def r_open(self, p, b):
        rows = [r for r in self.rest.values() if not p.get("market_id") or str(r["market_id"]) == str(p["market_id"])]
        return self.ok({"orders": rows, "total_orders": str(len(rows))})

    def r_by_id(self, oid, p):
        o = self.orders.get(oid)
        return self.ok({"order": o}) if o else self.err(404, "NotFound", "order not found")

    def r_cancel(self, p, b):
        r = self.rest.get(b["order_id"])
        if r is None:
            return self.err(400, "FailedPrecondition", "order not found")
        bad = self.check_permit(b["permit"], action_hash("RISE_PERPS_CANCEL_ORDER_V1", int(b["market_id"]), int(r["resting_order_id"])))
        if bad:
            return bad
        self.orders[b["order_id"]]["status"] = "ORDER_STATUS_CANCELLED"
        del self.rest[b["order_id"]]
        return self.ok({})


def adapter(fake=None, **kw):
    fake = fake or FakeRisex()
    a = RisexAdapter(ACC, SIGNER_KEY, "testnet", max_usd=kw.pop("max_usd", 100000), transport=fake, sleep=lambda s: None, **kw)
    a.client()._sleep = lambda s: None
    a.fake = fake
    return a


XAU_SYM = "XAU/USDT:USDT"


def test_symbols_map_to_usdc_markets_and_check_symbol_reports_what_exists():
    a = adapter()
    r = a.check_symbol(XAU_SYM)
    assert r["ok"] is True and r["price"] == pytest.approx(3639.0) and r["max_leverage"] == 20 and r["min_order"] == "0.1 XAU"
    miss = a.check_symbol("NOPE/USDT:USDT")
    assert miss["ok"] is False and "XAU" in miss["note"] and "SPY" in miss["note"]
    assert a.check_symbol("SPY/USDT:USDT")["note"] == "рынок закрыт для торговли"                       # рынок есть, но выключен
    assert a.last_price(XAU_SYM) == pytest.approx(3639.0)
    assert a.min_order_value(XAU_SYM) == pytest.approx(363.9)
    with pytest.raises(ExchangeError, match="нет рынка CL/USDC"):
        a.open_market("CL/USDT:USDT", "long", 100)
    with pytest.raises(ExchangeError, match="закрыт для торговли"):
        a.open_market("SPY/USDT:USDT", "long", 100)


def test_long_entry_sets_leverage_sends_a_signed_ioc_order_then_stop_on_whole_position_and_takes():
    a = adapter()
    f = a.fake
    r = a.open_market(XAU_SYM, "long", 1000, leverage=5, stop=3550.0, takes=[(3700.0, 50), (3750.0, 50)])
    assert r["status"] == "sent" and r["amount"] == pytest.approx(0.274) and r["price"] == pytest.approx(3639.0) and r["leverage"] == 5 and "warn" not in r
    assert f.leverage[XAU] == 5
    place = f.writes("/v1/orders/place")
    assert len(place) == 1
    body = place[0]["body"]
    assert body["side"] == 0 and body["order_type"] == 0 and body["time_in_force"] == 3 and body["reduce_only"] is False and body["size_steps"] == 274
    assert body["price_ticks"] * 0.1 == pytest.approx(3639.0 * 1.01, rel=1e-3)                                  # граница цены — 1 % выше марки (покупка)
    tp = f.writes("/v1/orders/tpsl")
    assert [(x["body"]["stop_type"], x["body"]["side"], x["body"]["size"], x["body"]["size_percent_bps"]) for x in tp] == [("STOP_LOSS", "SELL", "0.274", 10000), ("TAKE_PROFIT", "SELL", "0.137", 0),
                                                                                                                           ("TAKE_PROFIT", "SELL", "0.137", 0)]
    assert [o["stop_price"] for o in f.tpsl] == ["3550", "3700", "3750"] and all(o["status"] == "TPSL_ORDER_STATUS_ACCEPTED" for o in f.tpsl)
    assert [o["kind"] for o in r["orders"]] == ["stop", "take", "take"]
    idxs = sorted(i for _, i in f.used)                                                                           # каждое действие — свой номер подписи, подряд, без повторов
    assert idxs == list(range(len(idxs))) and len(idxs) == 2                                                      # плечо и ордер (TP/SL подписываются без номера)
    pos = a.positions()
    assert pos[0]["symbol"] == "XAU/USDC" and pos[0]["side"] == "long" and pos[0]["size"] == pytest.approx(0.274) and pos[0]["entry"] == pytest.approx(3639.0)
    acc = a.account()
    assert acc["equity"] == 1000 and acc["free"] == 990 and acc["used"] == 10
    assert sorted(o["type"] for o in a.open_orders()) == ["stop", "take", "take"]
    assert a.stop_prices(XAU_SYM, "long") == [3550.0]


def test_short_entry_uses_sell_side_negative_position_and_buy_protection():
    a = adapter()
    f = a.fake
    r = a.open_market(XAU_SYM, "short", 1000, leverage=3, stop=3720.0, takes=[(3560.0, 100)])
    assert r["status"] == "sent"
    assert f.writes("/v1/orders/place")[0]["body"]["side"] == 1
    assert [(o["stop_type"], o["side"]) for o in f.tpsl] == [("STOP_LOSS", "BUY"), ("TAKE_PROFIT", "BUY")]
    assert f.pos[XAU]["size"] == Decimal("-0.274")
    p = a.positions()[0]
    assert p["side"] == "short" and p["size"] == pytest.approx(0.274)                                              # у шорта размер отрицательный, сторона — по знаку
    assert a.stop_prices(XAU_SYM, "short") == [3720.0]


def test_levels_on_the_wrong_side_and_oversized_or_tiny_orders_are_rejected_before_anything_is_sent():
    a = adapter()
    f = a.fake
    with pytest.raises(ExchangeError, match="Стоп"):
        a.open_market(XAU_SYM, "long", 1000, 2, stop=3700.0, takes=[(3700.0, 100)])
    with pytest.raises(ExchangeError, match="Тейк"):
        a.open_market(XAU_SYM, "short", 1000, 2, stop=3700.0, takes=[(3700.0, 100)])
    with pytest.raises(ExchangeError, match="минимального ордера"):
        a.open_market(XAU_SYM, "long", 100, 2)                                                                     # 100 $ < 0.1 XAU
    small = adapter(max_usd=500)
    with pytest.raises(ExchangeError, match="TRADE_MAX_USD|максим|больше"):
        small.open_market(XAU_SYM, "long", 1000, 2)
    assert f.writes() == [] and small.fake.writes() == []


def test_leverage_is_an_integer_not_above_the_market_maximum():
    a = adapter()
    r = a.open_market(XAU_SYM, "long", 500, leverage=50)
    assert r["leverage"] == 20 and r["leverage_clamped"] is True and r["leverage_requested"] == 50 and a.fake.leverage[XAU] == 20
    b = adapter()
    r = b.open_market(XAU_SYM, "long", 500, leverage=2.7)
    assert r["leverage"] == 2 and b.fake.leverage[XAU] == 2


def test_take_below_the_minimum_order_is_skipped_with_a_visible_warning_and_the_last_take_takes_the_rest():
    a = adapter()
    r = a.open_market(XAU_SYM, "long", 500, 2, stop=3550.0, takes=[(3700.0, 50), (3750.0, 50)])                   # 0.137 XAU: половина 0.068 меньше минимума 0.1
    assert r["status"] == "sent" and r["amount"] == pytest.approx(0.137)
    assert "тейк 3700 пропущен" in r["warn"] and "0.1" in r["warn"]
    takes = [o for o in a.fake.tpsl if o["stop_type"] == "TAKE_PROFIT"]
    assert [(o["stop_price"], o["size"]) for o in takes] == [("3750", "0.137")]


def test_thin_book_is_retried_and_a_totally_empty_one_ends_with_a_clear_error_and_no_position():
    a = adapter()
    a.fake.unfilled = 2                                                                                            # две попытки без исполнения, третья проходит
    r = a.open_market(XAU_SYM, "long", 1000, 2)
    assert r["status"] == "sent" and len(a.fake.writes("/v1/orders/place")) == 3 and a.fake.pos[XAU]["size"] == Decimal("0.274")
    b = adapter()
    b.fake.liquidity[XAU] = False
    with pytest.raises(ExchangeError, match="не исполнился"):
        b.open_market(XAU_SYM, "long", 1000, 2)
    assert b.fake.pos == {} and b.fake.tpsl == []


def test_if_stop_or_takes_cannot_be_placed_the_fresh_position_is_closed_not_left_unprotected():
    a = adapter()
    a.fake.fail_tpsl = "Maximum TP/SL orders reached"
    with pytest.raises(ExchangeError, match="стоп/тейки не поставлены.*позиция закрыта"):
        a.open_market(XAU_SYM, "long", 1000, 2, stop=3550.0, takes=[(3700.0, 100)])
    assert a.fake.pos[XAU]["size"] == 0


def test_a_used_nonce_is_resynced_and_the_action_retried_once():
    a = adapter()
    f = a.fake
    f.used.add((5, 0))                                                                                              # номер 0 уже занят (например, действием с сайта RISEx)
    f.stale_nonce = 1                                                                                               # а nonce-state отдаёт устаревшее «следующий свободный — 0»
    r = a.open_market(XAU_SYM, "long", 1000, 2)
    assert r["status"] == "sent" and f.pos[XAU]["size"] == Decimal("0.274") and f.leverage[XAU] == 2
    assert len(f.writes("/v1/account/leverage")) == 2                                                               # первая попытка отвергнута (NonceUsed), вторая — с новым номером
    assert sorted(i for _, i in f.used) == [0, 1, 2]                                                                # дальше номера идут подряд, без повторов


def test_a_nonce_error_that_repeats_is_reported_and_not_retried_forever():
    a = adapter()
    f = a.fake
    f.all_used = True                                                                                               # биржа отвергает любой номер
    with pytest.raises(RisexError, match="NonceUsed"):
        a.open_market(XAU_SYM, "long", 1000, 2)
    assert len(f.writes("/v1/account/leverage")) == 3 and f.pos == {}                                               # три попытки и ошибка, не бесконечно; ничего не открыто


def test_several_used_numbers_in_a_row_are_skipped_within_three_attempts():
    a = adapter()
    f = a.fake
    f.used.update({(5, i) for i in range(0, 5)})                                                                    # сайт занял номера 0…4, а состояние на бирже отстаёт
    f.stale_nonce = 9
    r = a.open_market(XAU_SYM, "long", 1000, 2)
    assert r["status"] == "sent" and f.pos[XAU]["size"] == Decimal("0.274")


def test_the_mainnet_nonce_error_text_is_recognized_and_the_action_is_retried():
    """Основная сеть отвечает не кодом «NonceUsed», а текстом «PlaceOrder reverted: permit nonce already used or stale (anchor=…, index=…)»: раньше такой ответ не считался ошибкой номера, повтора не было и вход терялся."""
    a = adapter()
    f = a.fake
    f.mainnet_text = True
    f.used.add((5, 0))
    f.stale_nonce = 1
    r = a.open_market(XAU_SYM, "long", 1000, 2)
    assert r["status"] == "sent" and f.pos[XAU]["size"] == Decimal("0.274") and f.leverage[XAU] == 2
    assert len(f.writes("/v1/account/leverage")) == 2
    e = RisexError("x", raw="PlaceOrder reverted: permit nonce already used or stale (anchor=2, index=1, tx=0x61ee3e28)")
    assert e.nonce_problem and e.used_nonce == (2, 1)
    for raw in ("NonceUsed", "InvalidNonceAnchor", "InvalidNonceIndex", "permit nonce expired"):
        assert RisexError("x", raw=raw).nonce_problem
    for raw in ("not enough balance", "Order not filled", "signature does not match signer", ""):
        assert not RisexError("x", raw=raw).nonce_problem and RisexError("x", raw=raw).used_nonce is None


def test_a_lagging_nonce_state_does_not_hand_out_the_rejected_number_again():
    """Состояние номеров на бирже отстаёт (после только что исполненных действий отдаёт прежнее): отвергнутый номер из текста ошибки больше не выдаётся, повтор проходит со следующим."""
    a = adapter()
    f = a.fake
    f.mainnet_text = True
    f.used.update({(5, 0), (5, 1)})
    f.stale_nonce = 6                                                                                               # каждое чтение состояния — «следующий свободный 1», хотя занято 0 и 1
    r = a.open_market(XAU_SYM, "long", 1000, 2)
    assert r["status"] == "sent" and f.pos[XAU]["size"] == Decimal("0.274")
    writes = f.writes("/v1/account/leverage")
    assert len(writes) == 2 and writes[1]["body"]["permit_params"]["nonce_bitmap_index"] == 2                      # вторая попытка — сразу с номером 2, а не с тем же 1


def test_nonces_never_go_back_when_the_exchange_state_lags():
    from app.risex import Nonces
    now = [0.0]
    n = Nonces(lambda: (5, 0), ttl=20, clock=lambda: now[0])                                                        # биржа всё время отдаёт «свободен 0»
    assert [n.take() for _ in range(3)] == [(5, 0), (5, 1), (5, 2)]
    now[0] = 100                                                                                                    # время вышло — состояние читается заново и отстаёт
    assert n.take() == (5, 3)
    n.fetch = lambda: (5, 10)                                                                                       # номера занял кто-то ещё (сайт): идём за биржей
    now[0] = 200
    assert n.take() == (5, 10)
    n.invalidate((5, 12))                                                                                           # биржа назвала занятым 12 — не выдавать его и всё до него
    n.fetch = lambda: (5, 11)
    assert n.take() == (5, 13)
    n.fetch = lambda: (7, 0)                                                                                        # якорь на бирже вырос — идём за ним
    n.invalidate()
    assert n.take() == (7, 0)


def test_wrong_signer_is_reported_with_a_hint_and_nothing_changes():
    f = FakeRisex()
    a = RisexAdapter(ACC, "0x" + "33" * 32, "testnet", max_usd=100000, transport=f, sleep=lambda s: None)       # ключ не того подписанта: биржа не узнаёт подпись
    a.client()._sleep = lambda s: None
    with pytest.raises(RisexError, match="подпись не совпала") as e:
        a.open_market(XAU_SYM, "long", 1000, 2)
    assert e.value.status == 403 and f.pos == {} and f.tpsl == [] and f.writes("/v1/orders/place") == []
    assert explain("signature does not match signer").startswith("подпись не совпала")


def test_set_stop_places_the_new_one_first_then_removes_the_old_and_leaves_takes():
    a = adapter()
    a.open_market(XAU_SYM, "long", 1000, 2, stop=3550.0, takes=[(3700.0, 100)])
    f = a.fake
    f.calls.clear()
    r = a.set_stop(XAU_SYM, "long", 3600.5)
    assert r["status"] == "sent" and r["removed_old"] == 1
    order = [c["path"] for c in f.writes()]
    assert order == ["/v1/orders/tpsl", "/v1/orders/tpsl/cancel"]                                                  # сначала новый стоп, потом снятие старого
    assert sorted((o["stop_type"], o["stop_price"]) for o in f.tpsl) == [("STOP_LOSS", "3600.5"), ("TAKE_PROFIT", "3700")]
    assert a.set_stop(XAU_SYM, "short", 3700.0)["status"] == "skipped"                                             # встречной позиции нет


def test_stop_above_the_market_on_a_long_is_rejected_by_the_exchange_and_reported_not_swallowed():
    a = adapter()
    a.open_market(XAU_SYM, "long", 1000, 2, stop=3550.0)
    with pytest.raises(RisexError, match="цена стопа с неверной стороны|stop loss"):
        a.set_stop(XAU_SYM, "long", 3700.0)
    assert [o["stop_price"] for o in a.fake.tpsl] == ["3550"]                                                      # прежний стоп на месте


def test_close_market_full_partial_missing_and_orders_are_removed_with_the_position():
    a = adapter()
    a.open_market(XAU_SYM, "long", 1000, 2, stop=3550.0, takes=[(3700.0, 100)])
    r = a.close_market(XAU_SYM, "long", 0.5)
    assert r["status"] == "sent" and r["closed"] == pytest.approx(0.137) and a.fake.pos[XAU]["size"] == Decimal("0.137")
    close = a.fake.writes("/v1/orders/place")[-1]["body"]
    assert close["reduce_only"] is True and close["side"] == 1
    assert a.close_market(XAU_SYM, "short", 1.0)["status"] == "skipped"
    assert a.close_market(XAU_SYM, "long", 1.0)["status"] == "sent" and a.fake.pos[XAU]["size"] == 0
    assert a.positions() == []
    a.open_market(XAU_SYM, "long", 1000, 2, stop=3550.0)
    assert a.clear_orders(XAU_SYM, "long") >= 1 and a.fake.tpsl == []


def test_close_that_does_not_fill_raises_and_leaves_the_position():
    a = adapter()
    a.open_market(XAU_SYM, "short", 1000, 2)
    a.fake.liquidity[XAU] = False
    with pytest.raises(ExchangeError, match="закрытие не исполнилось"):
        a.close_market(XAU_SYM, "short", 1.0)
    assert a.fake.pos[XAU]["size"] == Decimal("-0.274")


def test_close_all_cancels_orders_and_closes_every_position_and_reports_per_position_errors():
    a = adapter()
    a.open_market(XAU_SYM, "long", 1000, 2, stop=3550.0, takes=[(3700.0, 100)])
    a.open_market("XAG/USDT:USDT", "short", 300, 2, stop=48.0)
    r = a.close_all()
    assert len(r["closed"]) == 2 and r["errors"] == [] and r["cancelled"] == 3
    assert a.fake.tpsl == [] and a.positions() == []
    b = adapter()
    b.open_market(XAU_SYM, "long", 1000, 2)
    b.open_market("XAG/USDT:USDT", "long", 300, 2)
    b.fake.liquidity[XAG] = False
    r = b.close_all()
    assert [x["symbol"] for x in r["closed"]] == ["XAU/USDC"] and len(r["errors"]) == 1 and "XAG/USDC" in r["errors"][0]


def test_not_configured_adapter_explains_how_to_connect():
    a = RisexAdapter("", "", "testnet")
    with pytest.raises(NotConfigured, match="/risex"):
        a.positions()
    assert a.describe()["name"] == "risex" and a.describe()["label"] == "RISEx" and a.describe()["net"] == "testnet" and a.describe()["testnet"] is True


def test_verify_accepts_a_registered_api_key_and_rejects_bad_ones_with_clear_texts():
    f = FakeRisex()
    ok = verify_risex(ACC, SIGNER_KEY, "testnet", transport=f)
    assert ok["account"] == ACC and ok["signer"] == SIGNER and ok["equity"] == 1000 and ok["net"] == "testnet"
    assert verify_risex(ACC, SIGNER_KEY[2:], "testnet", transport=f)["signer"] == SIGNER                           # ключ без 0x тоже годится
    with pytest.raises(ValueError, match="Адрес аккаунта"):
        verify_risex("0x123", SIGNER_KEY, "testnet", transport=f)
    with pytest.raises(ValueError, match="Приватный ключ"):
        verify_risex(ACC, "не ключ", "testnet", transport=f)
    with pytest.raises(ValueError, match="основного кошелька"):
        verify_risex(ACC, MAIN_KEY, "testnet", transport=f)
    f.registered = 0
    with pytest.raises(ValueError, match="не зарегистрирован"):
        verify_risex(ACC, SIGNER_KEY, "testnet", transport=f)
    f.registered = 2
    with pytest.raises(ValueError, match="отозван"):
        verify_risex(ACC, SIGNER_KEY, "testnet", transport=f)


def test_the_trading_log_never_contains_the_signer_key_even_inside_an_exchange_error(tmp_path, monkeypatch):
    from app import tradelog
    monkeypatch.setenv("TRADE_LOG_FILE", str(tmp_path / "t.log"))
    tradelog._logger = None
    a = adapter()
    a.fake.fail_tpsl = "rejected for key " + SIGNER_KEY[2:]                                                         # биржа «эхом» вернула ключ в тексте ошибки
    with pytest.raises(ExchangeError):
        a.open_market(XAU_SYM, "long", 1000, 2, stop=3550.0)
    text = (tmp_path / "t.log").read_text(encoding="utf-8")
    assert "order_fail" in text and "exchange_fail" in text and SIGNER_KEY[2:] not in text and SIGNER_KEY not in text
    tradelog._logger = None


def test_adapter_for_builds_risex_from_the_saved_account_and_it_is_not_a_crypto_exchange(auth_env):
    from app.db import EXCHANGES, TRADFI_EXCHANGES
    from app.secrets_store import encrypt
    from app.trading import adapters_for
    db = auth_env
    uid = db.check_login("alice", "alice-password")["id"]
    assert isinstance(adapter_for(db, uid, "risex"), DryRunAdapter)
    db.set_exchange_account(uid, "risex", ACC, encrypt(SIGNER_KEY, db.path), True, SIGNER, net="testnet")
    a = adapter_for(db, uid, "risex")
    assert isinstance(a, RisexAdapter) and a.account_addr == ACC and a.signer_key == SIGNER_KEY and a.net == "testnet" and a.testnet is True and a.user_id == uid
    assert adapter_for(db, uid, "risex") is a
    db.set_exchange_account(uid, "risex", ACC, encrypt(SIGNER_KEY, db.path), False, SIGNER, net="mainnet")
    b = adapter_for(db, uid, "risex")
    assert b is not a and b.net == "mainnet" and b.testnet is False
    assert "risex" not in adapters_for(db, uid) and "risex" in adapters_for(db, uid, tradfi=True) and "risex" not in EXCHANGES and "risex" in TRADFI_EXCHANGES


def test_panic_includes_a_connected_risex_account_even_though_crypto_lists_do_not(auth_env):
    from app.secrets_store import encrypt
    from app.trading import adapters_for
    import app.trading as trading
    db = auth_env
    uid = db.check_login("alice", "alice-password")["id"]
    sub = db.add_tradfi_sub(uid, "золото", "gold", {"x": 1}, {"closed": 0, "wins": 0, "pnl": 0, "positions": [], "outbox": []})
    db.set_tradfi_auto(uid, sub["id"] if isinstance(sub, dict) else sub, "risex", open=True)
    db.set_exchange_account(uid, "risex", ACC, encrypt(SIGNER_KEY, db.path), True, SIGNER, net="testnet")
    fake = FakeRisex()
    real = adapter_for(db, uid, "risex")
    real._transport = fake
    real._client = None
    real._sleep = lambda s: None
    real.client()._sleep = lambda s: None
    real.open_market(XAU_SYM, "long", 1000, 2, stop=3550.0)
    r = manage.panic(db, adapters_for(db, uid), uid)
    assert any(c["symbol"] == "XAU/USDC" for c in r["closed"]) and r["errors"] == [] and fake.pos[XAU]["size"] == 0 and fake.tpsl == []
    assert any(e["name"] == "risex" for e in r["exchanges"])
    trading.forget_adapter(uid)
    assert db.tradfi_sub(uid, sub["id"] if isinstance(sub, dict) else sub)["auto"]["risex"]["open"] is False        # автоторговля на RISEx выключена вместе со всем остальным


# ---------- лимитный вход (TradFi) ----------
class Lossy:
    """Транспорт, который один раз обрывает связь на постановке ордера: lose="after" — запрос дошёл и исполнен биржей, ответ потерян; lose="before" — до биржи запрос не дошёл."""
    def __init__(self, fake):
        self.fake, self.lose = fake, None

    def __call__(self, method, url, *a):
        hit = self.lose and method == "POST" and url.endswith("/v1/orders/place")
        if hit and self.lose == "before":
            self.lose = None
            raise OSError("connection reset")
        r = self.fake(method, url, *a)
        if hit:
            self.lose = None
            raise OSError("connection reset")
        return r

    def __getattr__(self, name):
        return getattr(self.fake, name)


def test_limit_entry_rests_in_the_book_as_a_signed_gtc_limit_with_the_price_rounded_in_favour_of_the_account():
    a = adapter()
    f = a.fake
    r = a.place_limit_entry(XAU_SYM, "long", 1000, 3610.04, leverage=5)                                        # цена покупки округляется вниз к шагу 0.1
    assert r["status"] == "sent" and r["price"] == pytest.approx(3610.0) and r["amount"] == pytest.approx(0.277) and r["leverage"] == 5 and r["order_id"].startswith("0x")
    assert r["notional"] == pytest.approx(0.277 * 3610.0) and r["margin"] == pytest.approx(0.277 * 3610.0 / 5)
    body = f.writes("/v1/orders/place")[0]["body"]
    assert (body["order_type"], body["time_in_force"], body["side"], body["post_only"], body["reduce_only"], body["price_ticks"], body["size_steps"]) == (1, 0, 0, False, False, 36100, 277)
    assert f.leverage[XAU] == 5 and a.positions() == []                                                          # позиции нет: ордер только стоит
    assert [(o["type"], o["side"], o["price"], o["amount"]) for o in a.open_orders()] == [("limit", "buy", 3610.0, 0.277)]
    short = a.place_limit_entry(XAU_SYM, "short", 1000, 3670.01, leverage=3)                                   # цена продажи — вверх
    assert short["price"] == pytest.approx(3670.1) and f.writes("/v1/orders/place")[1]["body"]["side"] == 1 and f.writes("/v1/orders/place")[1]["body"]["price_ticks"] == 36701


def test_order_state_follows_the_order_and_cancel_removes_only_that_order():
    a = adapter()
    f = a.fake
    one = a.place_limit_entry(XAU_SYM, "long", 1000, 3600.0, 3)
    two = a.place_limit_entry(XAU_SYM, "long", 1000, 3590.0, 3)
    assert a.order_state(one["order_id"], XAU_SYM) == {"status": "open", "filled": 0.0, "amount": pytest.approx(0.277), "avg": None}
    assert a.cancel_order_id(one["order_id"], XAU_SYM)["status"] == "sent"
    assert list(f.rest) == [two["order_id"]]                                                                     # второй ордер (например, другого конфига) на месте
    assert a.order_state(one["order_id"], XAU_SYM)["status"] == "canceled"
    n = len(f.writes("/v1/orders/cancel"))
    assert a.cancel_order_id(one["order_id"], XAU_SYM)["status"] == "skipped" and len(f.writes("/v1/orders/cancel")) == n      # снятый ордер второй раз не отменяется
    assert a.order_state("0x" + "ff" * 24, XAU_SYM)["status"] == "unknown"                                      # такого ордера биржа не знает


def test_a_filled_limit_gives_filled_state_the_real_entry_and_protection_from_it():
    a = adapter()
    f = a.fake
    r = a.place_limit_entry(XAU_SYM, "long", 1000, 3600.0, 3)
    f.fill(r["order_id"])                                                                                        # биржа исполнила ордер по своей цене
    st = a.order_state(r["order_id"], XAU_SYM)
    assert st["status"] == "filled" and st["filled"] == pytest.approx(0.277) and st["avg"] == pytest.approx(3600.0)
    pos = a.positions()[0]
    assert pos["side"] == "long" and pos["size"] == pytest.approx(0.277) and pos["entry"] == pytest.approx(3600.0)
    assert a.cancel_order_id(r["order_id"], XAU_SYM)["status"] == "skipped"                                      # исполненный ордер не отменяют
    out = a.protect(XAU_SYM, "long", pos["size"], 3564.0, [(3700.0, 100)])
    assert out["status"] == "sent" and [o["kind"] for o in out["orders"]] == ["stop", "take"]
    assert sorted((o["stop_type"], o["stop_price"]) for o in f.tpsl) == [("STOP_LOSS", "3564"), ("TAKE_PROFIT", "3700")]


def test_a_limit_above_the_market_for_a_long_crosses_the_book_and_fills_at_once():
    a = adapter()
    r = a.place_limit_entry(XAU_SYM, "long", 1000, 3700.0, 3)
    assert a.order_state(r["order_id"], XAU_SYM)["status"] == "filled" and a.positions()[0]["entry"] == pytest.approx(3639.0) and a.open_orders() == []


def test_limit_entry_size_checks_happen_before_anything_is_sent_and_leverage_is_clamped():
    a = adapter(max_usd=500)
    f = a.fake
    with pytest.raises(ExchangeError, match="TRADE_MAX_USD"):
        a.place_limit_entry(XAU_SYM, "long", 1000, 3600.0, 3)
    with pytest.raises(ExchangeError, match="меньше минимального"):
        a.place_limit_entry(XAU_SYM, "long", 100, 3600.0, 3)
    with pytest.raises(ExchangeError, match="нет рынка CL/USDC"):
        a.place_limit_entry("CL/USDT:USDT", "long", 100, 70.0, 3)
    assert f.writes("/v1/orders/place") == [] and f.writes("/v1/account/leverage") == []
    r = a.place_limit_entry(XAU_SYM, "long", 450, 3600.0, 50)
    assert r["leverage"] == 20 and r["leverage_clamped"] is True and r["leverage_requested"] == 50


def test_a_lost_reply_is_reconciled_with_the_resting_order_and_no_second_order_is_placed():
    fake = FakeRisex()
    lossy = Lossy(fake)
    a = adapter(lossy)
    lossy.lose = "after"                                                                                         # ордер встал, а ответа нет
    r = a.place_limit_entry(XAU_SYM, "long", 1000, 3600.0, 3)
    assert r["order_id"] in fake.rest and len(fake.rest) == 1 and len(fake.writes("/v1/orders/place")) == 1


def test_a_request_that_never_reached_the_exchange_is_an_error_and_leaves_no_order():
    fake = FakeRisex()
    lossy = Lossy(fake)
    a = adapter(lossy)
    lossy.lose = "before"
    with pytest.raises(ExchangeError, match="нет ответа"):
        a.place_limit_entry(XAU_SYM, "long", 1000, 3600.0, 3)
    assert fake.rest == {} and fake.writes("/v1/orders/place") == []


def test_close_all_also_cancels_waiting_limit_orders_on_markets_without_a_position():
    a = adapter()
    f = a.fake
    a.place_limit_entry("XAG/USDT:USDT", "long", 100, 45.0, 3)
    held = a.place_limit_entry(XAU_SYM, "long", 1000, 3600.0, 3)
    f.fill(held["order_id"])                                                                                     # на золоте позиция есть, на серебре только ждущий ордер
    a.place_limit_entry(XAU_SYM, "long", 1000, 3500.0, 3)
    r = a.close_all()
    assert r["errors"] == [] and [c["symbol"] for c in r["closed"]] == ["XAU/USDC"] and r["cancelled"] >= 2
    assert f.rest == {} and a.open_orders() == []


# ---------- несколько позиций по одному тикеру: только свои ордера и свой объём ----------
def test_open_own_places_the_stop_for_the_entry_amount_not_for_the_whole_position():
    a = adapter()
    f = a.fake
    r = a.open_own(XAU_SYM, "long", 1000, 5, stop=3550.0, takes=[(3700.0, 50), (3750.0, 50)])
    tp = f.writes("/v1/orders/tpsl")
    assert [(x["body"]["stop_type"], x["body"]["size"], x["body"]["size_percent_bps"]) for x in tp] == [("STOP_LOSS", "0.274", 0), ("TAKE_PROFIT", "0.137", 0), ("TAKE_PROFIT", "0.137", 0)]    # стоп — не «на всю позицию»
    assert [(o["kind"], o["amount"]) for o in r["orders"]] == [("stop", pytest.approx(0.274)), ("take", pytest.approx(0.137)), ("take", pytest.approx(0.137))]
    plain = adapter()
    plain.open_market(XAU_SYM, "long", 1000, 5, stop=3550.0)
    assert plain.fake.writes("/v1/orders/tpsl")[0]["body"]["size_percent_bps"] == 10000                              # обычный вход — как раньше


def test_own_primitives_cancel_by_id_stop_by_amount_and_close_exact_amount_without_touching_other_orders():
    a = adapter()
    f = a.fake
    one = a.open_own(XAU_SYM, "long", 1000, 5, stop=3550.0, takes=[(3700.0, 100)])
    two = a.open_own(XAU_SYM, "long", 1000, 5, stop=3560.0, takes=[(3710.0, 100)])
    ids1, ids2 = {o["id"] for o in one["orders"]}, {o["id"] for o in two["orders"]}
    assert len(ids1) == len(ids2) == 2 and a.live_order_ids(XAU_SYM) == ids1 | ids2
    stop = a.own_stop(XAU_SYM, "long", 0.1, 3580.0)
    placed = [o for o in f.tpsl if o["order_id"] == stop["id"]][0]
    assert placed["size"] == "0.1" and placed["size_percent_bps"] == 0 and stop["amount"] == pytest.approx(0.1)
    old = [o["id"] for o in one["orders"] if o["kind"] == "stop"]
    assert a.cancel_ids(XAU_SYM, old + ["нет-такого"]) == 1
    assert a.live_order_ids(XAU_SYM) == (ids1 | ids2 | {stop["id"]}) - set(old)
    r = a.close_amount(XAU_SYM, "long", 0.137)
    assert r["status"] == "sent" and r["closed"] == pytest.approx(0.137) and f.pos[XAU]["size"] == Decimal("0.411")
    assert a.live_order_ids(XAU_SYM) == (ids1 | ids2 | {stop["id"]}) - set(old)                                      # закрытие части позиции не сняло ни одного ордера
    assert a.close_amount(XAU_SYM, "short", 0.1)["status"] == "skipped" and a.close_amount(XAU_SYM, "long", 99)["closed"] == pytest.approx(0.411)


def test_open_own_that_cannot_protect_closes_only_its_own_amount_and_keeps_the_other_entries_orders():
    a = adapter()
    f = a.fake
    one = a.open_own(XAU_SYM, "long", 1000, 5, stop=3550.0, takes=[(3700.0, 100)])
    keep = a.live_order_ids(XAU_SYM)
    f.fail_tpsl = "Maximum TP/SL orders reached"
    with pytest.raises(ExchangeError, match="стоп/тейки не поставлены.*позиция закрыта"):
        a.open_own(XAU_SYM, "long", 1000, 5, stop=3550.0, takes=[(3700.0, 100)])
    assert f.pos[XAU]["size"] == Decimal(str(one["amount"])) and a.live_order_ids(XAU_SYM) == keep


def _take_count(f, market=XAU):
    return sum(1 for o in f.tpsl if o["stop_type"] == "TAKE_PROFIT" and o["market_id"] == market)


def test_take_profit_limit_per_market_refuses_the_entry_before_any_order():
    """RISEx разрешает не больше 10 TAKE_PROFIT-ордеров на рынок (в том числе от других входов): вход, который превысил бы лимит, не отправляется вообще — ни плеча, ни ордера."""
    a = adapter()
    f = a.fake
    for _ in range(4):
        a.open_own(XAU_SYM, "long", 1000, 2, stop=3550.0, takes=[(3700.0, 50), (3800.0, 50)])
    assert _take_count(f) == 8
    assert a.takes_cap(XAU_SYM, 2) is None                                                                          # 8 + 2 = 10 — ещё можно
    a.open_own(XAU_SYM, "long", 1000, 2, stop=3550.0, takes=[(3700.0, 50), (3800.0, 50)])
    assert _take_count(f) == 10
    reason = a.takes_cap(XAU_SYM, 1)
    assert "уже стоит 10" in reason and "добавит ещё 1" in reason and "не больше 10" in reason and "RISEX_MAX_TP_PER_MARKET" in reason
    writes, size = len(f.writes()), f.pos[XAU]["size"]
    for opener in (a.open_own, a.open_market):
        with pytest.raises(ExchangeError, match="не больше 10 на рынок"):
            opener(XAU_SYM, "long", 1000, 2, stop=3550.0, takes=[(3700.0, 100)])
    assert len(f.writes()) == writes and f.pos[XAU]["size"] == size and _take_count(f) == 10                       # ни плеча, ни ордера, позиция не выросла
    a.open_own(XAU_SYM, "long", 1000, 2, stop=3550.0)                                                              # вход без тейков лимит не задевает
    assert _take_count(f) == 10


def test_take_profit_limit_counts_only_take_profits_of_the_same_market_and_can_be_changed(monkeypatch):
    a = adapter()
    f = a.fake
    for _ in range(5):
        a.open_own(XAU_SYM, "long", 1000, 2, stop=3550.0, takes=[(3700.0, 50), (3800.0, 50)])
    assert a.takes_cap(XAU_SYM, 1)
    assert a.takes_cap("XAG/USDT:USDT", 2) is None                                                                  # другой рынок — свои 10
    stops_only = adapter()
    for _ in range(12):
        stops_only.open_own(XAU_SYM, "long", 1000, 2, stop=3550.0)                                                  # стопы лимит тейков не занимают
    assert stops_only.takes_cap(XAU_SYM, 10) is None and stops_only.takes_cap(XAU_SYM, 11)
    monkeypatch.setenv("RISEX_MAX_TP_PER_MARKET", "12")
    assert a.takes_cap(XAU_SYM, 2) is None and a.takes_cap(XAU_SYM, 3)
    monkeypatch.setenv("RISEX_MAX_TP_PER_MARKET", "0")                                                              # 0 — не проверять
    assert a.takes_cap(XAU_SYM, 50) is None
    monkeypatch.setenv("RISEX_MAX_TP_PER_MARKET", "много")
    assert a.max_takes() == 10


def test_a_read_failure_of_orders_does_not_send_the_entry():
    a = adapter()
    f = a.fake
    original = f.r_tpsl_list
    f.r_tpsl_list = lambda p, b: f.err(500, "Internal", "boom")
    f.routes = lambda method, path, _orig=f.routes: f.r_tpsl_list if (method == "GET" and path == "/v1/orders/tpsl") else _orig(method, path)
    with pytest.raises(ExchangeError):
        a.open_own(XAU_SYM, "long", 1000, 2, stop=3550.0, takes=[(3700.0, 100)])
    assert f.writes("/v1/orders/place") == [] and f.pos == {}
    f.r_tpsl_list = original


def test_the_exchange_message_about_the_take_profit_limit_is_explained():
    assert "лимит TAKE_PROFIT" in explain("maximum 10 TAKE_PROFIT orders allowed per market")


def test_the_non_risex_adapters_have_no_take_limit():
    from app.trading import DryRunAdapter
    assert DryRunAdapter().takes_cap("XAU/USDT:USDT", 50) is None


def test_protect_of_one_of_several_entries_sizes_its_stop_to_that_entry_not_the_whole_position():
    a = adapter()
    a.open_own(XAU_SYM, "long", 1000, 5)
    r = a.protect(XAU_SYM, "long", 0.1, stop=3550.0, own=True)
    placed = [o for o in a.fake.tpsl if o["order_id"] == r["orders"][0]["id"]][0]
    assert placed["size"] == "0.1" and placed["size_percent_bps"] == 0
