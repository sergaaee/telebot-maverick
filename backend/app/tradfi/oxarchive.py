"""Запросы к 0xArchive (свечи, история стакана, L4) и к публичному API Hyperliquid (свечи) для обновления базы режима TradFi.
Адреса и разбор ответов — как в tradfi_smart (download/candles.py, minute_book.py, l4_book.py)."""
import time
from datetime import datetime, timezone

import httpx

from . import bookmath

OX = "https://api.0xarchive.io/v1/hyperliquid"
HL_URL = "https://api.hyperliquid.xyz/info"
CANDLE_SECONDS = 60          # обновляются только минутные свечи: старшие таймфреймы фильтр тренда собирает из них сам
OX_PAGE = 10_000             # свечей за запрос 0xArchive
HL_MAX = 5000                # столько последних свечей отдаёт публичный API Hyperliquid
HISTORY_PAGE = 100           # снимков истории стакана за запрос (больше сервис не отдаёт)
ATTEMPTS = 6
# отказы, после которых продолжать бессмысленно: ключ не принят, кончились кредиты, период вне тарифа
FATAL = {"insufficient_credits", "history_window_exceeded", "historical_depth_exceeded", "request_range_exceeded", "historical_range_exceeded"}


class Stop(Exception):
    """Дальше качать нельзя: не принят ключ, кончились кредиты или период вне тарифа."""


def namespace_url(coin, kind):
    """Адрес раздела 0xArchive для монеты: «xyz:GOLD» — рынок HIP-3, обычные перпы (BTC) — основной."""
    return f"{OX}/{'hip3/' if ':' in coin else ''}{kind}/{coin}"


class Archive:
    """Клиент 0xArchive. client — httpx.Client (в тестах с MockTransport), sleep — пауза между повторами."""

    def __init__(self, key, client=None, sleep=time.sleep):
        self.key = key
        self.client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
        self.sleep = sleep
        self.credits = None          # остаток кредитов по последнему ответу

    def _headers(self):
        return {"X-API-Key": self.key, "Accept-Encoding": "gzip"}

    def get(self, url, params):
        """JSON ответа или None, если данных нет (not_found). Повторяет при лимите и ошибках сервиса; Stop — когда повторять бессмысленно."""
        error = ""
        for attempt in range(ATTEMPTS):
            try:
                r = self.client.get(url, params=params, headers=self._headers())
            except httpx.HTTPError as e:
                error = f"{type(e).__name__}: {str(e)[:150]}"
                self.sleep(2 + 2 * attempt)
                continue
            self.credits = r.headers.get("x-credits-remaining") or self.credits
            if r.is_success:
                try:
                    return r.json()
                except ValueError:
                    error = "ответ не JSON"
                    self.sleep(2 + 2 * attempt)
                    continue
            try:
                body = r.json()
            except ValueError:
                body = {}
            code = body.get("error_code") if isinstance(body, dict) else None
            error = f"HTTP {r.status_code}: {r.text[:200]}".replace(self.key, "<ключ>")
            if code == "not_found":
                return None
            if r.status_code == 401 or code in FATAL:
                raise Stop(error)
            if r.status_code != 429 and r.status_code < 500:
                break                      # повтор того же запроса ничего не изменит
            self.sleep(float((body.get("retry_after") if isinstance(body, dict) else None) or r.headers.get("Retry-After") or 2 + 2 * attempt))
        raise RuntimeError(error)

    # ---------- свечи ----------
    def candles(self, coin, start, end):
        """Минутные свечи [start, end] (секунды Unix) по возрастанию: [{open_ts, close_ts, open, high, low, close, volume, trades}]. Незакрытые отсекает вызывающий."""
        params = {"interval": "1m", "start": int(start * 1000), "end": int(end * 1000), "limit": OX_PAGE}
        out = []
        while True:
            body = self.get(namespace_url(coin, "candles"), params)
            if body is None:
                return out
            for x in body.get("data") or []:
                opened = int(bookmath.moment(x["timestamp"]))
                out.append({"open_ts": opened, "close_ts": opened + CANDLE_SECONDS, "open": float(x["open"]), "high": float(x["high"]), "low": float(x["low"]),
                            "close": float(x["close"]), "volume": _float(x.get("volume")), "trades": _int(x.get("trade_count"))})
            cursor = (body.get("meta") or {}).get("next_cursor")
            if not cursor or cursor == params.get("cursor") or not (body.get("meta") or {}).get("has_more", True):
                return out
            params = {**params, "cursor": cursor}

    # ---------- история стакана ----------
    def history_pages(self, coin, after, until):
        """Снимки стакана строго между after и until (секунды Unix) постранично: (элементы страницы, последняя ли страница)."""
        params = {"start": int(after * 1000) + 1, "end": int(until * 1000), "limit": HISTORY_PAGE}
        url = namespace_url(coin, "orderbook") + "/l2/history"
        while True:
            body = self.get(url, params)
            if body is None:
                yield [], True
                return
            cursor = (body.get("meta") or {}).get("next_cursor")
            final = not cursor or cursor == params.get("cursor")
            yield body.get("data") or [], final
            if final:
                return
            params = {**params, "cursor": cursor}

    # ---------- L4 ----------
    def l4(self, coin, minute):
        """Стакан по всем заявкам на начало минуты (секунды UTC). Результат: kind — ok / empty (минута готова), rate (лимит тарифа), server / network / bad (повторить),
        fatal (остановиться); row — строка bookmath.l4_row (у empty — None); checkpoint — время контрольной точки сервиса, от которой собран стакан."""
        result = {"minute": minute, "kind": "network", "row": None, "message": "", "wait": None, "checkpoint": None}
        try:
            r = self.client.get(namespace_url(coin, "orderbook") + "/l4", params={"timestamp": minute * 1000}, headers=self._headers(), timeout=httpx.Timeout(90.0, connect=10.0))
        except httpx.HTTPError as e:
            result["message"] = f"{type(e).__name__}: {str(e)[:150]}".replace(self.key, "<ключ>")
            return result
        self.credits = r.headers.get("x-credits-remaining") or self.credits
        try:
            answer = r.json()
        except ValueError:
            answer = {}
        if r.is_success:
            data = (answer or {}).get("data") or {}
            if data.get("checkpoint_timestamp"):
                result["checkpoint"] = bookmath.moment(data["checkpoint_timestamp"])
            try:
                row = bookmath.l4_row(minute, data)
            except (KeyError, TypeError, ValueError) as e:
                result["kind"], result["message"] = "bad", f"разбор ответа L4: {type(e).__name__}: {e}"
                return result
            result.update(kind="ok" if row else "empty", row=row)
            return result
        code = answer.get("error_code") if isinstance(answer, dict) else None
        result["message"] = f"HTTP {r.status_code}: {r.text[:200]}".replace(self.key, "<ключ>")
        delay = (answer.get("retry_after") if isinstance(answer, dict) else None) or r.headers.get("Retry-After")
        result["wait"] = float(delay) if delay else None
        if code == "not_found":
            result["kind"] = "empty"
        elif r.status_code == 401 or code in FATAL:
            result["kind"] = "fatal"
        elif r.status_code == 429:
            result["kind"] = "rate"
        else:
            result["kind"] = "server" if r.status_code >= 500 else "bad"
        return result


def _float(v):
    return None if v in (None, "") else float(v)


def _int(v):
    return None if v in (None, "") else int(v)


def hyperliquid_candles(coin, start, end, client=None):
    """Минутные свечи из публичного API Hyperliquid (бесплатно, но только последние HL_MAX): тот же вид, что у Archive.candles."""
    client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
    query = {"coin": coin, "interval": "1m", "startTime": int(start * 1000), "endTime": int(end * 1000)}
    r = client.post(HL_URL, json={"type": "candleSnapshot", "req": query})
    r.raise_for_status()
    out = []
    for x in r.json():
        opened = int(x["t"] // 1000)
        out.append({"open_ts": opened, "close_ts": opened + CANDLE_SECONDS, "open": float(x["o"]), "high": float(x["h"]), "low": float(x["l"]), "close": float(x["c"]),
                    "volume": _float(x.get("v")), "trades": _int(x.get("n"))})
    return out


def utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)
