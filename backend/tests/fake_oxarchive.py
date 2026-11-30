"""Поддельный 0xArchive и Hyperliquid для тестов обновления базы TradFi: httpx.MockTransport, без сети. Время — своё (clock), данные строятся по нему."""
import json
import math
from datetime import datetime, timezone

import httpx


def iso(sec, ms=True):
    return datetime.fromtimestamp(sec, timezone.utc).isoformat(timespec="milliseconds" if ms else "seconds").replace("+00:00", "Z")


def price(t):
    """Цена по времени: гладкая и детерминированная, чтобы свечи и стакан были согласованы."""
    return 4000 + 5 * math.sin(t / 5000)


class Fake:
    def __init__(self, coin="xyz:GOLD", now=0, step=60.0, lag=0.0):
        self.coin, self.now, self.step, self.lag = coin, now, step, lag
        self.calls = []                     # (путь, параметры)
        self.status = {}                    # вид запроса (candles / history / l4 / hl) -> код ответа вместо данных
        self.error_code = {}                # вид запроса -> error_code в теле ответа
        self.holes = []                     # [(от, до)] — снимки в этих промежутках сервис не хранит
        self.l4_checkpoint = None           # смещение контрольной точки L4 от минуты (сек)
        self.l4_empty = set()               # минуты L4, по которым «нет данных»
        self.credits = 1000

    # ---------- данные ----------
    def snapshots(self, after, until):
        """Времена снимков истории стакана (раз в step секунд со сдвигом 17.4 с) в (after, until]."""
        first = math.floor(after / self.step) * self.step + 17.4
        t = first
        while t <= until - self.lag:
            if t > after and not any(a <= t <= b for a, b in self.holes):
                yield round(t, 3)
            t += self.step

    def book_item(self, taken, levels=120, truncated=False):
        mid = price(taken)
        step = 3.0
        bids = [{"px": round(mid - 0.05 - i * step, 2), "sz": round(1 + (i * 7 % 5) * 0.3, 4), "n": 2} for i in range(levels)]
        asks = [{"px": round(mid + 0.05 + i * step, 2), "sz": round(0.8 + (i * 3 % 5) * 0.3, 4), "n": 2} for i in range(levels)]
        extra = 2000 if truncated else 0
        return {"timestamp": iso(taken), "bids": bids, "asks": asks, "bid_levels": levels + extra, "ask_levels": levels + extra, "mid_price": mid}

    def l4_data(self, minute):
        mid = price(minute)
        bids = [{"price": round(mid - 0.05 - i * 2.5, 2), "size": round(1 + (i % 4) * 0.5, 4)} for i in range(260)]
        asks = [{"price": round(mid + 0.05 + i * 2.5, 2), "size": round(1 + (i % 3) * 0.5, 4)} for i in range(260)]
        data = {"bids": bids, "asks": asks, "bid_count": len(bids), "ask_count": len(asks)}
        if self.l4_checkpoint is not None:
            data["checkpoint_timestamp"] = iso(minute - self.l4_checkpoint)
        return data

    # ---------- HTTP ----------
    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def handler(self, request):
        url, path = str(request.url), request.url.path
        params = dict(request.url.params)
        kind = "hl" if "hyperliquid.xyz" in url else "l4" if path.endswith("/l4") else "history" if path.endswith("/l2/history") else "candles"
        self.calls.append((kind, params))
        if kind in self.status:
            body = {"error_code": self.error_code.get(kind)} if kind in self.error_code else {}
            return httpx.Response(self.status[kind], json=body)
        headers = {"x-credits-remaining": str(self.credits)}
        if kind == "hl":
            body = json.loads(request.content)["req"]
            lo, hi = body["startTime"] / 1000, body["endTime"] / 1000
            return httpx.Response(200, json=[{"t": int(t * 1000), "T": int(t * 1000) + 59999, "o": str(price(t)), "h": str(price(t) + 0.2), "l": str(price(t) - 0.2), "c": str(price(t + 30)),
                                              "v": "1.5", "n": 4} for t in self.candle_times(lo, hi)], headers=headers)
        if kind == "candles":
            lo, hi = int(params["start"]) / 1000, int(params["end"]) / 1000
            times = list(self.candle_times(lo, hi))
            cursor = int(params["cursor"]) / 1000 if "cursor" in params else None
            if cursor is not None:
                times = [t for t in times if t > cursor]
            limit = int(params.get("limit", 10000))
            page, more = times[:limit], len(times) > limit
            data = [{"timestamp": iso(t, ms=False), "open": price(t), "high": price(t) + 0.2, "low": price(t) - 0.2, "close": price(t + 30), "volume": 1.5, "trade_count": 4} for t in page]
            meta = {"count": len(page), "has_more": more}
            if page:
                meta["next_cursor"] = str(int(page[-1] * 1000))
            return httpx.Response(200, json={"success": True, "data": data, "meta": meta}, headers=headers)
        if kind == "history":
            lo, hi = int(params["start"]) / 1000, int(params["end"]) / 1000
            cursor = int(params["cursor"]) / 1000 if "cursor" in params else None
            times = [t for t in self.snapshots(lo - 120 if cursor is None else cursor, hi) if (t >= lo if cursor is None else t > cursor)]
            limit = int(params.get("limit", 100))
            page, more = times[:limit], len(times) > limit
            meta = {"count": len(page), "has_more": more}
            if page:
                meta["next_cursor"] = str(int(round(page[-1] * 1000)))
            return httpx.Response(200, json={"success": True, "data": [self.book_item(t) for t in page], "meta": meta}, headers=headers)
        if kind == "l4":
            minute = int(params["timestamp"]) // 1000
            if minute in self.l4_empty:
                return httpx.Response(404, json={"error_code": "not_found"})
            return httpx.Response(200, json={"success": True, "data": self.l4_data(minute)}, headers=headers)
        raise AssertionError(url)

    def candle_times(self, lo, hi):
        t = math.ceil(lo / 60) * 60
        while t <= hi and t <= self.now:                   # свеча, открывшаяся в t, есть у сервиса, как только началась (незакрытая — частичная)
            yield t
            t += 60
