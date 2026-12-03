"""Журнал медленного: сколько времени занимают запросы к серверу и тяжёлые фоновые проходы (расчёт конфигов TradFi, проход уведомителя, обновление базы).

Всё, что дольше SLOW_LOG_SEC (по умолчанию 1 с), пишется в журнал сервера строкой «медленно: …» (docker compose logs backend | grep медленно) и в короткий список последних;
по каждому названию копятся счётчики: сколько раз, сколько всего, среднее и максимум. Читать их — GET /api/timings (администратору). Цифры помогают найти, что именно тормозит сервер,
не гадая; на работу они почти не влияют (одно измерение времени и обновление счётчика под замком)."""
import logging
import os
import re
import threading
import time
from collections import deque
from contextlib import contextmanager

log = logging.getLogger("slow")
RECENT = 100


def threshold():
    try:
        return max(0.0, float(os.getenv("SLOW_LOG_SEC") or 1.0))
    except ValueError:
        return 1.0


class Timings:
    def __init__(self):
        self.lock = threading.Lock()
        self.stats = {}                        # название -> [раз, всего сек, максимум сек]
        self.recent = deque(maxlen=RECENT)     # последние медленные: {ts, name, sec, info}
        self.since = time.time()

    def record(self, name, seconds, **info):
        with self.lock:
            row = self.stats.setdefault(name, [0, 0.0, 0.0])
            row[0] += 1
            row[1] += seconds
            row[2] = max(row[2], seconds)
            slow = threshold() > 0 and seconds >= threshold()
            if slow:
                self.recent.append({"ts": time.time(), "name": name, "sec": round(seconds, 3), "info": info})
        if slow:
            log.warning("медленно: %s — %.2f с%s", name, seconds, (" " + ", ".join(f"{k}={v}" for k, v in info.items())) if info else "")

    @contextmanager
    def measure(self, name, **info):
        start = time.perf_counter()
        try:
            yield
        finally:
            self.record(name, time.perf_counter() - start, **info)

    def snapshot(self):
        with self.lock:
            stats = [{"name": n, "count": c, "total": round(t, 3), "avg": round(t / c, 4), "max": round(m, 3)} for n, (c, t, m) in self.stats.items()]
            return {"threshold": threshold(), "since": self.since, "stats": sorted(stats, key=lambda x: -x["total"]), "slow": list(self.recent)[::-1]}

    def reset(self):
        with self.lock:
            self.stats.clear()
            self.recent.clear()
            self.since = time.time()


timings = Timings()


def route_name(scope):
    """Название запроса для счётчиков: «POST /api/tradfi/signals/{sub_id}» (шаблон адреса, а не конкретные числа)."""
    route = scope.get("route")
    path = getattr(route, "path", None) or re.sub(r"/\d+", "/{n}", scope.get("path", ""))
    return f"{scope.get('method', '?')} {path}"


class TimingMiddleware:
    """Измеряет каждый HTTP-запрос целиком (от получения до конца ответа) и записывает в timings."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start, status = time.perf_counter(), [0]

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status[0] = message["status"]
            await send(message)
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            timings.record(route_name(scope), time.perf_counter() - start, status=status[0])
