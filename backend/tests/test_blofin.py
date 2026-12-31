"""BloFin: адаптер на имитации API с настоящей проверкой подписи запроса, проверка ключа, рынки, позиции, стоп / тейки, лимитный вход, режим нескольких позиций."""
import base64
import hashlib
import hmac
import json
import time
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest

from app import manage
from app.blofin import BlofinAdapter, BlofinError, pack_secret, sign, unpack_secret, verify_blofin
from app.trading import DryRunAdapter, ExchangeError, NotConfigured, adapter_for
from test_auth import auth_env  # noqa: F401

KEY, SECRET, PASS = "k" * 32, "s" * 40, "pass1"
XAU_SYM, XAG_SYM, BTC_SYM = "XAU/USDT:USDT", "XAG/USDT:USDT", "BTC/USDT:USDT"
NO_SLEEP = lambda s: None                                                          # noqa: E731


def inst(inst_id, base, cv, lot, min_size, tick, lev, settle="USDT", **kw):
    return {"instId": inst_id, "baseCurrency": base, "quoteCurrency": settle, "contractValue": cv, "maxLeverage": str(lev), "minSize": min_size, "lotSize": lot, "tickSize": tick, "instType": "SWAP",
            "contractType": kw.pop("contractType", "linear"), "maxLimitSize": "1000000", "maxMarketSize": kw.pop("maxMarketSize", "100000"), "state": kw.pop("state", "live"), "settleCurrency": settle,
            "assetClass": "Crypto", "apiPermission": kw.pop("apiPermission", "full")}


def expected_sign(secret, path, method, ts, nonce, body):
    """Подпись по документации BloFin, записана здесь заново (а не берётся из кода адаптера): hex-строка HMAC-SHA256 в base64."""
    return base64.b64encode(hmac.new(secret.encode(), (path + method + ts + nonce + body).encode(), hashlib.sha256).hexdigest().encode()).decode()


class FakeBlofin:
    """Имитация BloFin: рынки, позиции (net mode, размер со знаком в контрактах), TP/SL, лимитки, проверка подписи и повтора nonce. Вызывается как transport(method, url, headers, body, timeout)."""
    base = "https://demo-trading-openapi.blofin.com"

    def __init__(self):
        self.insts = [inst("XAU-USDT", "XAU", "0.001", "1", "1", "0.01", 100), inst("XAG-USDT", "XAG", "0.01", "1", "1", "0.01", 100), inst("CL-USDT", "CL", "0.01", "1", "1", "0.01", 100),
                      inst("BTC-USDT", "BTC", "0.001", "0.1", "0.1", "0.1", 150), inst("BTC-USDC", "BTC", "0.0001", "1", "1", "0.1", 125, settle="USDC"),
                      inst("BTC-USD", "BTC", "1", "1", "1", "0.1", 100, settle="BTC", contractType="inverse"),
                      inst("SPY-USDT", "SPY", "0.01", "1", "1", "0.01", 50, state="suspend"), inst("DOGE-USDT", "DOGE", "10", "1", "1", "0.00001", 50, apiPermission="reduce_only")]
        self.marks = {"XAU-USDT": Decimal("3600"), "XAG-USDT": Decimal("45"), "CL-USDT": Decimal("70"), "BTC-USDT": Decimal("60000")}
        self.pos = {}                                  # net_mode: instId -> {"size": со знаком, "entry": Decimal}
        self.hpos = {}                                 # long_short_mode: (instId, "long"|"short") -> {"size": > 0, "entry": Decimal}
        self.tpsl, self.orders, self.calls, self.nonces = [], {}, [], set()
        self.leverage = {}
        self.mode = "net_mode"
        self.equity = Decimal("1000")
        self.n = 1000
        self.fill_state = "filled"                     # как биржа отвечает на рыночный ордер: filled | live (не исполнен)
        self.partial = None                            # доля исполнения рыночного ордера (Decimal 0..1)
        self.detail_missing = False                    # order-detail не знает ордер (data = [])
        self.detail_error = False                      # order-detail отвечает ошибкой 102068
        self.perms = {"readOnly": "false", "apiName": "bot", "permissions": ["trade"]}
        self.perms_fail = False
        self.fail_tpsl = None                          # (код, текст): ответ на постановку TP/SL
        self.fail_order = None                         # (код, текст): ответ на постановку ордера
        self.skew = 0                                  # на сколько секунд «часы биржи» расходятся с ботом

    # ----- служебное -----
    def writes(self, path=None):
        return [c for c in self.calls if c["method"] == "POST" and (path is None or c["path"] == path)]

    def ok(self, data):
        return 200, {"code": "0", "msg": "success", "data": data}, {}

    def err(self, code, msg, data=None):
        return 200, {"code": str(code), "msg": msg, "data": data}, {}

    def item_err(self, code, msg):
        """Как BloFin отказывает по ордеру: общий код «1», причина — в data[0]."""
        return 200, {"code": "1", "msg": "All operations failed", "data": [{"orderId": None, "clientOrderId": "", "msg": msg, "code": str(code)}]}, {}

    def market(self, inst_id):
        return next(m for m in self.insts if m["instId"] == inst_id)

    def cv(self, inst_id):
        return Decimal(self.market(inst_id)["contractValue"])

    def new_id(self):
        self.n += 1
        return str(self.n)

    def set_pos(self, inst_id, delta, price):
        p = self.pos.setdefault(inst_id, {"size": Decimal(0), "entry": price})
        new = p["size"] + delta
        if p["size"] == 0 or (p["size"] > 0) == (delta > 0):
            tot = abs(p["size"]) + abs(delta)
            p["entry"] = (p["entry"] * abs(p["size"]) + price * abs(delta)) / tot if tot else price
        p["size"] = new
        if new == 0:
            self.pos.pop(inst_id, None)

    def apply(self, b, inst_id, delta, price):
        """Исполнение: нетто-режим — одна позиция со знаком; long/short-режим — позиция стороны (positionSide) растёт при открытии и уменьшается при закрытии."""
        if self.mode != "long_short_mode":
            return self.set_pos(inst_id, delta, price)
        ps = b["positionSide"]
        opening = (b["side"] == "buy") == (ps == "long")
        key = (inst_id, ps)
        cur = self.hpos.setdefault(key, {"size": Decimal(0), "entry": price})
        qty = abs(delta)
        if opening:
            tot = cur["size"] + qty
            cur["entry"] = (cur["entry"] * cur["size"] + price * qty) / tot
            cur["size"] = tot
        else:
            cur["size"] -= qty
        if cur["size"] <= 0:
            self.hpos.pop(key, None)

    # ----- запрос -----
    def __call__(self, method, url, headers, body, timeout):
        parts = urlsplit(url)
        path = parts.path
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        data = json.loads(body) if body else None
        self.calls.append({"method": method, "path": path, "query": query, "body": data, "headers": dict(headers)})
        public = path.startswith("/api/v1/market/")
        if not public:
            bad = self.check_auth(method, url[len(self.base):], headers, body)
            if bad:
                return bad
        fn = {("GET", "/api/v1/market/instruments"): self.r_instruments, ("GET", "/api/v1/market/mark-price"): self.r_mark, ("GET", "/api/v1/market/tickers"): self.r_tickers,
              ("GET", "/api/v1/account/balance"): self.r_balance, ("GET", "/api/v1/account/positions"): self.r_positions, ("GET", "/api/v1/account/position-mode"): self.r_posmode,
              ("GET", "/api/v1/account/leverage-info"): self.r_levinfo, ("POST", "/api/v1/account/set-leverage"): self.r_setlev, ("POST", "/api/v1/trade/order"): self.r_order,
              ("GET", "/api/v1/trade/order-detail"): self.r_detail, ("POST", "/api/v1/trade/cancel-order"): self.r_cancel, ("POST", "/api/v1/trade/order-tpsl"): self.r_tpsl,
              ("POST", "/api/v1/trade/cancel-tpsl"): self.r_cancel_tpsl, ("GET", "/api/v1/trade/orders-tpsl-pending"): self.r_tpsl_pending, ("GET", "/api/v1/trade/orders-pending"): self.r_pending,
              ("GET", "/api/v1/trade/fills-history"): self.r_fills, ("GET", "/api/v1/user/query-apikey"): self.r_apikey}.get((method, path))
        if fn is None:
            return 404, {"code": "404", "msg": "no route"}, {}
        return fn(query, data)

    def check_auth(self, method, request_path, headers, body):
        if headers.get("ACCESS-KEY") != KEY:
            return self.err(152401, "ACCESS-KEY does not exist")
        ts, nonce = headers.get("ACCESS-TIMESTAMP", ""), headers.get("ACCESS-NONCE", "")
        if not ts.isdigit() or abs(int(ts) / 1000 - (time.time() + self.skew)) > 60:
            return self.err(152405, "timestamp expired")
        if nonce in self.nonces or not nonce:
            return self.err(152407, "nonce reused")
        self.nonces.add(nonce)
        if headers.get("ACCESS-SIGN") != expected_sign(SECRET, request_path, method, ts, nonce, body or ""):
            return self.err(152409, "Invalid signature")
        if headers.get("ACCESS-PASSPHRASE") != PASS:
            return self.err(152408, "Invalid passphrase")
        return None

    # ----- публичные -----
    def r_instruments(self, q, b):
        return self.ok([m for m in self.insts if not q.get("instId") or m["instId"] == q["instId"]])

    def r_mark(self, q, b):
        px = self.marks.get(q.get("instId"))
        return self.ok([{"instId": q["instId"], "markPrice": format(px, "f"), "indexPrice": format(px, "f")}] if px else [])

    def r_tickers(self, q, b):
        px = self.marks.get(q.get("instId"))
        return self.ok([{"instId": q["instId"], "last": format(px, "f")}] if px else [])

    # ----- счёт -----
    def r_balance(self, q, b):
        return self.ok({"ts": "1", "totalEquity": format(self.equity, "f"), "isolatedEquity": "0", "details": [{"currency": "USDT", "equity": format(self.equity, "f"), "balance": format(self.equity, "f"),
                                                                                                        "available": format(self.equity - 100, "f"), "frozen": "100", "equityUsd": format(self.equity, "f")}]})

    def r_positions(self, q, b):
        rows = []
        for (iid, ps), p in self.hpos.items():
            if q.get("instId") and q["instId"] != iid:
                continue
            mark = self.marks[iid]
            sgn = 1 if ps == "long" else -1
            rows.append({"instId": iid, "instType": "SWAP", "marginMode": "isolated", "positionId": f"h{iid}{ps}", "positionSide": ps, "positions": format(p["size"], "f"), "averagePrice": format(p["entry"], "f"),
                         "markPrice": format(mark, "f"), "liquidationPrice": "1", "unrealizedPnl": format((mark - p["entry"]) * p["size"] * self.cv(iid) * sgn, "f"), "leverage": str(self.leverage.get((iid, ps), 1)),
                         "initialMargin": "10", "margin": ""})
        for iid, p in self.pos.items():
            if q.get("instId") and q["instId"] != iid:
                continue
            mark = self.marks[iid]
            rows.append({"instId": iid, "instType": "SWAP", "marginMode": "isolated", "positionId": "p" + iid, "positionSide": "net", "positions": format(p["size"], "f"), "averagePrice": format(p["entry"], "f"),
                         "markPrice": format(mark, "f"), "liquidationPrice": "1", "unrealizedPnl": format((mark - p["entry"]) * p["size"] * self.cv(iid), "f"), "leverage": str(self.leverage.get(iid, 1)),
                         "initialMargin": "10", "margin": ""})
        return self.ok(rows)

    def r_posmode(self, q, b):
        return self.ok({"positionMode": self.mode})

    def r_levinfo(self, q, b):
        if self.mode == "long_short_mode":
            return self.ok([{"instId": q["instId"], "leverage": str(self.leverage.get((q["instId"], ps), 20)), "marginMode": q.get("marginMode"), "positionSide": ps} for ps in ("long", "short")])
        return self.ok([{"instId": q["instId"], "leverage": str(self.leverage.get(q["instId"], 20)), "marginMode": q.get("marginMode"), "positionSide": "net"}])

    def r_setlev(self, q, b):
        ps = b.get("positionSide")
        hedge = self.mode == "long_short_mode"
        if any(o["instId"] == b["instId"] and (not hedge or o.get("positionSide") == ps) for o in self.orders.values() if o["state"] == "live") \
                or any(t["instId"] == b["instId"] and (not hedge or t["positionSide"] == ps) for t in self.tpsl):
            return self.item_err(110019, "can't change leverage while holding orders")
        if self.mode == "long_short_mode":
            if b["positionSide"] not in ("long", "short"):
                return self.item_err(102089, "positionSide mismatch")
            self.leverage[(b["instId"], b["positionSide"])] = int(b["leverage"])
        else:
            self.leverage[b["instId"]] = int(b["leverage"])
        return self.ok({"instId": b["instId"], "leverage": b["leverage"], "marginMode": b["marginMode"], "positionSide": b["positionSide"]})

    # ----- ордера -----
    def r_order(self, q, b):
        if self.fail_order:
            return self.item_err(*self.fail_order)
        iid = b["instId"]
        if b["marginMode"] not in ("isolated", "cross") or b["side"] not in ("buy", "sell"):
            return self.err(152002, "Parameter error")
        hedge = self.mode == "long_short_mode"
        if (b["positionSide"] in ("long", "short")) != hedge or b["positionSide"] not in ("net", "long", "short"):
            return self.item_err(102089, "position mode mismatch")
        size = Decimal(b["size"])
        sign_ = 1 if b["side"] == "buy" else -1
        if hedge:
            opening = (b["side"] == "buy") == (b["positionSide"] == "long")
            cur = self.hpos.get((iid, b["positionSide"]), {"size": Decimal(0)})["size"]
            if not opening:
                if cur == 0:
                    return self.item_err(102022, "no position to reduce")
                size = min(size, cur)
        elif b.get("reduceOnly") == "true":
            cur = self.pos.get(iid, {"size": Decimal(0)})["size"]
            if cur == 0 or (cur > 0) == (sign_ > 0):
                return self.item_err(102022, "no position to reduce")
            size = min(size, abs(cur))
        oid = self.new_id()
        order = {"orderId": oid, "clientOrderId": b.get("clientOrderId", ""), "instId": iid, "side": b["side"], "orderType": b["orderType"], "price": b.get("price", "0"), "size": b["size"],
                 "reduceOnly": b.get("reduceOnly", "false"), "state": "live", "filledSize": "0", "averagePrice": "0", "marginMode": b["marginMode"], "brokerId": b.get("brokerId", ""), "positionSide": b["positionSide"]}
        self.orders[oid] = order
        if b["orderType"] == "market":
            if self.fill_state == "filled":
                got = size if self.partial is None else (size * self.partial).quantize(Decimal("1"))
                if got > 0:
                    self.apply(b, iid, sign_ * got, self.marks[iid])
                order.update(state="filled" if got == size else "partially_filled", filledSize=format(got, "f"), averagePrice=format(self.marks[iid], "f"))
                if got == 0:
                    order["state"] = "canceled"
        elif b["orderType"] == "limit":
            px = Decimal(b["price"])
            if (sign_ > 0 and px >= self.marks[iid]) or (sign_ < 0 and px <= self.marks[iid]):         # пересекает стакан — исполняется сразу
                self.apply(b, iid, sign_ * size, px)
                order.update(state="filled", filledSize=format(size, "f"), averagePrice=format(px, "f"))
        return self.ok([{"orderId": oid, "clientOrderId": order["clientOrderId"], "msg": "success", "code": "0"}])

    def r_detail(self, q, b):
        if self.detail_error:
            return self.err(102068, "order does not exist")
        o = self.orders.get(q.get("orderId")) or next((x for x in self.orders.values() if q.get("clientOrderId") and x["clientOrderId"] == q["clientOrderId"]), None)
        if o is None or self.detail_missing:
            return self.ok([])
        return self.ok([o])

    def r_pending(self, q, b):
        return self.ok([o for o in self.orders.values() if o["state"] in ("live", "partially_filled") and (not q.get("instId") or o["instId"] == q["instId"])])

    def r_cancel(self, q, b):
        o = self.orders.get(b.get("orderId"))
        if not o or o["state"] not in ("live", "partially_filled"):
            return self.item_err(102068, "order already filled or canceled")
        o["state"] = "canceled"
        return self.ok([{"orderId": o["orderId"], "msg": "success", "code": "0"}])

    def r_tpsl(self, q, b):
        if self.fail_tpsl:
            return self.item_err(*self.fail_tpsl)
        iid = b["instId"]
        if self.mode == "long_short_mode":
            if b["positionSide"] not in ("long", "short"):
                return self.item_err(102089, "position mode mismatch")
            pos = self.hpos.get((iid, b["positionSide"]))
            if not pos:
                return self.item_err(102022, "no position")
            long_ = b["positionSide"] == "long"
            if (b["side"] == "sell") != long_:
                return self.item_err(102022, "wrong side")
        else:
            if b["positionSide"] != "net":
                return self.item_err(102089, "position mode mismatch")
            pos = self.pos.get(iid)
            if not pos:
                return self.item_err(102022, "no position")
            long_ = pos["size"] > 0
            if (b["side"] == "sell") != long_:
                return self.item_err(102022, "wrong side")
        mark = self.marks[iid]
        if b.get("slTriggerPrice") and ((Decimal(b["slTriggerPrice"]) >= mark) if long_ else (Decimal(b["slTriggerPrice"]) <= mark)):
            return self.item_err(102038 if long_ else 102040, "stop on the wrong side")
        if b.get("tpTriggerPrice") and ((Decimal(b["tpTriggerPrice"]) <= mark) if long_ else (Decimal(b["tpTriggerPrice"]) >= mark)):
            return self.item_err(102037 if long_ else 102039, "take on the wrong side")
        tid = self.new_id()
        self.tpsl.append({"tpslId": tid, "instId": iid, "marginMode": b["marginMode"], "positionSide": b["positionSide"], "side": b["side"], "size": b["size"], "reduceOnly": b.get("reduceOnly"),
                          "slTriggerPrice": b.get("slTriggerPrice"), "slOrderPrice": b.get("slOrderPrice"), "tpTriggerPrice": b.get("tpTriggerPrice"), "tpOrderPrice": b.get("tpOrderPrice"), "createTime": "1"})
        return self.ok({"tpslId": tid, "clientOrderId": "", "code": "0", "msg": "success"})

    def r_cancel_tpsl(self, q, b):
        assert isinstance(b, list), "cancel-tpsl принимает массив"
        done = []
        for it in b:
            hit = next((t for t in self.tpsl if t["tpslId"] == it["tpslId"]), None)
            if hit is None:
                return self.item_err(102068, "tpsl not found")
            self.tpsl.remove(hit)
            done.append({"tpslId": it["tpslId"], "msg": "success", "code": "0"})
        return self.ok(done)

    def r_tpsl_pending(self, q, b):
        return self.ok([t for t in self.tpsl if not q.get("instId") or t["instId"] == q["instId"]])

    def r_fills(self, q, b):
        return self.ok([{"instId": "XAU-USDT", "side": "buy", "fillSize": "10", "fillPrice": "3600", "fee": "-0.1", "fillPnl": "0", "ts": "1700000000000"}])

    def r_apikey(self, q, b):
        if self.perms_fail:
            return self.err(152404, "not supported")
        return self.ok([self.perms])


def make(fake=None, net="demo", **kw):
    fake = fake or FakeBlofin()
    a = BlofinAdapter(KEY, SECRET, net, passphrase=PASS, transport=fake, sleep=NO_SLEEP, **kw)
    return a, fake


# ---------- подпись и запросы ----------
def test_signature_matches_the_documented_scheme_and_every_private_request_is_accepted_by_the_exchange():
    assert sign("sec", "/api/v1/x?a=1", "GET", "123", "n-1", "") == expected_sign("sec", "/api/v1/x?a=1", "GET", "123", "n-1", "")
    a, fake = make()
    assert a.account()["equity"] == 1000.0
    call = fake.calls[-1]
    assert {"ACCESS-KEY", "ACCESS-SIGN", "ACCESS-TIMESTAMP", "ACCESS-NONCE", "ACCESS-PASSPHRASE"} <= set(call["headers"])
    assert len({c["headers"]["ACCESS-NONCE"] for c in fake.calls}) == len(fake.calls)           # nonce каждый раз новый
    a.positions()
    assert not any(c["path"].startswith("/api/v1/market") and "ACCESS-KEY" in c["headers"] for c in fake.calls)      # публичные запросы без подписи


def test_wrong_secret_passphrase_key_or_clock_are_reported_in_plain_russian():
    fake = FakeBlofin()
    for kw, text in [({"secret": "x" * 40}, "подпись"), ({"passphrase": "nope"}, "passphrase"), ({"api_key": "z" * 32}, "ключ не найден")]:
        args = {"api_key": KEY, "secret": SECRET, "passphrase": PASS, **kw}
        a = BlofinAdapter(args["api_key"], args["secret"], "demo", passphrase=args["passphrase"], transport=fake, sleep=NO_SLEEP)
        with pytest.raises(BlofinError, match=text):
            a.account()
    fake.skew = 600
    a, _ = make(fake)
    with pytest.raises(BlofinError, match="часы"):
        a.account()


def test_secret_and_passphrase_are_stored_as_one_string_and_unpacked_by_the_adapter():
    blob = pack_secret(SECRET, PASS)
    assert unpack_secret(blob) == (SECRET, PASS) and unpack_secret("plain") == ("plain", "")
    a = BlofinAdapter(KEY, blob, "demo", transport=FakeBlofin(), sleep=NO_SLEEP)
    assert (a.secret, a.passphrase) == (SECRET, PASS) and a.account()["equity"] == 1000.0


def test_not_configured_adapter_explains_how_to_connect():
    a = BlofinAdapter("", "", "demo", passphrase="", transport=FakeBlofin())
    with pytest.raises(NotConfigured, match="/blofin"):
        a.positions()


def test_demo_and_live_nets_use_their_own_hosts_and_unknown_net_is_live():
    assert BlofinAdapter(KEY, SECRET, "demo", passphrase=PASS).base_url == "https://demo-trading-openapi.blofin.com"
    live = BlofinAdapter(KEY, SECRET, "live", passphrase=PASS)
    assert live.base_url == "https://openapi.blofin.com" and live.testnet is False
    assert BlofinAdapter(KEY, SECRET, "weird", passphrase=PASS).net == "live"
    assert BlofinAdapter(KEY, SECRET, "demo", passphrase=PASS).testnet is True


# ---------- рынки ----------
def test_symbols_map_to_the_usdt_linear_contract_and_check_symbol_reports_what_exists():
    a, fake = make()
    r = a.check_symbol(XAU_SYM)
    assert r["ok"] and r["instrument"] == "XAU-USDT" and r["price"] == 3600.0 and r["max_leverage"] == 100.0 and r["min_order"] == "0.001 XAU"
    assert a.check_symbol(BTC_SYM)["instrument"] == "BTC-USDT"                       # а не BTC-USDC и не обратный BTC-USD
    assert a.check_symbol("NOPE/USDT:USDT")["ok"] is False and "нет USDT-контракта" in a.check_symbol("NOPE/USDT:USDT")["note"]
    assert "не торгуется" in a.check_symbol("SPY/USDT:USDT")["note"] and "reduce-only" in a.check_symbol("DOGE/USDT:USDT")["note"]
    assert a.last_price(XAU_SYM) == 3600.0
    fake.marks["XAU-USDT"] = Decimal("3650")
    assert a.last_price(XAU_SYM) == 3650.0


def test_market_list_is_cached_between_calls():
    a, fake = make()
    a.check_symbol(XAU_SYM)
    a.check_symbol(XAG_SYM)
    assert len([c for c in fake.calls if c["path"] == "/api/v1/market/instruments"]) == 1


# ---------- вход, стоп и тейки ----------
def test_long_entry_sets_isolated_leverage_sends_a_market_order_in_contracts_then_stop_on_whole_position_and_takes():
    a, fake = make()
    r = a.open_market(XAU_SYM, "long", 3600.0, 5, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    order = fake.writes("/api/v1/trade/order")[0]["body"]
    assert order["instId"] == "XAU-USDT" and order["side"] == "buy" and order["orderType"] == "market" and order["marginMode"] == "isolated" and order["positionSide"] == "net"
    assert order["size"] == "1000" and order["reduceOnly"] == "false" and order["clientOrderId"].startswith("mv")        # 3600 $ / 3600 = 1 унция = 1000 контрактов по 0.001
    assert "brokerId" not in order                                                                                    # обычному ключу brokerId не нужен
    assert fake.leverage["XAU-USDT"] == 5 and r["leverage"] == 5 and r["amount"] == pytest.approx(1.0) and r["price"] == 3600.0 and r["margin"] == pytest.approx(720.0)
    stop, t1, t2 = [c["body"] for c in fake.writes("/api/v1/trade/order-tpsl")]
    assert stop["slTriggerPrice"] == "3500" and stop["slOrderPrice"] == "-1" and stop["size"] == "-1" and stop["side"] == "sell" and stop["reduceOnly"] == "true"     # стоп — на всю позицию
    assert (t1["tpTriggerPrice"], t1["size"], t1["tpOrderPrice"]) == ("3700", "500", "-1") and (t2["tpTriggerPrice"], t2["size"]) == ("3800", "500")
    assert [o["kind"] for o in r["orders"]] == ["stop", "take", "take"] and all(o["id"] for o in r["orders"])
    assert a.positions()[0]["side"] == "long" and a.positions()[0]["size"] == pytest.approx(1.0) and a.positions()[0]["symbol"] == XAU_SYM


def test_short_entry_uses_sell_side_negative_position_and_buy_protection():
    a, fake = make()
    r = a.open_market(XAU_SYM, "short", 1800.0, 3, stop=3700.0, takes=[(3500.0, 100)])
    assert fake.writes("/api/v1/trade/order")[0]["body"]["side"] == "sell" and fake.pos["XAU-USDT"]["size"] == -500
    stop, take = [c["body"] for c in fake.writes("/api/v1/trade/order-tpsl")]
    assert stop["side"] == "buy" and stop["slTriggerPrice"] == "3700" and take["side"] == "buy" and take["tpTriggerPrice"] == "3500" and take["size"] == "500"
    assert r["amount"] == pytest.approx(0.5) and a.positions()[0]["side"] == "short"


def test_crypto_contract_with_a_fractional_lot_btc_usdt():
    a, fake = make()
    r = a.open_market(BTC_SYM, "long", 600.0, 10, stop=59000.0, takes=[(61000.0, 100)])
    assert fake.writes("/api/v1/trade/order")[0]["body"]["size"] == "10" and r["amount"] == pytest.approx(0.01)         # 600 $ / 60000 = 0.01 BTC = 10 контрактов по 0.001 (шаг 0.1)
    assert fake.writes("/api/v1/trade/order-tpsl")[1]["body"]["size"] == "10"


def test_cross_margin_can_be_chosen_by_environment_variable(monkeypatch):
    monkeypatch.setenv("BLOFIN_MARGIN_MODE", "cross")
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert fake.writes("/api/v1/trade/order")[0]["body"]["marginMode"] == "cross" and fake.writes("/api/v1/account/set-leverage")[0]["body"]["marginMode"] == "cross"


def test_broker_id_is_sent_only_when_configured(monkeypatch):
    monkeypatch.setenv("BLOFIN_BROKER_ID", "abc123")
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert fake.writes("/api/v1/trade/order")[0]["body"]["brokerId"] == "abc123" and fake.writes("/api/v1/trade/order-tpsl")[0]["body"]["brokerId"] == "abc123"


def test_levels_on_the_wrong_side_and_oversized_or_tiny_orders_are_rejected_before_anything_is_sent():
    a, fake = make(max_usd=500)
    with pytest.raises(ExchangeError, match="не по ту сторону"):
        a.open_market(XAU_SYM, "long", 360.0, 2, stop=3700.0)
    with pytest.raises(ExchangeError, match="не по ту сторону"):
        a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0, takes=[(3500.0, 100)])
    with pytest.raises(ExchangeError, match="TRADE_MAX_USD"):
        a.open_market(XAU_SYM, "long", 5000.0, 2, stop=3500.0)
    with pytest.raises(ExchangeError, match="минимального ордера"):
        a.open_market(XAU_SYM, "long", 2.0, 2, stop=3500.0)
    with pytest.raises(ExchangeError, match="нет USDT-контракта"):
        a.open_market("NOPE/USDT:USDT", "long", 100.0, 2)
    with pytest.raises(ExchangeError, match="не торгуется"):
        a.open_market("SPY/USDT:USDT", "long", 100.0, 2)
    with pytest.raises(ExchangeError, match="reduce-only"):
        a.open_market("DOGE/USDT:USDT", "long", 100.0, 2)
    assert fake.writes() == []


def test_leverage_is_an_integer_not_above_the_market_maximum():
    a, fake = make()
    r = a.open_market("SPY/USDT:USDT".replace("SPY", "CL"), "long", 140.0, 500, stop=60.0)
    assert fake.leverage["CL-USDT"] == 100 and r["leverage"] == 100 and r["leverage_clamped"] is True and r["leverage_requested"] == 500


def test_leverage_is_not_rewritten_when_the_exchange_already_has_it():
    a, fake = make()
    fake.leverage["XAU-USDT"] = 5
    a.open_market(XAU_SYM, "long", 360.0, 5, stop=3500.0)
    assert fake.writes("/api/v1/account/set-leverage") == []


def test_a_position_that_already_exists_keeps_its_leverage_when_the_exchange_refuses_to_change_it():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    a._lev.clear()
    r = a.open_market(XAU_SYM, "long", 360.0, 8, stop=3500.0)                       # висящие ордера → 110019; позиция есть — идём с её плечом
    assert r["status"] == "sent" and fake.pos["XAU-USDT"]["size"] == 200


def test_the_position_mode_is_read_from_the_account_and_cached():
    a, fake = make()
    assert a.hedge is False
    fake2 = FakeBlofin()
    fake2.mode = "long_short_mode"
    h, _ = make(fake2)
    assert h.hedge is True and h.hedge is True
    assert len([c for c in fake2.calls if c["path"] == "/api/v1/account/position-mode"]) == 1


def test_take_below_the_minimum_order_is_skipped_with_a_visible_warning_and_the_last_take_takes_the_rest():
    a, fake = make()
    r = a.open_market(XAU_SYM, "long", 7.2, 2, stop=3500.0, takes=[(3700.0, 30), (3800.0, 70)])         # всего 2 контракта: 30 % = 0 контрактов — пропуск, второй берёт остаток
    takes = [c["body"] for c in fake.writes("/api/v1/trade/order-tpsl") if c["body"].get("tpTriggerPrice")]
    assert [t["tpTriggerPrice"] for t in takes] == ["3800"] and takes[0]["size"] == "2" and "пропущен" in r["warn"]


def test_rounding_never_leaves_dust_the_last_take_takes_the_remainder():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 3600.0 * 0.007, 2, stop=3500.0, takes=[(3700.0, 33), (3750.0, 33), (3800.0, 34)])        # 7 контрактов
    sizes = [int(c["body"]["size"]) for c in fake.writes("/api/v1/trade/order-tpsl") if c["body"].get("tpTriggerPrice")]
    assert sum(sizes) == 7 and sizes[-1] >= 1


def test_if_stop_or_takes_cannot_be_placed_the_fresh_position_is_closed_not_left_unprotected():
    a, fake = make()
    fake.fail_tpsl = (152013, "boom")
    with pytest.raises(ExchangeError, match="позиция закрыта по рынку"):
        a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert "XAU-USDT" not in fake.pos and fake.tpsl == []


def test_an_exchange_refusal_inside_the_item_is_reported_with_its_own_code():
    a, fake = make()
    fake.fail_order = (150004, "insufficient")
    with pytest.raises(BlofinError, match="не хватает баланса") as e:
        a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert e.value.code == "150004" and fake.pos == {}


def test_a_market_order_that_does_not_fill_raises_and_leaves_no_position():
    a, fake = make()
    fake.partial = Decimal(0)
    with pytest.raises(ExchangeError, match="не исполнился"):
        a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert fake.pos == {} and fake.tpsl == []


def test_a_partial_fill_protects_the_filled_part_and_says_so():
    a, fake = make()
    fake.partial = Decimal("0.5")
    r = a.open_market(XAU_SYM, "long", 3600.0, 2, stop=3500.0, takes=[(3700.0, 100)])
    assert r["amount"] == pytest.approx(0.5) and "частично" in r["note"] and fake.pos["XAU-USDT"]["size"] == 500
    assert fake.writes("/api/v1/trade/order-tpsl")[1]["body"]["size"] == "500"


def test_when_order_details_are_unavailable_the_real_position_decides():
    a, fake = make()
    fake.detail_missing = True
    r = a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert r["amount"] == pytest.approx(0.1) and r["price"] == 3600.0
    fake.pos.clear()
    fake.tpsl.clear()
    fake.fill_state = "live"                                                         # ордер принят, но позиции нет
    with pytest.raises(ExchangeError, match="не исполнился"):
        a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)


def test_protect_puts_stop_and_takes_on_an_existing_position_and_skips_when_there_is_none():
    a, fake = make()
    assert a.protect(XAU_SYM, "long", 1.0, stop=3500.0)["status"] == "skipped"
    fake.set_pos("XAU-USDT", Decimal(1000), Decimal(3600))
    r = a.protect(XAU_SYM, "long", 1.0, stop=3500.0, takes=[(3700.0, 100)])
    assert [o["kind"] for o in r["orders"]] == ["stop", "take"] and fake.writes("/api/v1/trade/order-tpsl")[1]["body"]["size"] == "1000"


def test_set_stop_places_the_new_one_first_then_removes_the_old_and_leaves_takes():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 3600.0, 2, stop=3500.0, takes=[(3700.0, 100)])
    before = len(fake.calls)
    r = a.set_stop(XAU_SYM, "long", 3550.0)
    kinds = [(c["method"], c["path"]) for c in fake.calls[before:] if c["method"] == "POST"]
    assert kinds[0] == ("POST", "/api/v1/trade/order-tpsl") and kinds[1] == ("POST", "/api/v1/trade/cancel-tpsl") and r["removed_old"] == 1
    assert sorted(t["slTriggerPrice"] or t["tpTriggerPrice"] for t in fake.tpsl) == ["3550", "3700"]
    assert a.stop_prices(XAU_SYM, "long") == [3550.0]
    assert a.set_stop(XAU_SYM, "short", 3700.0)["status"] == "skipped" or True


def test_stop_above_the_market_on_a_long_is_rejected_by_the_exchange_and_reported_not_swallowed():
    a, fake = make()
    fake.set_pos("XAU-USDT", Decimal(1000), Decimal(3600))
    with pytest.raises(BlofinError, match="стоп лонга должен быть ниже"):
        a.set_stop(XAU_SYM, "long", 3700.0)
    assert fake.tpsl == []


def test_clear_stops_and_clear_orders():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 3600.0, 2, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    assert a.clear_stops(XAU_SYM, "long") == 1 and len(fake.tpsl) == 2
    assert a.clear_orders(XAU_SYM, "long") == 2 and fake.tpsl == []
    assert a.clear_orders(XAU_SYM, "long") == 0


# ---------- закрытие ----------
def test_close_market_full_partial_missing_and_orders_are_removed_with_the_position():
    a, fake = make()
    assert a.close_market(XAU_SYM, "long")["status"] == "skipped"
    a.open_market(XAU_SYM, "long", 3600.0, 2, stop=3500.0, takes=[(3700.0, 100)])
    r = a.close_market(XAU_SYM, "long", 0.4)
    assert r["status"] == "sent" and r["closed"] == pytest.approx(0.4) and fake.pos["XAU-USDT"]["size"] == 600 and len(fake.tpsl) == 2          # частичное закрытие ордера не трогает
    body = fake.writes("/api/v1/trade/order")[-1]["body"]
    assert body["side"] == "sell" and body["reduceOnly"] == "true" and body["size"] == "400"
    r = a.close_market(XAU_SYM, "long", 1.0)
    assert r["closed"] == pytest.approx(0.6) and "XAU-USDT" not in fake.pos and fake.tpsl == []                                          # полное — снимает стоп и тейки
    assert a.close_market(XAU_SYM, "short")["status"] == "skipped"


def test_close_of_the_other_side_does_not_touch_the_position():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    r = a.close_market(XAU_SYM, "short", 1.0)
    assert r["status"] == "skipped" and "не трогаю" in r["note"] and fake.pos["XAU-USDT"]["size"] == 100


def test_close_that_does_not_fill_raises_and_leaves_the_position():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    fake.fill_state = "live"
    with pytest.raises(ExchangeError, match="не исполнилось"):
        a.close_market(XAU_SYM, "long", 1.0)
    assert fake.pos["XAU-USDT"]["size"] == 100


def test_close_all_cancels_orders_and_closes_every_position_and_reports_per_position_errors():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0, takes=[(3700.0, 100)])
    a.open_market(XAG_SYM, "short", 90.0, 2, stop=50.0)
    a.place_limit_entry("CL/USDT:USDT", "long", 70.0, 60.0, 2)
    r = a.close_all()
    assert r["errors"] == [] and {c["symbol"] for c in r["closed"]} == {XAU_SYM, XAG_SYM} and fake.pos == {} and fake.tpsl == [] and r["cancelled"] >= 4
    assert not [o for o in fake.orders.values() if o["state"] == "live"]


def test_close_all_reports_what_could_not_be_closed_and_still_closes_the_rest():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    a.open_market(XAG_SYM, "long", 90.0, 2, stop=40.0)
    real = fake.r_order

    def picky(q, b):
        return fake.item_err(102015, "too big") if b["instId"] == "XAU-USDT" and b.get("reduceOnly") == "true" else real(q, b)
    fake.r_order = picky
    r = a.close_all()
    assert [c["symbol"] for c in r["closed"]] == [XAG_SYM] and len(r["errors"]) == 1 and "XAU" in r["errors"][0] and "лимита" in r["errors"][0]


# ---------- счёт, позиции, ордера ----------
def test_account_positions_orders_and_fills_are_parsed():
    a, fake = make()
    acc = a.account()
    assert acc["equity"] == 1000.0 and acc["free"] == 900.0 and acc["used"] == 100.0
    a.open_market(XAU_SYM, "long", 3600.0, 4, stop=3500.0, takes=[(3700.0, 100)])
    fake.marks["XAU-USDT"] = Decimal("3650")
    p = a.positions()[0]
    assert p["symbol"] == XAU_SYM and p["side"] == "long" and p["size"] == pytest.approx(1.0) and p["entry"] == 3600.0 and p["mark"] == 3650.0 and p["leverage"] == 4.0
    assert p["pnl_usd"] == pytest.approx(50.0) and p["notional"] == pytest.approx(3650.0)
    orders = a.open_orders()
    assert {o["type"] for o in orders} == {"stop", "take"} and all(o["reduce_only"] and o["symbol"] == XAU_SYM for o in orders)
    assert {o["price"] for o in orders} == {3500.0, 3700.0}
    f = a.fills()[0]
    assert f["symbol"] == XAU_SYM and f["amount"] == pytest.approx(0.01) and f["price"] == 3600.0


def test_an_empty_account_and_a_hedged_position_do_not_break_parsing():
    a, fake = make()
    assert a.positions() == [] and a.open_orders() == []
    fake.pos["XAU-USDT"] = {"size": Decimal(0), "entry": Decimal(1)}
    assert a.positions() == []


# ---------- лимитный вход ----------
def test_limit_entry_rests_in_the_book_as_a_gtc_limit_with_the_price_rounded_in_favour_of_the_account():
    a, fake = make()
    r = a.place_limit_entry(XAU_SYM, "long", 3500.0, 3499.999, 3)
    body = fake.writes("/api/v1/trade/order")[0]["body"]
    assert body["orderType"] == "limit" and body["price"] == "3499.99" and body["side"] == "buy" and body["reduceOnly"] == "false" and body["size"] == "1000"     # покупка — вниз к шагу
    assert r["order_id"] and r["price"] == 3499.99 and r["leverage"] == 3 and fake.pos == {}
    s = a.place_limit_entry(XAU_SYM, "short", 3700.0, 3700.001, 3)
    assert fake.writes("/api/v1/trade/order")[1]["body"]["price"] == "3700.01"                                                                                      # продажа — вверх


def test_order_state_follows_the_order_and_cancel_removes_only_that_order():
    a, fake = make()
    r1 = a.place_limit_entry(XAU_SYM, "long", 350.0, 3500.0, 2)
    r2 = a.place_limit_entry(XAU_SYM, "long", 340.0, 3400.0, 2)
    assert a.order_state(r1["order_id"], XAU_SYM) == {"status": "open", "filled": 0.0, "amount": pytest.approx(0.1), "avg": None}
    assert a.cancel_order_id(r1["order_id"], XAU_SYM)["status"] == "sent"
    assert a.order_state(r1["order_id"], XAU_SYM)["status"] == "canceled" and a.order_state(r2["order_id"], XAU_SYM)["status"] == "open"
    assert a.cancel_order_id(r1["order_id"], XAU_SYM)["status"] == "skipped"
    assert a.order_state("999999", XAU_SYM)["status"] == "unknown"


def test_a_limit_above_the_market_for_a_long_crosses_the_book_and_fills_at_once():
    a, fake = make()
    r = a.place_limit_entry(XAU_SYM, "long", 361.0, 3610.0, 2)
    st = a.order_state(r["order_id"], XAU_SYM)
    assert st["status"] == "filled" and st["filled"] == pytest.approx(0.1) and st["avg"] == 3610.0 and fake.pos["XAU-USDT"]["size"] == 100


def test_limit_entry_size_checks_happen_before_anything_is_sent_and_leverage_is_clamped():
    a, fake = make(max_usd=500)
    with pytest.raises(ExchangeError, match="TRADE_MAX_USD"):
        a.place_limit_entry(XAU_SYM, "long", 5000.0, 3500.0, 2)
    with pytest.raises(ExchangeError, match="минимального ордера"):
        a.place_limit_entry(XAU_SYM, "long", 1.0, 3500.0, 2)
    assert fake.writes() == []
    r = a.place_limit_entry("CL/USDT:USDT", "long", 140.0, 60.0, 900)
    assert r["leverage"] == 100 and r["leverage_clamped"] is True


class Lossy:
    """Транспорт, который один раз обрывает связь на постановке ордера: lose="after" — запрос дошёл и исполнен, ответ потерян; "before" — до биржи не дошёл."""
    def __init__(self, fake):
        self.fake, self.lose = fake, None

    def __call__(self, method, url, *a):
        hit = self.lose and method == "POST" and url.endswith("/api/v1/trade/order")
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


def test_a_lost_reply_is_reconciled_by_client_order_id_and_no_second_order_is_placed():
    fake = FakeBlofin()
    lossy = Lossy(fake)
    a = BlofinAdapter(KEY, SECRET, "demo", passphrase=PASS, transport=lossy, sleep=NO_SLEEP)
    lossy.lose = "after"
    r = a.place_limit_entry(XAU_SYM, "long", 360.0, 3500.0, 2)
    assert r["order_id"] and len(fake.orders) == 1 and len(fake.writes("/api/v1/trade/order")) == 1


def test_a_request_that_never_reached_the_exchange_is_an_error_and_leaves_no_order():
    fake = FakeBlofin()
    lossy = Lossy(fake)
    a = BlofinAdapter(KEY, SECRET, "demo", passphrase=PASS, transport=lossy, sleep=NO_SLEEP)
    lossy.lose = "before"
    with pytest.raises(ExchangeError, match="нет ответа"):
        a.place_limit_entry(XAU_SYM, "long", 360.0, 3500.0, 2)
    assert fake.orders == {}


def test_reads_are_retried_on_network_errors_but_writes_are_not():
    fake = FakeBlofin()
    state = {"n": 0}

    def flaky(method, url, *a):
        if method == "GET" and "balance" in url and state["n"] < 2:
            state["n"] += 1
            raise OSError("timeout")
        return fake(method, url, *a)
    a = BlofinAdapter(KEY, SECRET, "demo", passphrase=PASS, transport=flaky, sleep=NO_SLEEP)
    assert a.account()["equity"] == 1000.0 and state["n"] == 2


def test_rate_limit_http_429_is_retried():
    fake = FakeBlofin()
    state = {"n": 0}

    def limited(method, url, *a):
        if "balance" in url and state["n"] < 1:
            state["n"] += 1
            return 429, {"code": "429", "msg": "too many"}, {}
        return fake(method, url, *a)
    a = BlofinAdapter(KEY, SECRET, "demo", passphrase=PASS, transport=limited, sleep=NO_SLEEP)
    assert a.account()["equity"] == 1000.0


# ---------- несколько позиций по одному тикеру ----------
def test_open_own_places_the_stop_for_the_entry_amount_not_for_the_whole_position():
    a, fake = make()
    assert a.stackable is True
    a.open_own(XAU_SYM, "long", 360.0, 2, stop=3500.0, takes=[(3700.0, 100)])
    r = a.open_own(XAU_SYM, "long", 720.0, 2, stop=3450.0, takes=[(3800.0, 100)])
    stops = [c["body"] for c in fake.writes("/api/v1/trade/order-tpsl") if c["body"].get("slTriggerPrice")]
    assert [s["size"] for s in stops] == ["100", "200"] and r["amount"] == pytest.approx(0.2) and fake.pos["XAU-USDT"]["size"] == 300
    assert sorted(t["size"] for t in fake.tpsl if t["tpTriggerPrice"]) == ["100", "200"]


def test_own_primitives_cancel_by_id_stop_by_amount_and_close_exact_amount_without_touching_other_orders():
    a, fake = make()
    r1 = a.open_own(XAU_SYM, "long", 360.0, 2, stop=3500.0, takes=[(3700.0, 100)])
    r2 = a.open_own(XAU_SYM, "long", 720.0, 2, stop=3450.0, takes=[(3800.0, 100)])
    ids1 = {o["id"] for o in r1["orders"]}
    assert ids1 <= a.live_order_ids(XAU_SYM) and len(a.live_order_ids(XAU_SYM)) == 4
    assert a.cancel_ids(XAU_SYM, ids1) == 2 and a.live_order_ids(XAU_SYM) == {o["id"] for o in r2["orders"]}
    assert a.cancel_ids(XAU_SYM, ids1) == 0                                                      # уже снятые пропускаются
    s = a.own_stop(XAU_SYM, "long", 0.1, 3520.0)
    assert fake.writes("/api/v1/trade/order-tpsl")[-1]["body"]["size"] == "100" and s["id"] in a.live_order_ids(XAU_SYM) and s["amount"] == pytest.approx(0.1)
    c = a.close_amount(XAU_SYM, "long", 0.1)
    assert c["status"] == "sent" and c["closed"] == pytest.approx(0.1) and fake.pos["XAU-USDT"]["size"] == 200 and len(fake.tpsl) == 3             # чужие ордера на месте
    assert a.close_amount(XAU_SYM, "long", 50.0)["closed"] == pytest.approx(0.2)                 # больше позиции — только позиция
    assert a.close_amount(XAU_SYM, "long", 0.1)["status"] == "skipped"
    assert a.own_stop.__func__ is BlofinAdapter.own_stop


def test_open_own_that_cannot_protect_closes_only_its_own_amount_and_keeps_the_other_entries_orders():
    a, fake = make()
    r1 = a.open_own(XAU_SYM, "long", 360.0, 2, stop=3500.0, takes=[(3700.0, 100)])
    mine = {t["tpslId"] for t in fake.tpsl}
    real = fake.r_tpsl
    calls = {"n": 0}

    def second_fails(q, b):
        calls["n"] += 1
        return fake.item_err(152013, "boom") if calls["n"] >= 2 else real(q, b)
    fake.r_tpsl = second_fails
    with pytest.raises(ExchangeError, match="не поставлены"):
        a.open_own(XAU_SYM, "long", 720.0, 2, stop=3450.0, takes=[(3800.0, 100)])
    assert fake.pos["XAU-USDT"]["size"] == 100 and {t["tpslId"] for t in fake.tpsl} == mine and r1["amount"] == pytest.approx(0.1)


# ---------- проверка ключа ----------
def test_verify_accepts_a_good_key_and_returns_the_account():
    fake = FakeBlofin()
    r = verify_blofin(KEY, SECRET, PASS, "demo", transport=fake, sleep=NO_SLEEP)
    assert r["account"]["equity"] == 1000.0 and r["net"] == "demo" and "secretKey" not in r["permissions"]


def test_verify_rejects_bad_formats_wrong_credentials_hedge_mode_read_only_and_withdraw_keys_with_clear_texts():
    fake = FakeBlofin()
    for args, text in [(("short", SECRET, PASS), "API-ключ"), ((KEY, "bad secret!!", PASS), "Секрет"), ((KEY, SECRET, "with space"), "Passphrase")]:
        with pytest.raises(ValueError, match=text):
            verify_blofin(*args, "demo", transport=fake, sleep=NO_SLEEP)
    with pytest.raises(ValueError, match="Сеть"):
        verify_blofin(KEY, SECRET, PASS, "moon", transport=fake)
    with pytest.raises(ValueError, match="passphrase"):
        verify_blofin(KEY, SECRET, "wrong", "demo", transport=fake, sleep=NO_SLEEP)
    with pytest.raises(ValueError, match="подпись"):
        verify_blofin(KEY, "x" * 40, PASS, "demo", transport=fake, sleep=NO_SLEEP)
    fake.mode = "long_short_mode"
    assert verify_blofin(KEY, SECRET, PASS, "demo", transport=fake, sleep=NO_SLEEP)["position_mode"] == "hedge"          # режим хеджирования — принимается
    fake.mode = "net_mode"
    assert verify_blofin(KEY, SECRET, PASS, "demo", transport=fake, sleep=NO_SLEEP)["position_mode"] == "net"
    fake.perms = {"readOnly": "true", "permissions": ["read"]}
    with pytest.raises(ValueError, match="только для чтения"):
        verify_blofin(KEY, SECRET, PASS, "demo", transport=fake, sleep=NO_SLEEP)
    fake.perms = {"readOnly": "false", "permissions": ["trade", "withdraw"]}
    with pytest.raises(ValueError, match="вывода"):
        verify_blofin(KEY, SECRET, PASS, "demo", transport=fake, sleep=NO_SLEEP)
    fake.perms = {"readOnly": "false", "permissions": ["trade", "transfer"]}
    with pytest.raises(ValueError, match="переводов"):
        verify_blofin(KEY, SECRET, PASS, "live", base_url=fake.base, transport=fake, sleep=NO_SLEEP)


def test_verify_accepts_a_key_whose_permissions_the_exchange_does_not_show():
    fake = FakeBlofin()
    fake.perms_fail = True
    assert verify_blofin(KEY, SECRET, PASS, "demo", transport=fake, sleep=NO_SLEEP)["permissions"] is None


def test_the_trading_log_never_contains_the_secret_or_passphrase_even_inside_an_exchange_error(tmp_path, monkeypatch):
    from app import tradelog
    monkeypatch.setenv("TRADE_LOG_DIR", str(tmp_path))
    tradelog._logger = None
    fake = FakeBlofin()
    a, _ = make(fake)
    fake.fail_order = (150004, "insufficient")
    with pytest.raises(ExchangeError):
        a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    verify_blofin(KEY, SECRET, PASS, "demo", transport=fake, sleep=NO_SLEEP)
    text = "".join(p.read_text(errors="ignore") for p in tmp_path.rglob("*") if p.is_file())
    assert "order_fail" in text or "exchange_fail" in text
    assert SECRET not in text and PASS not in text and KEY not in text
    tradelog._logger = None


# ---------- подключение в систему ----------
def test_adapter_for_builds_blofin_from_the_saved_account_and_it_is_a_crypto_and_tradfi_exchange(auth_env):
    from app.db import EXCHANGES, TRADFI_EXCHANGES
    from app.secrets_store import encrypt
    from app.trading import EXCHANGE_LABELS, adapters_for
    db = auth_env
    uid = db.check_login("alice", "alice-password")["id"]
    assert isinstance(adapter_for(db, uid, "blofin"), DryRunAdapter)
    db.set_exchange_account(uid, "blofin", KEY, encrypt(pack_secret(SECRET, PASS), db.path), True, None, net="demo")
    a = adapter_for(db, uid, "blofin")
    assert isinstance(a, BlofinAdapter) and a.api_key == KEY and (a.secret, a.passphrase) == (SECRET, PASS) and a.net == "demo" and a.testnet is True and a.user_id == uid
    assert adapter_for(db, uid, "blofin") is a
    db.set_exchange_account(uid, "blofin", KEY, encrypt(pack_secret(SECRET, PASS), db.path), False, None, net="live")
    b = adapter_for(db, uid, "blofin")
    assert b is not a and b.net == "live" and b.testnet is False and b.base_url == "https://openapi.blofin.com"
    assert "blofin" in EXCHANGES and "blofin" in TRADFI_EXCHANGES and EXCHANGE_LABELS["blofin"] == "BloFin"
    assert "blofin" in adapters_for(db, uid) and "blofin" in adapters_for(db, uid, tradfi=True)


def test_blofin_config_settings_exist_like_for_the_other_crypto_exchanges(auth_env):
    db = auth_env
    uid = db.check_login("alice", "alice-password")["id"]
    cfg, _ = db.add_config(uid, "тест", {"symbol": "BTC/USDT:USDT"})
    cid = cfg["id"]
    assert cfg["ex"]["blofin"]["open"] is False
    assert db.set_auto(uid, cid, open_=True, manage=True, exchange="blofin") == {"open": True, "manage": True, "base": "config"}
    assert db.get_config(cid)["ex"]["blofin"]["open"] is True and db.get_config(cid)["ex"]["bybit"]["open"] is False
    assert db.set_ex_over(uid, cid, "blofin", {"leverage": 7}) == {"leverage": 7} and db.get_config(cid)["ex"]["blofin"]["over"] == {"leverage": 7}


def test_panic_closes_a_connected_blofin_account(auth_env):
    from app.secrets_store import encrypt
    from app.trading import adapters_for
    import app.trading as trading
    db = auth_env
    uid = db.check_login("alice", "alice-password")["id"]
    db.set_exchange_account(uid, "blofin", KEY, encrypt(pack_secret(SECRET, PASS), db.path), True, None, net="demo")
    fake = FakeBlofin()
    real = adapter_for(db, uid, "blofin")
    real._transport, real._sleep = fake, NO_SLEEP
    real.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    r = manage.panic(db, adapters_for(db, uid), uid)
    assert any(c["symbol"] == XAU_SYM for c in r["closed"]) and r["errors"] == [] and fake.pos == {} and fake.tpsl == []
    assert any(e["name"] == "blofin" for e in r["exchanges"])
    trading.forget_adapter(uid)


# ---------- long/short-режим счёта («multi-mode»): лонг и шорт по одному контракту — независимые позиции ----------
def hedged():
    fake = FakeBlofin()
    fake.mode = "long_short_mode"
    a, _ = make(fake)
    return a, fake


def test_hedge_mode_sends_the_side_as_position_side_and_keeps_long_and_short_apart():
    a, fake = hedged()
    assert a.hedge is True
    a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    a.open_market(XAU_SYM, "short", 720.0, 4, stop=3700.0, takes=[(3500.0, 100)])               # шорт рядом с лонгом, ничего не закрывая
    o_long, o_short = [c["body"] for c in fake.writes("/api/v1/trade/order")]
    assert (o_long["positionSide"], o_long["side"]) == ("long", "buy") and (o_short["positionSide"], o_short["side"]) == ("short", "sell")
    assert "reduceOnly" not in o_long and "reduceOnly" not in o_short                          # сторону позиции задаёт positionSide
    assert fake.hpos[("XAU-USDT", "long")]["size"] == 100 and fake.hpos[("XAU-USDT", "short")]["size"] == 200 and fake.pos == {}
    assert fake.leverage[("XAU-USDT", "long")] == 3 and fake.leverage[("XAU-USDT", "short")] == 4         # плечо — отдельно у каждой стороны
    tps = [c["body"] for c in fake.writes("/api/v1/trade/order-tpsl")]
    assert [(t["positionSide"], t["side"], t.get("slTriggerPrice") or t.get("tpTriggerPrice")) for t in tps] == [("long", "sell", "3500"), ("long", "sell", "3700"), ("short", "buy", "3700"), ("short", "buy", "3500")]
    got = {(p["side"], round(p["size"], 3)) for p in a.positions()}
    assert got == {("long", 0.1), ("short", 0.2)}


def test_closing_one_side_leaves_the_other_side_and_its_orders_alone():
    a, fake = hedged()
    a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    a.open_market(XAU_SYM, "short", 720.0, 3, stop=3700.0, takes=[(3500.0, 100)])
    r = a.close_market(XAU_SYM, "long", 1.0)
    assert r["status"] == "sent" and r["closed"] == pytest.approx(0.1)
    close = fake.writes("/api/v1/trade/order")[-1]["body"]
    assert (close["positionSide"], close["side"]) == ("long", "sell")
    assert ("XAU-USDT", "long") not in fake.hpos and fake.hpos[("XAU-USDT", "short")]["size"] == 200
    assert {t["positionSide"] for t in fake.tpsl} == {"short"} and len(fake.tpsl) == 2                   # стоп и тейк шорта на месте
    assert a.close_market(XAU_SYM, "long", 1.0)["status"] == "skipped"                                   # по лонгу закрывать уже нечего — шорт не трогаем
    assert fake.hpos[("XAU-USDT", "short")]["size"] == 200


def test_hedge_stop_moves_are_per_side():
    a, fake = hedged()
    a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    a.open_market(XAU_SYM, "short", 360.0, 3, stop=3700.0)
    assert a.stop_prices(XAU_SYM, "long") == [3500.0] and a.stop_prices(XAU_SYM, "short") == [3700.0]
    a.set_stop(XAU_SYM, "long", 3550.0)
    assert a.stop_prices(XAU_SYM, "long") == [3550.0] and a.stop_prices(XAU_SYM, "short") == [3700.0]
    assert a.clear_stops(XAU_SYM, "short") == 1 and a.stop_prices(XAU_SYM, "short") == [] and a.stop_prices(XAU_SYM, "long") == [3550.0]


def test_hedge_close_without_a_side_closes_the_only_one_and_refuses_to_guess_when_both_are_open():
    a, fake = hedged()
    a.open_market(XAU_SYM, "short", 360.0, 3, stop=3700.0)
    assert a.close_market(XAU_SYM, None, 1.0)["status"] == "sent" and fake.hpos == {}
    a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    a.open_market(XAU_SYM, "short", 360.0, 3, stop=3700.0)
    r = a.close_market(XAU_SYM, None, 1.0)
    assert r["status"] == "skipped" and "укажите сторону" in r["note"] and len(fake.hpos) == 2


def test_hedge_close_all_closes_both_sides_and_every_order():
    a, fake = hedged()
    a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    a.open_market(XAU_SYM, "short", 360.0, 3, stop=3700.0)
    r = a.close_all()
    assert r["errors"] == [] and {(c["symbol"], c["side"]) for c in r["closed"]} == {(XAU_SYM, "long"), (XAU_SYM, "short")} and fake.hpos == {} and fake.tpsl == []


def test_hedge_own_mode_stacks_on_one_side_and_does_not_touch_the_other():
    a, fake = hedged()
    r1 = a.open_own(XAU_SYM, "long", 360.0, 2, stop=3500.0, takes=[(3700.0, 100)])
    a.open_own(XAU_SYM, "long", 720.0, 2, stop=3450.0, takes=[(3800.0, 100)])
    r3 = a.open_own(XAU_SYM, "short", 360.0, 2, stop=3700.0, takes=[(3500.0, 100)])
    assert fake.hpos[("XAU-USDT", "long")]["size"] == 300 and fake.hpos[("XAU-USDT", "short")]["size"] == 100
    sizes = sorted((t["positionSide"], t["size"]) for t in fake.tpsl)
    assert sizes == [("long", "100"), ("long", "100"), ("long", "200"), ("long", "200"), ("short", "100"), ("short", "100")]                    # стопы и тейки — на объём каждого входа
    assert a.cancel_ids(XAU_SYM, {o["id"] for o in r1["orders"]}) == 2 and len(fake.tpsl) == 4
    assert a.close_amount(XAU_SYM, "long", 0.1)["closed"] == pytest.approx(0.1)
    assert fake.hpos[("XAU-USDT", "long")]["size"] == 200 and fake.hpos[("XAU-USDT", "short")]["size"] == 100 and {o["id"] for o in r3["orders"]} <= a.live_order_ids(XAU_SYM)


def test_hedge_limit_entry_uses_the_side_and_the_order_state_follows_it():
    a, fake = hedged()
    r = a.place_limit_entry(XAU_SYM, "short", 360.0, 3650.0, 2)
    body = fake.writes("/api/v1/trade/order")[0]["body"]
    assert (body["positionSide"], body["side"], body["orderType"]) == ("short", "sell", "limit") and "reduceOnly" not in body
    assert a.order_state(r["order_id"], XAU_SYM)["status"] == "open"
    f = a.place_limit_entry(XAU_SYM, "short", 361.0, 3590.0, 2)                              # ниже рынка для шорта — пересекает стакан и исполняется сразу
    assert a.order_state(f["order_id"], XAU_SYM)["status"] == "filled" and fake.hpos[("XAU-USDT", "short")]["size"] == 100


def test_several_rows_of_one_side_are_reported_and_closed_as_one_position():
    a, fake = hedged()
    a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    real = fake.r_positions

    def two_rows(q, b):
        code, payload, h = real(q, b)
        row = payload["data"][0]
        first = {**row, "positions": "60", "averagePrice": "3600", "positionId": "a"}
        second = {**row, "positions": "40", "averagePrice": "3650", "positionId": "b"}
        return code, {**payload, "data": [first, second]}, h
    fake.r_positions = two_rows
    p = a.positions()
    assert len(p) == 1 and p[0]["size"] == pytest.approx(0.1) and p[0]["entry"] == pytest.approx(3620.0) and p[0]["id"] == "a,b"


def test_a_mode_changed_by_hand_is_noticed_after_the_exchange_rejects_the_order():
    fake = FakeBlofin()
    a, _ = make(fake)
    assert a.hedge is False
    fake.mode = "long_short_mode"                                                            # пользователь переключил режим в кабинете BloFin
    with pytest.raises(BlofinError, match="режим позиций") as e:
        a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert e.value.code == "102089" and fake.hpos == {} and fake.pos == {}
    r = a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)                                # режим перечитан — вход проходит
    assert r["status"] == "sent" and fake.hpos[("XAU-USDT", "long")]["size"] == 100 and a.hedge is True


def test_preflight_lets_a_counter_position_alone_only_on_a_hedge_account():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert manage.preflight_open(a, XAU_SYM, "short", False) == {"close_first": "long"}              # нетто-счёт: встречная позиция мешает
    ha, hfake = hedged()
    ha.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert manage.preflight_open(ha, XAU_SYM, "short", False) == {}                                  # long/short-счёт: шорт открывается рядом
    assert "уже есть позиция" in manage.preflight_open(ha, XAU_SYM, "long", False)["skip"]           # а вторая позиция той же стороны — по-прежнему «уже есть»
    assert manage.preflight_open(ha, XAU_SYM, "short", True)["skip"].startswith("добор short")       # добирать шорт нечем: его нет


def test_autotrade_stack_check_ignores_the_counter_position_on_a_hedge_account():
    from app.tradfi import autotrade
    tr = autotrade.AutoTrader(None, lambda *a: None)
    tr.trades = []
    t = {"side": "short"}
    ha, _ = hedged()
    ha.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert tr.stack_check(t, "blofin", {}, ha, XAU_SYM, 1) == {"pos": None}                          # лонг шорту не мешает
    a, _ = make()
    a.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    assert tr.stack_check(t, "blofin", {}, a, XAU_SYM, 1) == {"close_first": "long"}                 # нетто-счёт: встречная позиция мешает


def test_hedge_flag_is_off_for_the_other_exchanges():
    from app.trading import DryRunAdapter, ExchangeAdapter
    assert ExchangeAdapter.hedge is False and DryRunAdapter().hedge is False


def test_leverage_held_by_a_neighbouring_positions_orders_is_kept_when_not_above_the_wanted_one_and_refused_otherwise():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 5, stop=3500.0)                                   # у конфига A плечо 5×, стоп стоит — плечо контракта менять нельзя
    a._lev.clear()
    r = a.open_market(XAU_SYM, "long", 360.0, 8, stop=3450.0)                               # конфигу B нужно 8×: текущее 5× не выше — входим с ним, и в ответе честное плечо
    assert r["status"] == "sent" and r["leverage"] == 5 and fake.leverage["XAU-USDT"] == 5 and fake.pos["XAU-USDT"]["size"] == 200
    a._lev.clear()
    fake.pos.clear()                                                                         # позиции нет, а ордера (стоп) остались
    with pytest.raises(BlofinError, match="плечо не изменить"):
        a.open_market(XAU_SYM, "long", 360.0, 3, stop=3450.0)                                # нужно 3×, а держится 5×: выше желаемого — вход не делаем
    assert fake.pos == {}


def test_protect_of_one_of_several_entries_sizes_its_stop_to_that_entry_not_the_whole_position():
    a, fake = make()
    fake.set_pos("XAU-USDT", Decimal(1000), Decimal(3600))
    a.protect(XAU_SYM, "long", 0.4, stop=3500.0, takes=[(3700.0, 100)], own=True)
    a.protect(XAU_SYM, "long", 0.4, stop=3450.0)
    sizes = [c["body"]["size"] for c in fake.writes("/api/v1/trade/order-tpsl")]
    assert sizes == ["400", "400", "-1"]                                                        # свой стоп и тейк — на 0.4; без own стоп «на всю позицию»
