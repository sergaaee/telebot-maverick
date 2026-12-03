"""Общий кеш расчёта E.compute. Один и тот же конфиг на одних и тех же данных считают сразу несколько потребителей — уведомитель сигналов (signals.evaluate), страницы
«Стратегии и позиции» и «Портфель и риск» (views.result_of → run_tradfi) и страница бэктеста; на получасовке они приходят почти одновременно. Расчёт тяжёлый (секунда на год данных,
а процесс один: пока он идёт, остальные запросы ждут), поэтому здесь он делается ОДИН раз на (настройки, источник, комиссия, срез снимков стакана и минутных свечей): остальные
берут готовый результат. Результат только читают — менять его нельзя. Срез данных входит в ключ целиком (последняя минута и последний снимок), поэтому уведомитель никогда не получит
расчёт по свечам, которые ещё не дошли до сигнала."""
import json
import os
import threading
import time

from ..timing import timings
from . import engine as E

_cache, _gates, _lock = {}, {}, threading.Lock()
TTL = 20 * 60               # сек: потребители приходят вместе, полчаса хранить незачем


def size():
    try:
        return max(0, int(os.getenv("TRADFI_COMPUTE_CACHE") or 6))      # результат года данных держит ~12 МБ; 0 — кеш выключен
    except ValueError:
        return 6


def clear():
    with _lock:
        _cache.clear()


def compute(store, instrument, saved, snaps, depths, meta, m, max_leverage, source, fee=None, rows=("total",)):
    """То же, что engine.compute, но с общим кешем. store — для версии данных (получасовка и пересборка прошлого)."""
    limit = size()
    if not limit:
        return E.compute(saved, snaps, depths, meta, m, max_leverage, source, fee=fee, rows=rows)
    key = (str(store.path), instrument, source, fee, tuple(rows), json.dumps(saved, sort_keys=True, default=str), store.stamp(instrument),
           len(snaps), snaps[0].time if snaps else None, snaps[-1].time if snaps else None, len(m), m.start[0] if len(m) else None, m.end[-1] if len(m) else None)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < TTL:
            return hit[1]
        gate = _gates.setdefault(key, threading.Lock())
    with gate:                                                           # два потребителя пришли одновременно: второй дожидается первого и берёт его результат
        with _lock:
            hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < TTL:
            return hit[1]
        with timings.measure("tradfi.compute", instrument=instrument, source=source):
            comp = E.compute(saved, snaps, depths, meta, m, max_leverage, source, fee=fee, rows=rows)
        with _lock:
            _cache[key] = (time.monotonic(), comp)
            for old in sorted(_cache, key=lambda k: _cache[k][0])[:-limit]:
                _cache.pop(old, None)
            _gates.pop(key, None)
        return comp
