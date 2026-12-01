"""Рынки HIP-3 Hyperliquid (dex xyz: GOLD, SILVER, CL, SP500, XYZ100) в адаптере: имя рынка в ccxt, позиции и ордера в общих списках (без параметра dex ccxt их не отдаёт),
проверка контракта, вход со стопом и тейками, закрытие и «аварийная остановка». Биржа подменена ответами Info API без сети (формат — из документации ccxt)."""
import ccxt
import pytest

from app.manage import preflight_open
from app.trading import ExchangeError, HyperliquidAdapter

WALLET, KEY = "0x" + "1" * 40, "0x" + "2" * 64


def asset_ctx(px):
    return {"markPx": str(px), "midPx": str(px), "oraclePx": str(px), "funding": "0.0001", "openInterest": "10", "dayNtlVlm": "1", "prevDayPx": str(px)}


class Info:
    """Ответы Info API: основной dex (BTC) и dex xyz (GOLD, XYZ100); позиции и ордера dex xyz видны только по запросу с dex."""

    def __init__(self):
        self.positions = [{"position": {"coin": "xyz:GOLD", "szi": "0.25", "entryPx": "4000", "leverage": {"type": "isolated", "value": 10}, "liquidationPx": "3700", "marginUsed": "100",
                                         "positionValue": "1000", "unrealizedPnl": "1.5", "returnOnEquity": "0.0", "maxLeverage": 20}, "type": "oneWay"}]
        self.orders = [{"coin": "xyz:GOLD", "side": "A", "limitPx": "4040", "sz": "0.25", "oid": 77, "timestamp": 1, "origSz": "0.25", "reduceOnly": True, "orderType": "Limit", "isTrigger": False,
                        "triggerPx": "0.0", "isPositionTpsl": False, "triggerCondition": "N/A", "tif": "Gtc", "cloid": None}]
        self.requests = []

    def __call__(self, request):
        self.requests.append(dict(request))
        kind, dex = request.get("type"), request.get("dex")
        if kind == "perpDexs":
            return [None, {"name": "xyz", "fullName": "XYZ", "deployer": "0x1"}]
        if kind == "metaAndAssetCtxs":
            if dex == "xyz":
                return [{"universe": [{"name": "xyz:GOLD", "szDecimals": 3, "maxLeverage": 20, "onlyIsolated": True}, {"name": "xyz:XYZ100", "szDecimals": 3, "maxLeverage": 20, "onlyIsolated": True}],
                         "collateralToken": 0}, [asset_ctx(4000.5), asset_ctx(25000)]]
            return [{"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]}, [asset_ctx(90000)]]
        if kind in ("spotMetaAndAssetCtxs", "spotMeta"):
            tokens = [{"name": "USDC", "szDecimals": 8, "weiDecimals": 8, "index": 0, "tokenId": "0x6d1e7cde53ba9467b783cb7c530ce054", "isCanonical": True, "evmContract": None, "fullName": None}]
            return [{"tokens": tokens, "universe": []}, []] if kind == "spotMetaAndAssetCtxs" else {"tokens": tokens, "universe": []}
        if kind == "clearinghouseState":
            return {"assetPositions": self.positions if dex == "xyz" else [], "marginSummary": {"accountValue": "1000", "totalMarginUsed": "100"},
                    "crossMarginSummary": {"accountValue": "1000", "totalMarginUsed": "0"}, "withdrawable": "900", "time": 1}
        if kind in ("frontendOpenOrders", "openOrders"):
            return self.orders if dex == "xyz" else []
        return {}


@pytest.fixture()
def hl():
    info = Info()
    ex = ccxt.hyperliquid({"walletAddress": WALLET, "privateKey": KEY})
    ex.publicPostInfo = lambda request: info(request)
    ex.fetch_ticker = lambda symbol, params={}: {"last": 4000.5}
    ex.orders, ex.leverage = [], []
    ex.create_order = lambda symbol, type_, side, amount, price=None, params={}: ex.orders.append((symbol, type_, side, amount, price, dict(params))) or {"id": f"o{len(ex.orders)}"}
    ex.set_leverage = lambda lev, symbol=None, params={}: ex.leverage.append((lev, symbol, dict(params))) or {}
    cancelled = []
    ex.cancel_order = lambda oid, symbol=None, params={}: cancelled.append((oid, symbol)) or setattr(info, "orders", [o for o in info.orders if str(o["oid"]) != str(oid)]) or {}
    ex.cancelled = cancelled
    ex.load_markets()                                                        # настоящий адаптер загружает рынки при первом обращении к бирже
    adapter = HyperliquidAdapter(WALLET, KEY, testnet=False, exchange=ex)
    adapter.info = info
    return adapter


def test_hip3_markets_are_named_like_the_tickers_table_expects(hl):
    ex = hl._x()
    ex.load_markets()
    assert "XYZ-GOLD/USDC:USDC" in ex.symbols and "XYZ-XYZ100/USDC:USDC" in ex.symbols
    assert hl.hl_symbol("XYZ-GOLD/USDT:USDT") == "XYZ-GOLD/USDC:USDC"


def test_positions_and_orders_of_the_hip3_dex_are_in_the_account_lists(hl, monkeypatch):
    rows = hl.positions()
    assert [(p["symbol"], p["side"], p["size"], p["entry"]) for p in rows] == [("XYZ-GOLD/USDC:USDC", "long", 0.25, 4000.0)]
    assert [o["symbol"] for o in hl.open_orders()] == ["XYZ-GOLD/USDC:USDC"]
    assert {r.get("dex") for r in hl.info.requests if r["type"] == "clearinghouseState"} >= {None, "xyz"}
    monkeypatch.setenv("HL_HIP3_DEXES", "")                                  # опрос HIP-3 выключен: поведение как раньше
    assert hl.positions() == []


def test_the_pre_entry_check_sees_a_hip3_position(hl):
    assert preflight_open(hl, "XYZ-GOLD/USDT:USDT", "long", False)["skip"].startswith("на бирже уже есть позиция long по XYZ-GOLD")
    assert preflight_open(hl, "XYZ-GOLD/USDT:USDT", "short", False) == {"close_first": "long"}
    assert preflight_open(hl, "XYZ-XYZ100/USDT:USDT", "long", False) == {}


def test_symbol_check_reports_the_contract_price_and_leverage_limit(hl):
    ok = hl.check_symbol("XYZ-GOLD/USDT:USDT")
    assert ok["ok"] is True and ok["symbol"] == "XYZ-GOLD/USDC:USDC" and ok["max_leverage"] == 20 and ok["price"] == 4000.5
    bad = hl.check_symbol("XYZ-NOPE/USDT:USDT")
    assert bad["ok"] is False and "XYZ-NOPE/USDC:USDC" in bad["note"]
    assert hl.last_price("XYZ-GOLD/USDT:USDT") == 4000.5


def test_entry_places_isolated_leverage_a_stop_and_takes(hl):
    ex = hl._x()
    res = hl.open_market("XYZ-GOLD/USDT:USDT", "long", 1000.0, 10.0, stop=3960.0, takes=[(4040.0, 100.0)])
    assert res["status"] == "sent" and res["symbol"] == "XYZ-GOLD/USDC:USDC"
    assert ex.leverage == [(10, "XYZ-GOLD/USDC:USDC", {"marginMode": "isolated"})]
    kinds = [(o[1], o[2], o[5].get("reduceOnly"), o[5].get("stopLossPrice")) for o in ex.orders]
    assert kinds == [("market", "buy", None, None), ("market", "sell", True, 3960.0), ("limit", "sell", True, None)]


def test_close_all_reaches_the_hip3_position_and_its_orders(hl):
    ex = hl._x()
    out = hl.close_all()
    assert [(c["symbol"], c["side"]) for c in out["closed"]] == [("XYZ-GOLD/USDC:USDC", "long")] and out["errors"] == []
    assert ex.orders[-1][1:3] == ("market", "sell") and ex.orders[-1][5].get("reduceOnly") is True
    assert [(str(o), s) for o, s in ex.cancelled] == [("77", "XYZ-GOLD/USDC:USDC")]                                   # висящие ордера снимаются, в том числе по HIP-3


def test_clear_orders_cancels_leftover_reduce_only_orders(hl):
    ex = hl._x()
    assert hl.clear_orders("XYZ-GOLD/USDT:USDT", "long") == 1
    assert [(str(o), s) for o, s in ex.cancelled] == [("77", "XYZ-GOLD/USDC:USDC")]


def test_too_small_an_order_is_refused_in_plain_words(hl):
    with pytest.raises(ExchangeError, match="меньше минимального"):
        hl.open_market("XYZ-GOLD/USDT:USDT", "long", 3.0, 10.0)
