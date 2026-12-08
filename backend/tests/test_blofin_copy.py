"""BloFin Copy Trading (ключ счёта лидера): адаптер на строгой имитации /api/v1/copytrading/* — позиции «по ордеру», TP/SL по ордеру (одна запись на позицию, без id, снимается целиком), закрытие по ордеру,
режимы net и long/short, проверка ключа (роль «трейдер»), выбор класса адаптера по флагу в сохранённом ключе. Имитация отвергает любые поля запроса, которых нет в документации BloFin."""
import json
import time
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest

from app.blofin import BlofinAdapter, pack_secret, unpack_copy, unpack_secret, verify_blofin
from app.blofin_copy import BlofinCopyAdapter
from app.trading import ExchangeError, adapter_for
from test_auth import auth_env  # noqa: F401
from test_blofin import BTC_SYM, KEY, NO_SLEEP, PASS, SECRET, XAG_SYM, XAU_SYM, FakeBlofin

CP = "/api/v1/copytrading/"
fmt = lambda d: format(Decimal(d), "f")                                                    # noqa: E731


class FakeCopy(FakeBlofin):
    """Счёт лидера copy trading: личные эндпоинты ключу недоступны (152404), позиции ведутся по ордерам, каждая — со своим списком TP/SL."""

    base = "https://openapi.blofin.com"                                                    # copy trading — только боевая сеть

    def __init__(self):
        super().__init__()
        self.copy_list = ["XAU-USDT", "XAG-USDT", "BTC-USDT", "CL-USDT"]
        self.role = "1"
        self.bp = {}                       # orderId -> позиция по ордеру
        self.rec = {}                      # orderId -> записи TP/SL
        self.crec = {}                     # algoId -> запись TP/SL по контракту
        self.rest = {}                     # висящие ордера
        self.hist = []                     # история ордеров (новые первыми)
        self.clev = {}
        self.swallow_tpsl = False          # биржа отвечает «успех», но TP/SL не сохраняет
        self.tpsl_model = "one"            # сколько записей TP/SL допускает позиция: "free" — любые, "one" — одна на позицию, "pool" — сумма размеров записей не больше позиции (отказ 200108)
        self.accept_whole = False          # принимать ли size = -1 («вся позиция», как в документации); живая биржа его отвергает (200051)
        self.drop_response = False         # ответ на следующий place-order теряется (обрыв связи)
        self.no_order_id = None            # ответ на place-order без id ордера: "empty" — data = [], "noid" — запись без поля orderId
        self.instruments_down = False
        self.tick = int(time.time() * 1000)                  # часы имитации идут от настоящих: адаптер сверяет время создания ордера со своим

    # ----- маршрутизация -----
    def __call__(self, method, url, headers, body, timeout):
        parts = urlsplit(url)
        path = parts.path
        if path.startswith("/api/v1/market/"):
            return super().__call__(method, url, headers, body, timeout)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        data = json.loads(body) if body else None
        self.calls.append({"method": method, "path": path, "query": query, "body": data, "headers": dict(headers)})
        bad = self.check_auth(method, url[len(self.base):], headers, body)
        if bad:
            return bad
        if not path.startswith(CP):
            return self.err(152404, "the API key has no permission for this endpoint (copy trading key)")
        fn = getattr(self, ("p_" if method == "POST" else "c_") + path[len(CP):].replace("/", "_").replace("-", "_"), None)
        if fn is None:
            return 404, {"code": "404", "msg": "no route"}, {}
        return fn(query, data)

    def strict(self, b, allowed, required):
        extra = set(b or {}) - allowed
        if extra:
            return self.err(152002, f"Parameter error: unknown fields {sorted(extra)}")
        miss = [k for k in required if k not in (b or {})]
        if miss:
            return self.err(152001, f"missing parameters {miss}")
        return None

    def now(self):
        self.tick += 1000
        return str(self.tick)

    def reads(self, path):
        return [c for c in self.calls if c["method"] == "GET" and c["path"] == path]

    # ----- настройки и счёт -----
    def c_instruments(self, q, b):
        if self.instruments_down:
            return self.err(152404, "forbidden")
        return 200, {"code": 0, "msg": "success", "instIdList": list(self.copy_list)}, {}

    def c_config(self, q, b):
        return self.ok({"nickName": "BloFin_lead", "roleType": self.role})

    def c_account_balance(self, q, b):
        return self.r_balance(q, b)

    def c_account_position_mode(self, q, b):
        return self.r_posmode(q, b)

    def c_account_leverage_info(self, q, b):
        hedge = self.mode == "long_short_mode"
        return self.ok([{"instId": q["instId"], "leverage": str(self.clev.get((q["instId"], ps), 20)), "marginMode": q["marginMode"], "positionSide": ps} for ps in (("long", "short") if hedge else ("net",))])

    def p_account_set_leverage(self, q, b):
        bad = self.strict(b, {"instId", "leverage", "marginMode", "positionSide"}, ["instId", "leverage", "marginMode"])
        if bad:
            return bad
        ps = b.get("positionSide") or "net"
        hedge = self.mode == "long_short_mode"
        if any(p["inst"] == b["instId"] and (not hedge or p["side"] == ps) for p in self.bp.values()) \
                or any(o["instId"] == b["instId"] and (not hedge or o["positionSide"] == ps) for o in self.rest.values()):
            return self.item_err(110019, "can't change leverage while holding orders")
        self.clev[(b["instId"], ps)] = int(b["leverage"])
        return self.ok({"leverage": b["leverage"], "marginMode": b["marginMode"], "instId": b["instId"], "positionSide": ps})

    # ----- позиции -----
    def prow(self, p):
        mark = self.marks[p["inst"]]
        sgn = 1 if p["side"] == "long" else -1
        net = self.mode != "long_short_mode"
        signed = lambda x: x * sgn if net else x                                           # noqa: E731
        return {"orderId": p["id"], "instId": p["inst"], "marginMode": "isolated", "positionSide": "net" if net else p["side"], "leverage": str(p["lev"]), "positions": fmt(signed(p["size"])),
                "availablePositions": fmt(signed(p["avail"])), "averagePrice": fmt(p["entry"]), "markPrice": fmt(mark), "realizedPnl": "0",
                "unrealizedPnl": fmt((mark - p["entry"]) * p["avail"] * self.cv(p["inst"]) * sgn), "unrealizedPnlRatio": "0", "createTime": p["t"], "updateTime": p["t"]}

    def c_account_positions_by_order(self, q, b):
        limit = int(q.get("limit", 20))
        if limit > 20:
            return self.err(152002, "limit: max 20")
        rows = sorted(self.bp.values(), key=lambda p: -int(p["id"]))
        rows = [p for p in rows if p["avail"] > 0 and (not q.get("instId") or p["inst"] == q["instId"]) and (not q.get("orderId") or p["id"] == q["orderId"])]
        if q.get("after"):
            rows = [p for p in rows if int(p["id"]) < int(q["after"])]
        return self.ok([self.prow(p) for p in rows[:limit]])

    def open_position(self, oid, b, price):
        side = ("long" if b["side"] == "buy" else "short") if b["positionSide"] == "net" else b["positionSide"]
        size = Decimal(b["size"])
        self.bp[oid] = {"id": oid, "inst": b["instId"], "side": side, "size": size, "avail": size, "entry": price, "lev": self.clev.get((b["instId"], b["positionSide"]), 20), "t": self.now()}
        self.hist.insert(0, {"orderId": oid, "instId": b["instId"], "leverage": "20", "marginMode": b["marginMode"], "positionSide": b["positionSide"], "orderType": b["orderType"], "price": fmt(price),
                             "side": b["side"], "size": b["size"], "createTime": self.bp[oid]["t"], "updateTime": self.bp[oid]["t"], "averagePrice": fmt(price), "fee": "0.1", "pnl": "0",
                             "orderCategory": "normal", "state": "filled", "filledSize": b["size"]})

    def p_trade_place_order(self, q, b):
        bad = self.strict(b, {"instId", "marginMode", "positionSide", "side", "orderType", "price", "size", "brokerId"}, ["instId", "marginMode", "positionSide", "side", "orderType", "size"])
        if bad:
            return bad
        if self.fail_order:
            return self.item_err(*self.fail_order)
        if b["instId"] not in self.copy_list:
            return self.item_err(152014, "instrument is not available for copy trading")
        hedge = self.mode == "long_short_mode"
        if hedge != (b["positionSide"] in ("long", "short")) or b["orderType"] not in ("market", "limit", "fok", "ioc"):
            return self.item_err(102089, "positionSide / orderType mismatch")
        if b["orderType"] == "limit" and "price" not in b:
            return self.err(152001, "price is required for limit orders")
        oid = self.new_id()
        if b["orderType"] == "market":
            self.open_position(oid, b, self.marks[b["instId"]])
        else:
            self.rest[oid] = {"orderId": oid, "symbol": b["instId"], "instId": b["instId"], "marginMode": b["marginMode"], "positionSide": b["positionSide"], "side": b["side"], "orderType": "limit",
                              "price": b["price"], "size": b["size"], "leverage": "20", "state": "live", "filledSize": "0", "averagePrice": "", "pnl": "0", "createTime": self.now(), "updateTime": self.now(),
                              "_body": b}
        if self.drop_response:
            self.drop_response = False
            raise ConnectionError("read timeout")
        if self.no_order_id == "empty":
            return self.ok([])
        if self.no_order_id == "noid":
            return self.ok([{"clientOrderId": "", "msg": "", "code": "0"}])
        if self.no_order_id == "doc":                                                         # как в документации: data[0].orderId
            return self.ok([{"orderId": oid, "clientOrderId": "", "msg": "", "code": "0"}])
        return 200, {"orderId": oid, "msg": "success", "code": "0"}, {}                      # как отвечает живая биржа: id на верхнем уровне, без data

    def fill_limit(self, oid):
        o = self.rest.pop(oid)
        self.open_position(oid, o["_body"], Decimal(o["price"]))

    def p_trade_cancel_order(self, q, b):
        bad = self.strict(b, {"orderId"}, ["orderId"])
        if bad:
            return bad
        if b["orderId"] not in self.rest:
            return self.item_err(102068, "order does not exist")
        o = self.rest.pop(b["orderId"])
        self.hist.insert(0, {**{k: v for k, v in o.items() if k not in ("_body", "symbol")}, "state": "canceled", "updateTime": self.now()})     # отменённый ордер остаётся в истории
        return self.ok({"code": "0", "msg": None})

    def c_trade_orders_pending(self, q, b):
        rows = [{k: v for k, v in o.items() if k not in ("_body", "instId")} for o in self.rest.values() if not q.get("instId") or o["instId"] == q["instId"]]   # в документации инструмент — поле symbol
        return self.ok(rows[: int(q.get("limit", 20))])

    def c_trade_orders_history(self, q, b):
        if int(q.get("limit", 20)) > 20:
            return self.err(152002, "limit: max 20")
        rows = [h for h in self.hist if not q.get("instId") or h["instId"] == q["instId"]]
        return self.ok(rows[: int(q.get("limit", 20))])

    # ----- TP/SL по ордеру -----
    def p_trade_place_tpsl_by_order(self, q, b):
        bad = self.strict(b, {"orderId", "tpTriggerPrice", "slTriggerPrice", "size", "brokerId"}, ["orderId", "size"])
        if bad:
            return bad
        if self.fail_tpsl:
            return self.err(*self.fail_tpsl)
        p = self.bp.get(b["orderId"])
        if p is None or p["avail"] <= 0:
            return self.err(152002, "position does not exist")
        sl, tp = b.get("slTriggerPrice"), b.get("tpTriggerPrice")
        if not sl and not tp:
            return self.err(152001, "tpTriggerPrice or slTriggerPrice is required")
        mark, d = self.marks[p["inst"]], (1 if p["side"] == "long" else -1)
        if sl and (Decimal(sl) - mark) * d >= 0:
            return self.err(102038 if d == 1 else 102040, "stop on the wrong side of the mark price")
        if tp and (Decimal(tp) - mark) * d <= 0:
            return self.err(102037 if d == 1 else 102039, "take on the wrong side of the mark price")
        size = Decimal(b["size"])
        if size == -1 and not self.accept_whole:                                           # документация обещает «-1 = вся позиция», живая биржа так не отвечает
            return self.err(200051, "Amount of contracts must be positive integer")
        if size != -1 and (size <= 0 or size > p["avail"]):
            return self.err(152002 if size > 0 else 200051, "size is larger than the position" if size > 0 else "Amount of contracts must be positive integer")
        have = self.rec.get(b["orderId"], [])
        taken = sum((p["avail"] if Decimal(r["size"]) == -1 else Decimal(r["size"])) for r in have)
        if have and (self.tpsl_model == "one" or (self.tpsl_model == "pool" and taken + (p["avail"] if size == -1 else size) > p["avail"])):
            return self.err(200108, "There is already a take-profit/stop-loss order, please do not add it again.")
        if not self.swallow_tpsl:
            self.rec.setdefault(b["orderId"], []).append({"orderId": b["orderId"], "instId": p["inst"], "marginMode": "isolated", "positionSide": "NET", "tpTriggerPrice": tp or "", "tpOrderPrice": "-1" if tp else "",
                                                          "slTriggerPrice": sl or "", "slOrderPrice": "-1" if sl else "", "size": b["size"], "state": "effective", "leverage": "20", "createTime": self.now()})
        return 200, {"code": "0", "msg": "success"}, {}

    def c_trade_pending_tpsl_by_order(self, q, b):
        return self.ok([dict(r) for r in self.rec.get(q["orderId"], [])])

    def p_trade_cancel_tpsl_by_order(self, q, b):
        bad = self.strict(b, {"orderId"}, ["orderId"])
        if bad:
            return bad
        if not self.rec.pop(b["orderId"], None):
            return self.err(152002, "no TP/SL on this position")
        return 200, {"code": "0", "msg": "success"}, {}

    def p_trade_close_position_by_order(self, q, b):
        bad = self.strict(b, {"orderId", "size", "brokerId"}, ["orderId", "size"])
        if bad:
            return bad
        p = self.bp.get(b["orderId"])
        size = Decimal(b["size"])
        if p is None or p["avail"] <= 0 or size > p["avail"] or size <= 0:
            return self.err(152002, "nothing to close")
        self.reduce(p, size)
        return 200, {"code": "0", "msg": "success"}, {}

    # ----- TP/SL по контракту (по документации: записи с algoId, снимаются по одной) -----
    def p_trade_place_tpsl_by_contract(self, q, b):
        bad = self.strict(b, {"instId", "marginMode", "positionSide", "tpTriggerPrice", "slTriggerPrice", "size", "brokerId"}, ["instId", "marginMode", "positionSide", "size"])
        if bad:
            return bad
        ps = b["positionSide"]
        side = "long" if ps in ("net", "long") else "short"
        have = sum(p["avail"] for p in self.bp.values() if p["inst"] == b["instId"] and p["side"] == side)
        if have <= 0:
            return self.err(152002, "position does not exist")
        if not b.get("tpTriggerPrice") and not b.get("slTriggerPrice"):
            return self.err(152001, "tpTriggerPrice or slTriggerPrice is required")
        size = Decimal(b["size"])
        if size != -1 and (size <= 0 or size > have):
            return self.err(152002, "size is larger than the position")
        algo = self.new_id()
        self.crec[algo] = {"algoId": algo, "instId": b["instId"], "marginMode": b["marginMode"], "positionSide": ps.upper(), "tpTriggerPrice": b.get("tpTriggerPrice"), "tpOrderPrice": "-1" if b.get("tpTriggerPrice") else None,
                           "slTriggerPrice": b.get("slTriggerPrice"), "slOrderPrice": "-1" if b.get("slTriggerPrice") else None, "size": b["size"], "state": "effective", "leverage": "5",
                           "actualSize": fmt(have if size == -1 else min(size, have)), "createTime": self.now()}
        return self.ok({"algoId": algo})

    def c_trade_pending_tpsl_by_contract(self, q, b):
        return self.ok([dict(r) for r in self.crec.values() if (not q.get("instId") or r["instId"] == q["instId"]) and (not q.get("algoId") or r["algoId"] == q["algoId"])])

    def p_trade_cancel_tpsl_by_contract(self, q, b):
        bad = self.strict(b, {"algoId"}, ["algoId"])
        if bad:
            return bad
        if self.crec.pop(b["algoId"], None) is None:
            return self.err(152002, "no such TP/SL order")
        return 200, {"code": "0", "msg": "success"}, {}

    def c_account_positions_by_contract(self, q, b):
        rows = {}
        for p in self.bp.values():
            if p["avail"] > 0 and (not q.get("instId") or p["inst"] == q["instId"]):
                r = rows.setdefault((p["inst"], p["side"]), {"instId": p["inst"], "positionSide": p["side"], "positions": Decimal(0)})
                r["positions"] += p["avail"]
        return self.ok([{**r, "positions": fmt(r["positions"])} for r in rows.values()])

    def reduce(self, p, size):
        p["avail"] -= size
        if p["avail"] <= 0:
            self.bp.pop(p["id"], None)
            self.rec.pop(p["id"], None)

    def move_price(self, inst, price):
        """Цена пришла в новое место: срабатывают стопы и тейки позиций."""
        self.marks[inst] = Decimal(str(price))
        for p in [p for p in self.bp.values() if p["inst"] == inst]:
            d = 1 if p["side"] == "long" else -1
            for r in list(self.rec.get(p["id"], [])):
                sl, tp = Decimal(r["slTriggerPrice"] or 0), Decimal(r["tpTriggerPrice"] or 0)
                if sl and (self.marks[inst] - sl) * d <= 0:
                    self.reduce(p, p["avail"])
                    break
                if tp and (self.marks[inst] - tp) * d >= 0:
                    self.rec[p["id"]].remove(r)
                    self.reduce(p, p["avail"] if Decimal(r["size"]) == -1 else Decimal(r["size"]))
                    if p["id"] not in self.bp:
                        break


def make(fake=None, net="live", **kw):
    fake = fake or FakeCopy()
    a = BlofinCopyAdapter(KEY, SECRET, net, passphrase=PASS, transport=fake, sleep=NO_SLEEP, **kw)
    return a, fake


def hedged():
    fake = FakeCopy()
    fake.mode = "long_short_mode"
    return make(fake)[0], fake


def tp_view(fake, oid):
    """Записи TP/SL позиции (ноги входа) как (тип, цена, размер): запись «стоп + тейк» даёт две строки с одним размером. Биржа держит на позицию одну запись — больше одной в имитации не бывает."""
    out = []
    for r in fake.rec.get(oid, []):
        if r["slTriggerPrice"]:
            out.append(("sl", Decimal(r["slTriggerPrice"]), Decimal(r["size"])))
        if r["tpTriggerPrice"]:
            out.append(("tp", Decimal(r["tpTriggerPrice"]), Decimal(r["size"])))
    return sorted(out)


def leg_rec(fake, leg):
    """Запись TP/SL ноги как (стоп, тейк, размер) или None, если записи нет."""
    rows = fake.rec.get(leg, [])
    assert len(rows) <= 1                                                                          # больше одной записи на позицию у биржи не бывает
    if not rows:
        return None
    r = rows[0]
    return (Decimal(r["slTriggerPrice"]) if r["slTriggerPrice"] else None, Decimal(r["tpTriggerPrice"]) if r["tpTriggerPrice"] else None, Decimal(r["size"]))


def legs(entry):
    return str(entry).split("+")


D = Decimal


def only_pos(fake):
    return next(iter(fake.bp.values()))


# ---------- ключ и выбор класса ----------
def test_copy_flag_lives_in_the_stored_blob_and_old_blobs_stay_personal():
    blob = pack_secret(SECRET, PASS, copy=True)
    assert unpack_copy(blob) is True and unpack_secret(blob) == (SECRET, PASS)
    assert unpack_copy(pack_secret(SECRET, PASS)) is False and unpack_copy("просто-секрет") is False and unpack_copy("") is False and unpack_secret(pack_secret(SECRET, PASS, copy=True)) == (SECRET, PASS)


def test_adapter_for_returns_the_copy_adapter_only_for_a_copy_key(auth_env):
    from app.secrets_store import encrypt
    db = auth_env
    uid = db.check_login("alice", "alice-password")["id"]
    db.set_exchange_account(uid, "blofin", KEY, encrypt(pack_secret(SECRET, PASS), db.path), False, None, net="live")
    personal = adapter_for(db, uid, "blofin")
    assert type(personal) is BlofinAdapter and personal.copy is False and personal.describe()["copy"] is False
    db.set_exchange_account(uid, "blofin", KEY, encrypt(pack_secret(SECRET, PASS, copy=True), db.path), False, None, net="live")
    lead = adapter_for(db, uid, "blofin")
    assert isinstance(lead, BlofinCopyAdapter) and lead is not personal and lead.by_order and lead.copy and lead.describe()["copy"] is True
    assert (lead.api_key, lead.secret, lead.passphrase, lead.net) == (KEY, SECRET, PASS, "live")


def test_personal_endpoints_are_never_touched_with_a_copy_key():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    a.positions(), a.account(), a.open_orders(), a.fills(), a.live_order_ids(XAU_SYM), a.stop_prices(XAU_SYM, "long")
    a.set_stop(XAU_SYM, "long", 3550.0)
    a.close_market(XAU_SYM, "long", 1.0)
    a.close_all()
    private = [c["path"] for c in fake.calls if not c["path"].startswith("/api/v1/market/")]
    assert private and all(p.startswith(CP) for p in private)


# ---------- контракты, доступные лидеру ----------
def test_only_instruments_from_the_copy_list_can_be_traded_and_check_symbol_says_so():
    a, fake = make()
    fake.copy_list = ["XAU-USDT"]
    with pytest.raises(ExchangeError, match="недоступен в copy trading"):
        a.open_market(XAG_SYM, "long", 100.0, 2, stop=40.0)
    assert fake.bp == {}
    res = a.check_symbol(XAG_SYM)
    assert res["ok"] is False and "copy trading" in res["note"]
    assert a.check_symbol(XAU_SYM)["ok"] is True
    a.check_symbol(XAU_SYM), a.check_symbol(XAU_SYM)
    assert len(fake.reads(CP + "instruments")) == 1                                              # список читается раз в 10 минут


def test_an_unreadable_instrument_list_does_not_block_trading():
    a, fake = make()
    fake.instruments_down = True
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    assert res["status"] == "sent" and len(fake.bp) == 1


# ---------- вход: позиция по ордеру со своим стопом и тейками ----------
def test_long_entry_is_split_into_one_market_order_per_take_each_with_its_own_stop_and_take_record():
    a, fake = make()
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    oid = res["entry_order"]
    first, second = legs(oid)
    orders = [c["body"] for c in fake.writes(CP + "trade/place-order")]
    assert orders == [{"instId": "XAU-USDT", "marginMode": "isolated", "positionSide": "net", "side": "buy", "orderType": "market", "size": "50"}] * 2      # по ордеру на тейк; ни reduceOnly, ни clientOrderId, ни price
    assert len(fake.writes(CP + "account/set-leverage")) == 1 and fake.clev[("XAU-USDT", "net")] == 3
    assert [fake.bp[x]["avail"] for x in (first, second)] == [50, 50] and res["amount"] == pytest.approx(0.1) and res["price"] == 3600.0
    assert leg_rec(fake, first) == (D("3500"), D("3700"), D(50)) and leg_rec(fake, second) == (D("3500"), D("3800"), D(50))        # стоп и тейк ноги — одна запись на её размер
    assert [(o["kind"], o["id"]) for o in res["orders"]] == [("stop", f"{oid}:sl"), ("take", f"{first}:tp:3700"), ("take", f"{second}:tp:3800")]
    assert [o["amount"] for o in res["orders"] if o["kind"] == "take"] == [pytest.approx(0.05)] * 2 and "2 ордера" in res["note"]
    assert a.live_order_ids(XAU_SYM) == {f"{first}:sl", f"{first}:tp:3700", f"{second}:sl", f"{second}:tp:3800"}
    pos = a.positions()
    assert len(pos) == 1 and pos[0]["side"] == "long" and pos[0]["size"] == pytest.approx(0.1) and pos[0]["entry"] == 3600.0 and set(pos[0]["id"].split(",")) == {first, second}
    assert a.stop_prices(XAU_SYM, "long") == [3500.0] and a.stop_prices(XAU_SYM, "short") == []


def test_short_entry_sells_and_every_protective_level_sits_on_the_other_side():
    a, fake = make()
    res = a.open_market(XAU_SYM, "short", 360.0, 2, stop=3700.0, takes=[(3500.0, 100)])
    oid = res["entry_order"]
    assert "+" not in oid and fake.writes(CP + "trade/place-order")[0]["body"]["side"] == "sell" and only_pos(fake)["side"] == "short"      # один тейк на всё — одна позиция
    assert tp_view(fake, oid) == [("sl", D("3700"), D(100)), ("tp", D("3500"), D(100))]
    assert [p["side"] for p in a.positions()] == ["short"] and a.stop_prices(XAU_SYM, "short") == [3700.0]


def test_levels_on_the_wrong_side_and_sizes_are_rejected_before_any_order():
    a, fake = make()
    with pytest.raises(ExchangeError, match="не по ту сторону"):
        a.open_market(XAU_SYM, "long", 360.0, 3, stop=3700.0)
    with pytest.raises(ExchangeError, match="меньше минимального"):
        a.open_market(XAU_SYM, "long", 1.0, 3, stop=3500.0)
    assert fake.writes(CP + "trade/place-order") == [] and fake.bp == {}


def test_two_entries_are_two_independent_positions_each_with_its_own_protection():
    a, fake = make()
    r1 = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    r2 = a.open_own(XAU_SYM, "long", 720.0, 3, stop=3400.0, takes=[(3800.0, 100)])
    assert len(fake.bp) == 2 and r1["entry_order"] != r2["entry_order"]
    pos = a.positions()
    assert len(pos) == 1 and pos[0]["size"] == pytest.approx(0.3)                                  # сводка по тикеру — сумма позиций
    assert tp_view(fake, r1["entry_order"])[0][1] == 3500 and tp_view(fake, r2["entry_order"])[0][1] == 3400
    assert a.stop_prices(XAU_SYM, "long") == [3400.0, 3500.0]
    assert a.live_order_ids(XAU_SYM) >= {r1["orders"][0]["id"], r2["orders"][0]["id"]}


def test_a_position_with_more_than_one_page_of_entries_is_read_completely():
    a, fake = make()
    for i in range(23):
        a.open_market(XAU_SYM, "long", 36.0, 1)
    assert len(fake.bp) == 23
    assert len(a._positions_raw()) == 23 and a.positions()[0]["size"] == pytest.approx(23 * 0.01)
    assert any(c["query"].get("after") for c in fake.reads(CP + "account/positions-by-order"))


# ---------- закрытие по ордеру ----------
def test_close_amount_with_an_entry_closes_only_that_position():
    a, fake = make()
    r1 = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    r2 = a.open_own(XAU_SYM, "long", 720.0, 3, stop=3500.0)
    res = a.close_amount(XAU_SYM, "long", 0.1, entry=r1["entry_order"])
    assert res["status"] == "sent" and res["closed"] == pytest.approx(0.1) and list(fake.bp) == [r2["entry_order"]]
    assert fake.writes(CP + "trade/close-position-by-order")[0]["body"] == {"orderId": r1["entry_order"], "size": "100"}
    again = a.close_amount(XAU_SYM, "long", 0.1, entry=r1["entry_order"])
    assert again["status"] == "skipped" and list(fake.bp) == [r2["entry_order"]]


def test_close_amount_can_close_part_of_a_position_and_never_more_than_it_has():
    a, fake = make()
    r = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    res = a.close_amount(XAU_SYM, "long", 0.04, entry=r["entry_order"])
    assert res["closed"] == pytest.approx(0.04) and fake.bp[r["entry_order"]]["avail"] == 60
    assert a.positions()[0]["size"] == pytest.approx(0.06)                                          # «доступно к закрытию» — это и есть остаток позиции
    res = a.close_amount(XAU_SYM, "long", 5.0, entry=r["entry_order"])
    assert res["closed"] == pytest.approx(0.06) and fake.bp == {}


def test_close_market_closes_every_position_of_the_side_proportionally_and_clears_their_orders():
    a, fake = make()
    r1 = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    r2 = a.open_own(XAU_SYM, "long", 720.0, 3, stop=3500.0)
    res = a.close_market(XAU_SYM, "long", 0.5)
    assert res["status"] == "sent" and res["closed"] == pytest.approx(0.15) and {p["avail"] for p in fake.bp.values()} == {50, 100}
    assert fake.rec[r1["entry_order"]] and fake.rec[r2["entry_order"]]                              # частичное закрытие защиту не снимает
    res = a.close_market(XAU_SYM, "long", 1.0)
    assert res["closed"] == pytest.approx(0.15) and fake.bp == {} and fake.rec == {}
    assert a.close_market(XAU_SYM, "long", 1.0)["status"] == "skipped"


def test_close_market_does_not_touch_a_position_of_the_other_side():
    a, fake = make()
    a.open_market(XAU_SYM, "short", 360.0, 3, stop=3700.0)
    res = a.close_market(XAU_SYM, "long", 1.0)
    assert res["status"] == "skipped" and "short" in res["note"] and len(fake.bp) == 1


def test_a_close_that_leaves_the_position_open_is_an_error():
    a, fake = make()
    r = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    fake.reduce = lambda p, size: None                                                              # биржа ответила «успех», позиция не изменилась
    with pytest.raises(ExchangeError, match="не исполнилось"):
        a.close_amount(XAU_SYM, "long", 0.1, entry=r["entry_order"])


# ---------- стоп и тейки позиции ----------
def test_own_stop_replaces_the_stop_of_every_leg_keeps_their_takes_and_keeps_the_id():
    a, fake = make()
    r = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    oid = r["entry_order"]
    first, second = legs(oid)
    fake.calls.clear()
    res = a.own_stop(XAU_SYM, "long", 0.1, 3550.0, entry=oid)
    assert res["id"] == f"{oid}:sl" == r["orders"][0]["id"] and res["price"] == 3550.0
    assert leg_rec(fake, first) == (D("3550"), D("3700"), D(50)) and leg_rec(fake, second) == (D("3550"), D("3800"), D(50))
    writes = [(c["path"].rsplit("/", 1)[1], c["body"]["orderId"]) for c in fake.calls if c["method"] == "POST"]
    assert writes == [("cancel-tpsl-by-order", first), ("place-tpsl-by-order", first), ("cancel-tpsl-by-order", second), ("place-tpsl-by-order", second)]       # запись ноги меняется целиком: снять и поставить


def test_a_stop_is_added_to_the_record_that_only_has_a_take():
    a, fake = make()
    r = a.open_own(XAU_SYM, "long", 360.0, 3, stop=None, takes=[(3700.0, 100)])
    assert leg_rec(fake, r["entry_order"]) == (None, D("3700"), D(100))
    fake.calls.clear()
    a.own_stop(XAU_SYM, "long", 0.1, 3500.0, entry=r["entry_order"])
    assert [c["path"].rsplit("/", 1)[1] for c in fake.calls if c["method"] == "POST"] == ["cancel-tpsl-by-order", "place-tpsl-by-order"]      # на ордер одна запись: стоп входит в неё вместе с тейком
    assert tp_view(fake, r["entry_order"]) == [("sl", D("3500"), D(100)), ("tp", D("3700"), D(100))]


def test_if_the_new_stop_is_refused_the_old_protection_comes_back():
    a, fake = make()
    r = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    oid = r["entry_order"]
    real = fake.p_trade_place_tpsl_by_order
    fake.p_trade_place_tpsl_by_order = lambda q, b: fake.err(102038, "stop on the wrong side") if b.get("slTriggerPrice") == "3550" else real(q, b)
    with pytest.raises(ExchangeError, match="не переставлены"):
        a.own_stop(XAU_SYM, "long", 0.1, 3550.0, entry=oid)
    assert leg_rec(fake, oid) == (D("3500"), D("3700"), D(100))


def test_if_nothing_can_be_restored_the_error_says_the_position_is_unprotected():
    a, fake = make()
    r = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    fake.p_trade_place_tpsl_by_order = lambda q, b: fake.err(152005, "down")
    with pytest.raises(ExchangeError, match="БЕЗ защиты"):
        a.own_stop(XAU_SYM, "long", 0.1, 3550.0, entry=r["entry_order"])


def test_cancel_ids_removes_only_the_named_levels_and_restores_the_rest():
    a, fake = make()
    r = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    oid = r["entry_order"]
    first, second = legs(oid)
    assert a.cancel_ids(XAU_SYM, [f"{first}:tp:3700", "999:sl"]) == 1                                # чужой / уже исчезнувший id игнорируется
    assert leg_rec(fake, first) == (D("3500"), None, D(50)) and leg_rec(fake, second) == (D("3500"), D("3800"), D(50))
    assert a.cancel_ids(XAU_SYM, [f"{oid}:sl", f"{second}:tp:3800"]) == 2 and fake.rec == {}          # стоп входа снимается у каждой ноги
    fake.calls.clear()
    assert a.cancel_ids(XAU_SYM, [f"{oid}:sl"]) == 0 and fake.writes() == []                         # уже нет — запросов на снятие нет


def test_set_stop_moves_the_stop_of_every_position_of_the_side_and_clear_stops_keeps_takes():
    a, fake = make()
    r1 = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    r2 = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3450.0, takes=[(3800.0, 100)])
    res = a.set_stop(XAU_SYM, "long", 3550.0)
    assert res["status"] == "sent" and res["removed_old"] == 2 and a.stop_prices(XAU_SYM, "long") == [3550.0]
    assert [t[0] for t in tp_view(fake, r1["entry_order"])] == ["sl", "tp"] and [t[0] for t in tp_view(fake, r2["entry_order"])] == ["sl", "tp"]
    assert a.clear_stops(XAU_SYM, "long") == 2 and a.stop_prices(XAU_SYM, "long") == []
    assert tp_view(fake, r1["entry_order"]) == [("tp", D("3700"), D(100))]
    assert a.set_stop(XAU_SYM, "short", 3700.0)["status"] == "skipped"


def test_set_stop_reaches_every_leg_of_a_split_entry_and_keeps_each_take():
    a, fake = make()
    r = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    first, second = legs(r["entry_order"])
    assert a.set_stop(XAU_SYM, "long", 3550.0)["removed_old"] == 2
    assert leg_rec(fake, first) == (D("3550"), D("3700"), D(50)) and leg_rec(fake, second) == (D("3550"), D("3800"), D(50)) and a.stop_prices(XAU_SYM, "long") == [3550.0]


def test_clear_orders_removes_every_tpsl_of_the_side():
    a, fake = make()
    a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    assert a.clear_orders(XAU_SYM, "long") == 3 and fake.rec == {} and len(fake.bp) == 2


def test_if_the_stop_cannot_be_placed_the_fresh_position_is_closed_not_left_unprotected():
    a, fake = make()
    fake.fail_tpsl = (152005, "boom")
    with pytest.raises(ExchangeError, match="позиция закрыта"):
        a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    assert fake.bp == {} and fake.rec == {}


def test_protection_that_the_exchange_accepted_but_does_not_list_is_a_failure():
    a, fake = make()
    fake.swallow_tpsl = True
    with pytest.raises(ExchangeError, match="в списке TP/SL позиции их нет"):
        a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    assert fake.bp == {}


def test_a_take_smaller_than_the_minimum_order_is_skipped_with_a_warning():
    a, fake = make()
    res = a.open_market(XAU_SYM, "long", 36.0, 3, stop=3500.0, takes=[(3700.0, 5), (3800.0, 95)])
    assert "пропущен" in res["warn"] and [o["kind"] for o in res["orders"]] == ["stop", "take"]


# ---------- защита сработала на бирже ----------
def test_ids_of_executed_levels_disappear_from_the_live_list():
    a, fake = make()
    r = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    oid = r["entry_order"]
    first, second = legs(oid)
    fake.move_price("XAU-USDT", 3700)                                                                # первый тейк: нога закрылась целиком, её запись ушла
    assert a.live_order_ids(XAU_SYM) == {f"{second}:sl", f"{second}:tp:3800"} and list(fake.bp) == [second]
    assert a.alive(f"{oid}:sl", a.live_order_ids(XAU_SYM)) and not a.alive(f"{first}:tp:3700", a.live_order_ids(XAU_SYM))      # стоп входа жив, пока жива нога со стопом
    res = a.own_stop(XAU_SYM, "long", 0.05, 3650.0, entry=oid)                                      # безубыток на остаток: прежний id стопа, тейк второй ноги остался
    assert res["id"] == f"{oid}:sl" and leg_rec(fake, second) == (D("3650"), D("3800"), D(50))
    fake.move_price("XAU-USDT", 3640)                                                                # стоп сработал — у позиции не осталось ничего
    assert a.live_order_ids(XAU_SYM) == set() and a.positions() == [] and not a.alive(f"{oid}:sl", set())


# ---------- long/short-режим (multi-mode) ----------
def test_hedge_mode_long_and_short_are_independent_by_order_positions():
    a, fake = hedged()
    assert a.hedge is True
    rl = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    rs = a.open_own(XAU_SYM, "short", 720.0, 4, stop=3700.0, takes=[(3500.0, 100)])
    o_long, o_short = [c["body"] for c in fake.writes(CP + "trade/place-order")]
    assert (o_long["positionSide"], o_long["side"]) == ("long", "buy") and (o_short["positionSide"], o_short["side"]) == ("short", "sell")
    assert {p["side"] for p in fake.bp.values()} == {"long", "short"}
    assert {(p["side"], round(p["size"], 3)) for p in a.positions()} == {("long", 0.1), ("short", 0.2)}
    lev = [c["body"] for c in fake.writes(CP + "account/set-leverage")]
    assert lev == [{"instId": "XAU-USDT", "leverage": "3", "marginMode": "isolated", "positionSide": "long"}, {"instId": "XAU-USDT", "leverage": "4", "marginMode": "isolated", "positionSide": "short"}]
    assert a.close_market(XAU_SYM, "long", 1.0)["closed"] == pytest.approx(0.1) and list(fake.bp) == [rs["entry_order"]]
    assert a.stop_prices(XAU_SYM, "short") == [3700.0] and a.stop_prices(XAU_SYM, "long") == []
    assert rl["entry_order"] not in fake.rec


def test_close_market_without_a_side_in_hedge_mode_does_not_guess_when_both_sides_are_open():
    a, fake = hedged()
    a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    a.open_market(XAU_SYM, "short", 360.0, 3, stop=3700.0)
    res = a.close_market(XAU_SYM, None, 1.0)
    assert res["status"] == "skipped" and len(fake.bp) == 2
    a.close_market(XAU_SYM, "short", 1.0)
    assert a.close_market(XAU_SYM, None, 1.0)["status"] == "sent" and fake.bp == {}                   # осталась одна сторона — закрывается она


def test_net_mode_does_not_send_the_position_side_when_changing_leverage():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 7, stop=3500.0)
    assert fake.writes(CP + "account/set-leverage")[0]["body"] == {"instId": "XAU-USDT", "leverage": "7", "marginMode": "isolated"}


def test_leverage_is_kept_when_the_exchange_refuses_to_change_it_for_a_held_position():
    a, fake = make()
    a.open_market(XAU_SYM, "long", 360.0, 5, stop=3500.0)
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)                                       # плечо 20 по умолчанию «жёстко» занято позицией: остаётся
    assert res["status"] == "sent" and len(fake.bp) == 2


# ---------- лимитный вход ----------
def test_limit_entry_waits_in_the_book_then_the_filled_order_is_the_position_and_gets_protected_by_its_id():
    a, fake = make()
    res = a.place_limit_entry(XAU_SYM, "long", 360.0, 3590.0, 3)
    oid = res["order_id"]
    body = fake.writes(CP + "trade/place-order")[0]["body"]
    assert body == {"instId": "XAU-USDT", "marginMode": "isolated", "positionSide": "net", "side": "buy", "orderType": "limit", "price": "3590", "size": "100"}
    assert a.order_state(oid, XAU_SYM)["status"] == "open" and [o["type"] for o in a.open_orders()] == ["limit"]
    fake.fill_limit(oid)
    st = a.order_state(oid, XAU_SYM)
    assert st["status"] == "filled" and st["filled"] == pytest.approx(0.1) and st["avg"] == 3590.0
    other = a.place_limit_entry(XAU_SYM, "long", 360.0, 3580.0, 3)["order_id"]                          # на тикере уже есть позиция: защита ложится на ЭТОТ вход
    out = a.protect(XAU_SYM, "long", 0.1, 3500.0, [(3700.0, 100)], entry=oid)
    assert out["status"] == "sent" and tp_view(fake, oid) == [("sl", D("3500"), D(100)), ("tp", D("3700"), D(100))] and "warn" not in out
    assert a.cancel_order_id(other, XAU_SYM)["status"] == "sent" and fake.rest == {}
    assert a.cancel_order_id(oid, XAU_SYM)["status"] == "skipped"                                          # исполнен — отменять нечего


def test_protect_without_an_entry_takes_the_position_that_has_no_protection_yet():
    a, fake = make()
    r1 = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    lim = a.place_limit_entry(XAU_SYM, "long", 720.0, 3590.0, 3)["order_id"]
    fake.fill_limit(lim)
    out = a.protect(XAU_SYM, "long", 0.2, 3500.0, [(3700.0, 100)])
    assert out["status"] == "sent" and tp_view(fake, lim)[0][0] == "sl" and len(fake.rec[r1["entry_order"]]) == 1
    assert a.protect(XAU_SYM, "long", 0.2, 3500.0, [(3700.0, 100)])["status"] == "skipped"            # все позиции стороны уже под защитой


def test_a_lost_answer_to_an_order_is_reconciled_with_the_order_the_exchange_really_has():
    a, fake = make()
    fake.drop_response = True
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    assert len(fake.bp) == 1 and res["entry_order"] == next(iter(fake.bp)) and len(fake.writes(CP + "trade/place-order")) == 1      # второй ордер не отправлялся


# ---------- счёт, ордера, сделки, аварийное закрытие ----------
def test_account_orders_and_fills_come_from_the_copy_trading_endpoints():
    a, fake = make()
    a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    a.place_limit_entry(XAU_SYM, "long", 360.0, 3500.0, 3)
    acc = a.account()
    assert acc["equity"] == 1000.0 and acc["free"] == 900.0
    orders = a.open_orders()
    assert sorted(o["type"] for o in orders) == ["limit", "stop", "take"] and all(o["symbol"] == XAU_SYM for o in orders)
    assert [o["amount"] for o in orders if o["type"] == "limit"] == [pytest.approx(0.102)]
    f = a.fills()
    assert len(f) == 1 and f[0]["symbol"] == XAU_SYM and f[0]["amount"] == pytest.approx(0.1) and f[0]["price"] == 3600.0


def test_close_all_cancels_resting_orders_and_closes_every_position():
    a, fake = make()
    a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    a.open_own(XAU_SYM, "short", 360.0, 3, stop=3700.0)
    a.open_own(BTC_SYM, "long", 600.0, 3, stop=59000.0)
    a.place_limit_entry(XAU_SYM, "long", 360.0, 3000.0, 3)
    res = a.close_all()
    assert res["errors"] == [] and len(res["closed"]) == 3 and fake.bp == {} and fake.rec == {} and fake.rest == {} and res["cancelled"] >= 2


def test_panic_closes_a_connected_copy_account(auth_env):
    import app.trading as trading
    from app import manage
    from app.secrets_store import encrypt
    from app.trading import adapters_for
    db = auth_env
    uid = db.check_login("alice", "alice-password")["id"]
    db.set_exchange_account(uid, "blofin", KEY, encrypt(pack_secret(SECRET, PASS, copy=True), db.path), False, None, net="live")
    fake = FakeCopy()
    real = adapter_for(db, uid, "blofin")
    real._transport, real._sleep = fake, NO_SLEEP
    real.open_market(XAU_SYM, "long", 360.0, 2, stop=3500.0)
    r = manage.panic(db, adapters_for(db, uid), uid)
    assert any(c["symbol"] == XAU_SYM for c in r["closed"]) and r["errors"] == [] and fake.bp == {}
    trading.forget_adapter(uid)


# ---------- проверка ключа ----------
def test_verify_accepts_a_trader_key_and_reports_nick_and_mode():
    fake = FakeCopy()
    res = verify_blofin(KEY, SECRET, PASS, "live", base_url=fake.base, transport=fake, sleep=NO_SLEEP, copy=True)
    assert res["copy"] is True and res["nick"] == "BloFin_lead" and res["position_mode"] == "net" and res["account"]["equity"] == 1000.0
    assert {c["path"] for c in fake.calls if not c["path"].startswith("/api/v1/market/")} <= {CP + "account/balance", CP + "account/position-mode", CP + "config", "/api/v1/user/query-apikey"}
    fake.mode = "long_short_mode"
    assert verify_blofin(KEY, SECRET, PASS, "live", base_url=fake.base, transport=fake, sleep=NO_SLEEP, copy=True)["position_mode"] == "hedge"


def test_verify_refuses_an_account_that_is_not_a_lead_trader():
    fake = FakeCopy()
    fake.role = "0"
    with pytest.raises(ValueError, match="не лидер"):
        verify_blofin(KEY, SECRET, PASS, "live", base_url=fake.base, transport=fake, sleep=NO_SLEEP, copy=True)


def test_a_personal_key_is_not_accepted_as_a_copy_key_and_a_copy_key_not_as_personal():
    class Personal(FakeBlofin):
        def __call__(self, method, url, headers, body, timeout):
            if urlsplit(url).path.startswith(CP):
                self.calls.append({"method": method, "path": urlsplit(url).path, "query": {}, "body": None, "headers": dict(headers)})
                return self.err(152404, "forbidden")
            return super().__call__(method, url, headers, body, timeout)
    p = Personal()
    with pytest.raises(ValueError, match="не разрешена"):
        verify_blofin(KEY, SECRET, PASS, "live", base_url=p.base, transport=p, sleep=NO_SLEEP, copy=True)
    lead = FakeCopy()
    with pytest.raises(ValueError, match="не разрешена"):
        verify_blofin(KEY, SECRET, PASS, "live", base_url=lead.base, transport=lead, sleep=NO_SLEEP, copy=False)


def test_the_label_and_description_say_copy_trading_only_for_copy_accounts():
    a, _ = make()
    assert a.describe()["copy"] is True and a.describe()["net"] == "live" and BlofinAdapter(KEY, SECRET, "live", passphrase=PASS).describe()["copy"] is False


@pytest.mark.parametrize("shape", ["empty", "noid"])
def test_an_accepted_order_without_an_id_in_the_answer_is_found_on_the_exchange_and_protected(shape):
    a, fake = make()
    fake.no_order_id = shape
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    assert len(fake.bp) == 1 and res["entry_order"] == next(iter(fake.bp)) and len(fake.writes(CP + "trade/place-order")) == 1      # второй ордер не отправлялся
    assert tp_view(fake, res["entry_order"]) and [v[0] for v in tp_view(fake, res["entry_order"])] == ["sl", "tp"]                    # позиция сразу под защитой


def test_an_accepted_order_without_an_id_that_cannot_be_found_says_the_position_may_be_open():
    a, fake = make()
    fake.no_order_id = "empty"
    fake.hist.clear()
    orig = fake.open_position

    def open_and_forget(oid, b, price):                                                       # биржа ордер приняла, но ни в истории, ни в позициях по ордерам его не видно
        orig(oid, b, price)
        fake.hist.clear()
        fake.bp.clear()
    fake.open_position = open_and_forget
    with pytest.raises(ExchangeError) as e:
        a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    assert "не вернул его идентификатор" in str(e.value) and "без стопа" in str(e.value) and len(fake.writes(CP + "trade/place-order")) == 1


def test_an_order_without_an_id_is_found_among_positions_when_the_history_does_not_show_it():
    a, fake = make()
    fake.no_order_id = "empty"
    orig = fake.open_position

    def open_without_history(oid, b, price):                                                  # ордер исполнился позицией, но в истории ордеров его пока нет
        orig(oid, b, price)
        fake.hist.clear()
    fake.open_position = open_without_history
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    assert res["entry_order"] == next(iter(fake.bp)) and len(fake.bp) == 1 and tp_view(fake, res["entry_order"])


def test_the_new_position_is_found_by_the_difference_even_when_the_exchange_clock_and_history_say_nothing():
    a, fake = make()
    first = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)                              # уже есть позиция той же стороны и того же размера
    fake.no_order_id = "empty"
    orig = fake.open_position

    def open_with_odd_time(oid, b, price):                                                    # время у позиции «не то», история пуста: по размеру и времени новую не отличить
        orig(oid, b, price)
        fake.hist.clear()
        fake.bp[oid]["t"] = "1000"
    fake.open_position = open_with_odd_time
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    assert len(fake.bp) == 2 and res["entry_order"] != first["entry_order"] and res["entry_order"] in fake.bp
    assert tp_view(fake, res["entry_order"]) and tp_view(fake, first["entry_order"])             # у каждой позиции своя защита, старая не тронута
    assert len(fake.writes(CP + "trade/place-order")) == 2


def test_two_new_positions_at_once_are_not_guessed():
    a, fake = make()
    fake.no_order_id = "empty"
    orig = fake.open_position
    state = {"n": 0}

    def open_two(oid, b, price):                                                              # одновременно появилась ещё одна позиция той же стороны и размера (не наша)
        orig(oid, b, price)
        orig(fake.new_id(), b, price)
        fake.hist.clear()
        for p in fake.bp.values():
            p["t"] = "1000"
        state["n"] += 1
    fake.open_position = open_two
    with pytest.raises(ExchangeError) as e:
        a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    assert "без стопа" in str(e.value) and state["n"] == 1 and len(fake.writes(CP + "trade/place-order")) == 1


# ---------- проба API (tools/blofin_copy_probe.py) ----------
def probe_on(fake):
    from tools.blofin_copy_probe import Probe
    lines = []
    return Probe(KEY, SECRET, PASS, base_url=fake.base, transport=fake, out=lines.append), lines


def test_the_probe_default_run_places_a_far_limit_order_cancels_it_and_never_prints_the_secret():
    from tools.blofin_copy_probe import run
    fake = FakeCopy()
    p, lines = probe_on(fake)
    assert run(p, "XAU-USDT") == 0
    text = "\n".join(lines)
    assert not fake.rest and not fake.bp and "РЫНОЧНЫЙ" not in text and "ЛИМИТНЫЙ" in text and "отмена ордера" in text
    assert SECRET not in text and PASS not in text and KEY not in text
    assert [c["path"].rsplit("/", 1)[1] for c in fake.calls if c["method"] == "POST"] == ["place-order", "cancel-order"]


def test_the_probe_market_run_needs_a_confirmation_and_closes_what_it_opened():
    from tools.blofin_copy_probe import run
    fake = FakeCopy()
    p, lines = probe_on(fake)
    assert run(p, "XAU-USDT", market=True, tpsl=True, confirm=lambda t: False) == 0
    assert not [c for c in fake.calls if c["body"] and c["body"].get("orderType") == "market"] and not fake.bp         # без «yes» рыночный ордер не уходит
    p, lines = probe_on(fake)
    assert run(p, "XAU-USDT", market=True, tpsl=True, confirm=lambda t: True) == 0
    text = "\n".join(lines)
    assert not fake.bp and not fake.rec and not fake.rest                                                              # позиция закрыта, TP/SL и ордера сняты
    assert "5. ТЕЙК" in text and "6. снятие" in text and "7. закрытие" in text and SECRET not in text


def test_the_probe_finds_the_position_when_the_answer_has_no_id():
    from tools.blofin_copy_probe import run
    fake = FakeCopy()
    fake.no_order_id = "empty"
    p, lines = probe_on(fake)
    assert run(p, "XAU-USDT", market=True, confirm=lambda t: True) == 0
    assert not fake.bp and "новых позиций: 1" in "\n".join(lines)


@pytest.mark.parametrize("shape", [None, "doc"])
def test_the_order_id_is_read_from_the_live_answer_and_from_the_documented_one_without_any_search(shape):
    a, fake = make()
    fake.no_order_id = shape                                                                   # None — как отвечает живая биржа ({"orderId": …} без data), doc — как в документации
    events = []
    a._log = lambda event, level="info", **f: events.append(event)
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    assert res["entry_order"] == next(iter(fake.bp)) and "order_no_id" not in events and "order_reconciled" not in events
    assert tp_view(fake, res["entry_order"])


# ---------- размер стопа «на всю позицию»: явный, «-1» биржа не принимает (200051) ----------
def tpsl_sizes(fake):
    return [c["body"]["size"] for c in fake.writes(CP + "trade/place-tpsl-by-order")]


def test_every_record_goes_out_with_the_explicit_leg_size_and_minus_one_is_never_sent():
    a, fake = make()
    fake.accept_whole = True                                                                                            # даже если бы биржа «-1» принимала, бот его не шлёт
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    assert tpsl_sizes(fake) == ["50", "50"]                                                                             # размер записи — размер её ноги
    first, second = legs(res["entry_order"])
    a.set_stop(XAU_SYM, "long", 3520.0)
    a.cancel_ids(XAU_SYM, [f"{first}:tp:3700"])
    assert "-1" not in tpsl_sizes(fake)


def test_a_record_after_a_partial_close_covers_only_what_is_left():
    a, fake = make()
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 100)])
    oid = res["entry_order"]
    a.close_amount(XAU_SYM, "long", 0.02, entry=oid)                                                       # закрыто 20 из 100 контрактов
    assert fake.bp[oid]["avail"] == 80 and leg_rec(fake, oid) == (D("3500"), D("3700"), D(80))          # запись сжата до остатка: биржа не должна держать больше позиции
    assert a.cancel_ids(XAU_SYM, [f"{oid}:tp:3700"]) == 1
    assert leg_rec(fake, oid) == (D("3500"), None, D(80))                                                  # оставшийся стоп — на остаток (80), а не на прежние 100
    r = a.own_stop(XAU_SYM, "long", 0.08, 3520.0, entry=oid)
    assert r["status"] == "sent" and leg_rec(fake, oid) == (D("3520"), None, D(80))


def test_close_amount_walks_the_legs_of_a_split_entry_and_shrinks_the_record_of_the_partly_closed_one():
    a, fake = make()
    res = a.open_own(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    first, second = legs(res["entry_order"])
    out = a.close_amount(XAU_SYM, "long", 0.07, entry=res["entry_order"])
    assert out["status"] == "sent" and out["closed"] == pytest.approx(0.07) and list(fake.bp) == [second] and fake.bp[second]["avail"] == 30
    assert first not in fake.rec and leg_rec(fake, second) == (D("3500"), D("3800"), D(30))                # закрытая нога ушла вместе с записью, у второй запись по остатку
    assert a.close_amount(XAU_SYM, "long", 0.03, entry=res["entry_order"])["closed"] == pytest.approx(0.03) and fake.bp == {}
    assert a.close_amount(XAU_SYM, "long", 0.03, entry=res["entry_order"])["status"] == "skipped"


def test_if_one_leg_cannot_be_protected_every_leg_of_the_entry_is_closed_and_its_records_removed():
    a, fake = make()
    real = fake.p_trade_place_tpsl_by_order
    fake.p_trade_place_tpsl_by_order = lambda q, b: fake.err(152005, "down") if b.get("tpTriggerPrice") == "3800" else real(q, b)               # первая нога встала, вторая — нет
    with pytest.raises(ExchangeError) as e:
        a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    assert "стоп/тейки не поставлены" in str(e.value) and "позиции закрыты" in str(e.value) and not fake.bp and not fake.rec


def test_a_tail_without_a_take_becomes_its_own_stop_only_leg_when_the_shares_are_below_a_hundred_percent():
    a, fake = make()
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 60)])
    first, tail = legs(res["entry_order"])
    assert leg_rec(fake, first) == (D("3500"), D("3700"), D(60)) and leg_rec(fake, tail) == (D("3500"), None, D(40))
    assert [(o["kind"], o["id"]) for o in res["orders"]] == [("stop", f"{res['entry_order']}:sl"), ("take", f"{first}:tp:3700")]


def test_without_takes_the_entry_is_one_order_with_a_stop_only_record():
    a, fake = make()
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0)
    assert "+" not in res["entry_order"] and leg_rec(fake, res["entry_order"]) == (D("3500"), None, D(100)) and len(fake.writes(CP + "trade/place-order")) == 1


def test_if_a_later_leg_is_refused_the_opened_legs_stay_protected_and_the_shortfall_is_reported():
    a, fake = make()
    real, n = fake.p_trade_place_order, {"i": 0}

    def second_refused(q, b):
        n["i"] += 1
        return fake.item_err(152005, "no margin") if n["i"] == 2 else real(q, b)
    fake.p_trade_place_order = second_refused
    res = a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    (leg,) = fake.bp
    assert res["entry_order"] == leg and "исполнено 50 из 100" in res["note"] and leg_rec(fake, leg) == (D("3500"), D("3700"), D(50))
    assert res["amount"] == pytest.approx(0.05) and [o["kind"] for o in res["orders"]] == ["stop", "take"]


def test_a_refused_first_leg_is_a_plain_failure_and_nothing_is_left():
    a, fake = make()
    fake.fail_order = (152005, "no margin")
    with pytest.raises(ExchangeError):
        a.open_market(XAU_SYM, "long", 360.0, 3, stop=3500.0, takes=[(3700.0, 50), (3800.0, 50)])
    assert fake.bp == {} and fake.rec == {}


def test_alive_counts_a_multi_leg_stop_as_standing_while_any_leg_still_has_one():
    live = BlofinCopyAdapter.alive
    assert live("1+2:sl", {"2:sl"}) and live("1+2:sl", {"1:sl", "2:sl"}) and not live("1+2:sl", {"2:tp:3800"}) and not live("1+2:sl", set())
    assert live("1:tp:3700", {"1:tp:3700"}) and not live("1:tp:3700", {"1:sl"}) and live("5:sl", {"5:sl"}) and not live("5:sl", set())


# ---------- матрица возможностей TP/SL (tools/blofin_copy_probe.py --matrix) ----------
def matrix_on(fake):
    from tools.blofin_copy_probe import matrix
    lines = []
    p = probe_on(fake)[0]
    p.out = lines.append
    return matrix, p, lines


@pytest.mark.parametrize("model", ["free", "one", "pool"])
def test_the_matrix_reports_what_the_exchange_took_and_refused_and_cleans_up(model):
    fake = FakeCopy()
    fake.tpsl_model = model
    matrix, p, lines = matrix_on(fake)
    assert matrix(p, "XAU-USDT", confirm=lambda t: True) == 0
    text = "\n".join(lines)
    summary = text.split("СВОДКА")[1]
    assert not fake.bp and not fake.rec and not fake.rest and SECRET not in text and PASS not in text
    refused = [l for l in summary.splitlines() if "ОТКАЗ 200108" in l]
    labels = " ".join(refused)
    if model == "free":
        assert not refused
    elif model == "one":
        assert "A2." in labels and "A4." in labels and "C1б." in labels and "C3б." in labels
    else:                                                                                                       # сумма размеров: тейк после стопа на всю позицию и «лишние» записи — отказ, части позиции — нет
        assert "A2." in labels and "A4." in labels and "C2." in labels and "C4." in labels
        assert "C1б." not in labels and "C3б." not in labels


def test_the_matrix_needs_a_confirmation_and_sends_no_order_without_it():
    fake = FakeCopy()
    matrix, p, lines = matrix_on(fake)
    assert matrix(p, "XAU-USDT", confirm=lambda t: False) == 0
    assert not fake.writes() and "Отменено" in "\n".join(lines)


# ---------- TP/SL «по контракту» (tools/blofin_copy_probe.py --matrix-contract) ----------
def test_the_contract_matrix_runs_every_step_cleans_up_and_prints_a_summary():
    from tools.blofin_copy_probe import matrix_contract
    fake = FakeCopy()
    p, lines = probe_on(fake)
    assert matrix_contract(p, "XAU-USDT", confirm=lambda t: True) == 0
    text = "\n".join(lines)
    summary = text.split("СВОДКА")[1]
    assert not fake.bp and not fake.rec and not fake.rest and not fake.crec and SECRET not in text and PASS not in text
    for label in ("D1.", "D2.", "D3.", "D4.", "D5.", "D6.", "D7.", "D8.", "D9.", "D10.", "D11.", "D12.", "K1.", "K2.", "K3.", "K8.", "K9.", "K10."):
        assert label in summary
    assert "D4. снять ОДИН тейк по algoId" in summary                                                            # тейк снимается по своему algoId, остальные записи остаются
    cancelled = [c["body"]["algoId"] for c in fake.writes(CP + "trade/cancel-tpsl-by-contract")]
    assert cancelled and len(set(cancelled)) == len(cancelled)                                                    # каждая запись снята ровно один раз


def test_the_contract_matrix_wont_start_next_to_existing_positions_records_or_without_a_yes():
    from tools.blofin_copy_probe import matrix_contract
    fake = FakeCopy()
    p, lines = probe_on(fake)
    assert matrix_contract(p, "XAU-USDT", confirm=lambda t: False) == 0 and not fake.writes() and "Отменено" in "\n".join(lines)
    fake = FakeCopy()
    fake.crec["7"] = {"algoId": "7", "instId": "XAU-USDT"}
    p, lines = probe_on(fake)
    assert matrix_contract(p, "XAU-USDT", confirm=lambda t: True) == 2 and not fake.writes() and "не начнёт" in "\n".join(lines)
