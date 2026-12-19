"""Конфиги TradFi на страницах «Стратегии и позиции» (мониторинг) и «Портфель и риск»: расчёт по настройкам подписки (весь бэктест по доступной базе — не с момента включения) и вид,
как у крипто-стратегий, чтобы страницы показывали их теми же карточками и считали в портфеле. Это РАСЧЁТ (свечи и стакан из базы), а не позиции на бирже: что происходит на биржах,
видно по статусам автоторговли (exchange_trades) и в блоках счетов."""
import json
import threading
import time

from .. import monitor
from ..schemas import BacktestParams
from ..service import ParamError, effective_params
from ..timing import timings
from .service import run_tradfi

ID_BASE = 1_000_000                      # номера строк портфеля: у конфигов TradFi — ID_BASE + номер подписки (с номерами крипто-конфигов не пересекаются)
TTL = 3 * 3600.0                         # сек: ключ кеша содержит версию данных (store.version): она меняется только с новыми получасовыми данными стакана, а не каждую минуту — поэтому расчёт
                                         # по конфигу повторяется раз в полчаса (и при смене настроек), страницы опрашивают раз в ~30 с и берут готовый результат
CANDLE_STEP = {"fine": 60, "coarse": 300}
ERRORS = (ParamError, FileNotFoundError, KeyError, ValueError)

_results, _candles, _lock = {}, {}, threading.Lock()


def result_of(store, defaults, sub):
    """Результат бэктеста по настройкам подписки (кеш по настройкам и версии данных)."""
    instrument = sub["instrument"]
    key = (json.dumps(sub["params"], sort_keys=True, default=str), store.tradfi.version(instrument))
    now = time.monotonic()
    with _lock:
        hit = _results.get(key)
        if hit and now - hit[0] < TTL:
            return hit[1]
    with timings.measure("tradfi.result", config=sub["name"]):                  # расчёт конфига не из памяти (новые получасовые данные или изменённые настройки)
        res = run_tradfi(store, effective_params(defaults, BacktestParams(**sub["params"])))
    with _lock:
        _results[key] = (now, res)
        for old in sorted(_results, key=lambda k: _results[k][0])[:-24]:
            _results.pop(old, None)
    return res


def candles_of(store, instrument, lo_ms, hi_ms):
    """Свечи [(мс, o, h, l, c)] для просадки по рынку в портфеле: минутные, а на периоде дольше 30 суток — пятиминутные (результат не меняется, память — в 5 раз меньше)."""
    span = hi_ms - lo_ms
    step = CANDLE_STEP["fine" if span <= 30 * 86_400_000 else "coarse"]
    key = (instrument, store.tradfi.version(instrument), lo_ms, hi_ms, step)               # как и результат: пересобирается только с новыми получасовыми данными
    with _lock:
        hit = _candles.get(key)
    if hit is not None:
        return hit
    m = store.tradfi.minutes(instrument)
    out, cur = [], None
    for i in range(len(m)):
        ts = m.start[i] * 1000
        if ts < lo_ms - 86_400_000 or ts > hi_ms + 86_400_000:
            continue
        slot = m.start[i] // step * step
        if cur is not None and cur[0] == slot:
            cur[2], cur[3], cur[4] = max(cur[2], m.h[i]), min(cur[3], m.l[i]), m.c[i]
        else:
            if cur is not None:
                out.append(tuple(cur))
            cur = [slot, m.o[i], m.h[i], m.l[i], m.c[i]]
    if cur is not None:
        out.append(tuple(cur))
    out = [(x[0] * 1000, *x[1:]) for x in out]
    with _lock:
        for old in [k for k in _candles if k[0] == instrument]:
            _candles.pop(old, None)
        _candles[key] = out
    return out


def exit_text(cfg):
    """Выход одной стороны одной строкой: «SL 1% · TP 1%×100%» (+ безубыток)."""
    try:
        n = int(cfg.get("takeCount") or 1)
        levels = [cfg.get(k) for k in ("take", "take2", "take3")][:n]
        shares = (cfg.get("shares") or {}).get(str(n)) or []
        tp_unit, sl_unit = ("ATR" if cfg.get("takeUnit") == "atr" else "%"), ("ATR" if cfg.get("stopUnit") == "atr" else "%")
        takes = " / ".join(f"{lv}{'' if tp_unit == '%' else ' '}{tp_unit}×{shares[i] if i < len(shares) else '?'}%" for i, lv in enumerate(levels))
        atr = f" · ATR {cfg.get('atrTf') or '15m'}×{cfg.get('atrPeriod') or '14'}" if "ATR" in (tp_unit, sl_unit) else ""
        return f"SL {cfg.get('stop')}{'' if sl_unit == '%' else ' '}{sl_unit} · TP {takes}{atr}" + (" · БУ после TP1" if cfg.get("breakeven") and n > 1 else "")
    except (TypeError, ValueError, AttributeError):
        return "выход задан неверно"


def plan_of(sub):
    exits = ((sub["params"].get("tradfi") or {}).get("exits") or {})
    return {side: exit_text(exits.get(side) or {}) for side in ("long", "short")}


def entry(store, defaults, sub, trades=None, detail=False):
    """Карточка конфига TradFi для страницы мониторинга (тот же вид, что у крипто-стратегий; kind='tradfi', config_id=None — управление в панели TradFi)."""
    name = f"TradFi · {sub['name']}"
    base = {"name": name, "title": sub["name"], "config_id": None, "kind": "tradfi", "tradfi_id": sub["id"], "symbol": sub["params"].get("symbol"), "paused": sub["paused"], "auto": None,
            "auto_ex": sorted(ex for ex, a in sub["auto"].items() if a["open"]), "exchange_trades": trades or [], "created": sub["created"], "plan": plan_of(sub)}
    try:
        res = result_of(store, defaults, sub)
    except ERRORS as e:
        return {**base, "error": str(e.args[0]) if e.args else str(e), "position": None}
    m = store.tradfi.minutes(sub["instrument"])
    price, candle_ts = (m.c[-1], m.start[-1] * 1000) if len(m) else (None, None)
    v = monitor._view(res, price, None, candle_ts, name, None, None, sub["paused"], detail)
    v.update({k: x for k, x in base.items() if k not in ("name", "error")})
    v["symbol"], v["settings"], v["ready_now"] = res["symbol"], None, []
    v.pop("params", None)
    if v.get("position"):
        liq = {t["entry_ts"]: t.get("liquidation") for t in res["trades"] if t["reason"] == "OPEN"}
        for leg in v["position"]["legs"]:
            leg["liq_price"] = liq.get(leg["entry_ts"]) or leg["liq_price"]
    return v if detail else monitor.compact(v)


def portfolio_row(store, defaults, sub):
    """Строка портфеля по конфигу TradFi: бэктест по настройкам подписки на всём периоде базы (как «Прогон» на странице)."""
    base = {"id": ID_BASE + sub["id"], "name": f"TradFi · {sub['name']}", "paused": bool(sub["paused"]), "symbol": sub["params"].get("symbol")}
    try:
        res = result_of(store, defaults, sub)
    except ERRORS as e:
        return {**base, "error": str(e.args[0]) if e.args else str(e)}
    p = res["params"]
    trades = res["trades"]
    candles = candles_of(store, sub["instrument"], min((t["entry_ts"] for t in trades), default=0), max((t["exit_ts"] for t in trades), default=0)) if trades else None
    return {**base, "symbol": res["symbol"], "deposit": p["deposit"], "trades": trades, "candles": candles, "stats": res["stats"]["total"], "error": None,
            "sizing": {"trade_pct": p["trade_pct"], "leverage": p["leverage"], "pyramid_pct": None, "pyramid_leverage": None, "compound": bool(p.get("compound", True)), "liquidation_sim": False}}
