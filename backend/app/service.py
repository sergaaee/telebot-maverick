"""Запуск бэктеста и подготовка данных для интерфейса (сделки, сигналы, статистика)."""
import heapq
import logging
import math
from bisect import bisect_left, bisect_right
from datetime import datetime, timezone

import time

from .core import atr as atr_mod
from .core import backtest, montecarlo, topcoins, trend
from .core import equity as equity_mod
from .core import funding as funding_mod
from .core import tradingweek
from .core.entries import attach_liq, entries
from .core.signal_parser import should_long, should_short

from . import runcache
from .data import DataStore
from .schemas import BacktestParams

INF = float("inf")
log = logging.getLogger("service")


class ParamError(ValueError):
    pass


def _clean(o):
    """inf/nan -> None, чтобы ответ был валидным JSON."""
    if isinstance(o, float):
        return None if (math.isinf(o) or math.isnan(o)) else o
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def _day_ms(s, end=False):
    d = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(d.timestamp() * 1000) + (86_400_000 - 1 if end else 0)


def effective_params(defaults: dict, p: BacktestParams) -> dict:
    eff = dict(defaults)
    eff.update({k: getattr(p, k) for k in p.model_fields_set})
    if "tp_pct" in p.model_fields_set and "tps" not in p.model_fields_set and p.tp_pct is not None:
        eff["tps"] = [{"pct": p.tp_pct, "share": 100.0}]          # совместимость: один тейк на всю позицию
    eff.pop("tp_pct", None)
    if "weekdays_only" in p.model_fields_set:                       # прежняя общая галочка «только будни» задаёт обе новые опции выходных, если они не заданы явно
        for k in ("weekend_no_entry", "weekend_close"):
            if k not in p.model_fields_set:
                eff[k] = bool(p.weekdays_only)
    eff["tps"] = [l.model_dump() if hasattr(l, "model_dump") else dict(l) for l in eff["tps"]]
    eff["top_tps"] = [l.model_dump() if hasattr(l, "model_dump") else dict(l) for l in eff["top_tps"]]
    if hasattr(eff.get("tradfi"), "model_dump"):                    # настройки режима TradFi — обычным словарём (JSON в ответе, ключ кеша, снимок настроек)
        eff["tradfi"] = eff["tradfi"].model_dump()
    eff.setdefault("date_from", None)
    eff.setdefault("date_to", None)
    return eff


def _coin_index_entry(store, eff, source_id, symbol, sigs, warnings):
    """Режимы с Coin Index («coin_index» — вход только по монете, «deep_coin» — пороги Deep И монета): условие «выбранная монета есть в блоке Top Coin отчёта и её Coin Index не ниже порога».
    -> (функция условия для генератора входов, сводка для интерфейса: монета, порог, сколько отчётов с монетой и сколько из них проходят порог).
    Монета — основной актив бэктеста (symbol): ищутся отчёты, где она есть среди ВСЕХ строк блока, а не только в первой."""
    mode = eff.get("entry_mode")
    name = "Режим Coin Index" if mode == "coin_index" else "Режим «Deep + Coin Index»"
    cmin = eff.get("coin_index_min")
    if cmin is None:
        raise ParamError(f"{name}: задайте порог «Coin Index ≥» (число справа от монеты в блоке Top Coin отчёта)")
    coin = topcoins.coin_key(symbol)
    if not coin:
        raise ParamError(f"{name}: не удалось определить монету по активу " + str(symbol))
    try:
        rows = store.coin_rows(source_id)
    except FileNotFoundError as e:
        raise ParamError(str(e))
    value = {}                                                      # время отчёта -> Coin Index выбранной монеты (при повторе в блоке — наибольший)
    for ts, lst in rows.items():
        vals = [v for c, v in lst if c == coin]
        if vals:
            value[ts] = max(vals)
    mine = [value[s[0]] for s in sigs if s[0] in value]
    passing = [v for v in mine if v >= cmin]
    info = {"mode": mode, "coin": coin, "min": cmin, "reports": len(sigs), "with_coin": len(mine), "passing": len(passing),
            "max": max(mine) if mine else None, "min_seen": min(mine) if mine else None, "deep_reports": None, "deep_with_coin": None}
    if not mine:
        warnings.append(f"{name}: монета {coin} ни разу не встречается в блоке Top Coin отчётов выбранного источника (за выбранный период) — входов не будет")
    elif not passing:
        warnings.append(f"{name}: монета {coin} есть в {len(mine)} отчётах, но её Coin Index ни разу не достигает {cmin:g} (максимум {max(mine):g}) — входов не будет")
    return (lambda s: value.get(s["ts"], -math.inf) >= cmin), info


def _gate_counts(sigs, lm, sm, gm, sh, sgm, ds_range, gate):
    """Режимы с дополнительным условием («Deep + Coin Index», «Два источника»): в скольких отчётах выполняются пороги Deep основного источника (по одной из сторон) и в скольких из них ещё и дополнительное условие
    своей стороны — чтобы видеть, что именно отсекает фильтр. gate — одна функция на обе стороны или пара (лонг, шорт)."""
    gl, gs = gate if isinstance(gate, tuple) else (gate, gate)
    cap, floor = ds_range or (None, None)
    deep = both = 0
    for s in sigs:
        sg = {"local": s[1], "scalp": s[2], "global": s[7] if len(s) > 7 else None, "ts": s[0]}
        lo = should_long(sg, lm, sm, gm, cap)
        sh_ok = sh is not None and should_short(sg, *sh, sgm, floor)
        if lo or sh_ok:
            deep += 1
            both += bool((lo and (gl is None or gl(sg))) or (sh_ok and (gs is None or gs(sg))))
    return deep, both


def _dual_source_rows(store, eff, source_id, sigs_all, warnings):
    """Режим «Два источника»: метрики основного источника (source) и второго (source2) берутся одновременно. Отчёты склеиваются в пары по времени: для каждого отчёта основного источника ищется ближайший
    отчёт второго не дальше src2_pair_min минут (по любую сторону); время пары — БОЛЕЕ ПОЗДНЕЕ из двух (в этот момент оба отчёта уже известны, заглядывания вперёд нет). Отчёты без пары в расчёте не участвуют
    (прерывают серию подтверждения). -> (строки основного источника с временем пары, {время пары: (Local, Scalp, Global) второго источника}, сводка для интерфейса)."""
    sid2 = eff.get("source2")
    if not sid2:
        raise ParamError("Режим «Два источника»: выберите второй источник отчётов")
    if sid2 == source_id:
        raise ParamError("Режим «Два источника»: второй источник должен отличаться от основного")
    try:
        src2 = store.source(sid2)
        raw2, _ = store.signals(sid2, None)
    except KeyError as e:
        raise ParamError(str(e.args[0]))
    except FileNotFoundError as e:
        raise ParamError(str(e))
    side = eff["side"]
    if side != "short" and all(eff.get(k) is None for k in ("src2_local_min", "src2_scalp_min", "src2_global_min")):
        raise ParamError("Режим «Два источника»: задайте хотя бы один порог второго источника для лонга (Local / Scalp / Global ≥)")
    if side != "long" and all(eff.get(k) is None for k in ("src2_short_local_max", "src2_short_scalp_max", "src2_short_global_max")):
        raise ParamError("Режим «Два источника»: задайте хотя бы один порог второго источника для шорта (Local / Scalp / Global ≤) или выберите «Сторона: только лонг»")
    tol = float(eff.get("src2_pair_min") or 15.0) * 60_000
    ts2 = [r[0] for r in raw2]
    rows, sec, last, unmatched = [], {}, None, 0
    for r in sigs_all:
        k = bisect_left(ts2, r[0])
        best = None
        for j in (k - 1, k):
            if 0 <= j < len(ts2):
                d = abs(ts2[j] - r[0])
                if d <= tol and (best is None or d < best[0]):
                    best = (d, j)
        if best is None:
            unmatched += 1
            continue
        s2 = raw2[best[1]]
        t = max(r[0], s2[0])
        if last is not None and t <= last:                           # два отчёта основного источника попали на один отчёт второго: время пары должно расти
            unmatched += 1
            continue
        last = t
        rows.append((t, *r[1:]))
        sec[t] = (s2[1], s2[2], s2[7] if len(s2) > 7 else None)
    label1 = store.source(source_id).label
    info = {"source": label1, "source2": src2.label, "pair_min": tol / 60_000, "primary_reports": len(sigs_all), "second_reports": len(raw2), "pairs": len(rows), "unmatched": unmatched,
            "primary_ok": None, "both_ok": None}
    if not rows:
        raise ParamError(f"Режим «Два источника»: ни одного отчёта «{label1}» не нашлось пары в «{src2.label}» в пределах {tol / 60_000:g} мин — проверьте источники или увеличьте окно пары")
    if unmatched > len(sigs_all) * 0.2:
        warnings.append(f"Режим «Два источника»: {unmatched} из {len(sigs_all)} отчётов «{label1}» остались без пары в «{src2.label}» (окно {tol / 60_000:g} мин) и в расчёте не участвуют — при другой частоте отчётов увеличьте окно пары")
    return rows, sec, info


def _src2_gates(eff, sec):
    """Условия второго источника для лонга (пороги «не ниже») и шорта (пороги «не выше») -> (функция для лонга, функция для шорта); None — для стороны пороги не заданы. Нет значения метрики — условие не выполнено."""
    def make(keys, ge):
        checks = [(i, eff[k]) for i, k in enumerate(keys) if eff.get(k) is not None]
        if not checks:
            return None

        def gate(s):
            vals = sec.get(s["ts"])
            if vals is None:
                return False
            return all(vals[i] is not None and ((vals[i] >= v) if ge else (vals[i] <= v)) for i, v in checks)
        return gate
    return (make(("src2_local_min", "src2_scalp_min", "src2_global_min"), True), make(("src2_short_local_max", "src2_short_scalp_max", "src2_short_global_max"), False))


_METRIC_NAMES = {"scalp": "Scalp", "local": "Local", "global": "Global"}


def _platform_rows(store, eff, liq_id):
    """Режим PLATFORM: отчёты — загруженные индикаторы выбранной биржи и таймфрейма (Delta Index на месте Local, Deep Scalp — Scalp); ликвидации — из «Ликвидации из», если выбраны.
    -> (строки, сводка для интерфейса)."""
    sets = store.platform.datasets()
    if not sets:
        why = store.platform.error
        raise ParamError(f"Режим PLATFORM: файл не прочитан — {why}" if why else f"Режим PLATFORM: данных ещё нет — положите CSV с индикаторами на сервер: {store.platform.csv_path}")
    exchange, tf = eff.get("platform_exchange"), eff.get("platform_tf")
    if not any(d["exchange"] == exchange and d["tf"] == tf for d in sets):
        raise ParamError(f"Режим PLATFORM: индикаторов {exchange} {tf} не загружено (есть: {', '.join(d['exchange'] + ' ' + d['tf'] for d in sets)})")
    rows = store.platform.rows(exchange, tf)
    if liq_id:
        try:
            rows, _hit = attach_liq(rows, store.signals(liq_id)[0], store.s.liq_max_age_h)
        except FileNotFoundError as e:
            raise ParamError(str(e))
    return rows, {"exchange": exchange, "tf": tf, "points": len(rows)}


def _platform_eff(eff):
    """Пороги режима PLATFORM в полях движка: Delta Index — на месте Local; Global и топ-коинов в загруженных данных нет. Пороги участвующих метрик должны быть заданы."""
    only, side = eff.get("only"), eff["side"]
    if only == "global" or (eff.get("cool_metric") == "global" and (eff.get("cool_drop") or eff.get("cool_declines"))):
        raise ParamError("Режим PLATFORM: метрики Global нет — выберите Delta Index или Deep Scalp")
    need = []
    if only != "scalp":
        need += [("di_min", "Delta Index ≥", "long"), ("short_di_max", "Delta Index ≤", "short")]
    if only != "local":
        need += [("scalp_min", "Scalp ≥", "long"), ("short_scalp_max", "Scalp ≤", "short")]
    for key, label, of in need:
        if side in ("both", of) and eff.get(key) is None:
            raise ParamError(f"Режим PLATFORM: задайте порог «{label}» для {'лонга' if of == 'long' else 'шорта'}")
    return {**eff, "local_min": eff.get("di_min"), "short_local_max": eff.get("short_di_max"), "global_min": None, "short_global_max": None, "top_enabled": False}


def _cross_of(eff, lm, sm, gm, sh, sgm, long_pred):
    """Момент входа по сторонам для генератора входов: {1: (метрика, 'up'|'down'), -1: (...)} или None, если везде «по уровню».
    У выбранной метрики должен быть порог входа (после режима «только …»): пересекать нечего — ParamError. Выключенная сторона игнорируется."""
    out = {}
    for d, name, label in ((1, "long", "лонга"), (-1, "short", "шорта")):
        mode = eff.get(f"{name}_cross") or "level"
        if mode == "level" or eff["side"] == ("short" if d == 1 else "long"):
            continue
        metric = eff.get(f"{name}_cross_metric") or "scalp"
        if d == 1 and long_pred:
            raise ParamError("Режим «Coin Index монеты»: вход по пересечению порога недоступен — вход идёт по монете, а не по порогам Deep")
        thr = ({"local": lm, "scalp": sm, "global": gm} if d == 1 else {"local": sh[0], "scalp": sh[1], "global": sgm})[metric]
        if thr is None or not math.isfinite(thr):
            shown = "Delta Index" if metric == "local" and eff.get("entry_mode") == "platform" else _METRIC_NAMES[metric]
            raise ParamError(f"Вход {label} по пересечению {shown}: у этой метрики нет порога входа" + (" (задайте порог Global)" if metric == "global" else " (она не участвует в условии входа выбранного режима)"))
        out[d] = (metric, mode)
    return out or None


def _ds_range(eff, warnings):
    """Диапазон DS (Scalp) для входа и «экстремум» для выхода -> (верхняя граница лонга, нижняя граница шорта) для генератора входов. Границы, не имеющие смысла при выбранной стороне и метрике, не применяются.
    Пустой диапазон и противоречивые пороги выхода — ParamError; сочетания, при которых позиция закрывалась бы на следующем же отчёте, — предупреждение."""
    side, only = eff["side"], eff.get("only")
    scalp_on = only in (None, "scalp")                        # при «только Local / только Global» DS в условии входа не участвует
    cap, floor = eff.get("long_scalp_max"), eff.get("short_scalp_min")
    lx, sx, lxh, sxl = eff.get("exit_long_ds"), eff.get("exit_short_ds"), eff.get("exit_long_ds_max"), eff.get("exit_short_ds_min")
    if side != "short":
        if lx is not None and lxh is not None and lx >= lxh:
            raise ParamError(f"Выход лонга: закрытие при DS ≤ {lx:g} и при DS ≥ {lxh:g} — пороги перекрываются, лонг закрывался бы при любом DS")
        if scalp_on and cap is not None and eff.get("scalp_min") is not None and cap < eff["scalp_min"]:
            raise ParamError(f"Диапазон DS для лонга пустой: от {eff['scalp_min']:g} до {cap:g} — верхняя граница ниже нижней")
        if lxh is not None and scalp_on and eff.get("scalp_min") is not None and lxh <= eff["scalp_min"]:
            warnings.append(f"Выход лонга по DS ≥ {lxh:g} не выше порога входа DS ≥ {eff['scalp_min']:g}: лонг закрывается уже на следующем отчёте после входа")
        elif lxh is not None and scalp_on and (cap is None or cap > lxh):
            warnings.append(f"Выход лонга по DS ≥ {lxh:g}, а вход разрешён и при DS " + ("выше" if cap is None else f"до {cap:g}") + f": лонг, открытый при DS от {lxh:g}, закроется на следующем отчёте — задайте верхнюю границу входа «до {lxh:g}»")
    if side != "long":
        if sx is not None and sxl is not None and sxl >= sx:
            raise ParamError(f"Выход шорта: закрытие при DS ≥ {sx:g} и при DS ≤ {sxl:g} — пороги перекрываются, шорт закрывался бы при любом DS")
        if scalp_on and floor is not None and eff.get("short_scalp_max") is not None and floor > eff["short_scalp_max"]:
            raise ParamError(f"Диапазон DS для шорта пустой: от {floor:g} до {eff['short_scalp_max']:g} — нижняя граница выше верхней")
        if sxl is not None and scalp_on and eff.get("short_scalp_max") is not None and sxl >= eff["short_scalp_max"]:
            warnings.append(f"Выход шорта по DS ≤ {sxl:g} не ниже порога входа DS ≤ {eff['short_scalp_max']:g}: шорт закрывается уже на следующем отчёте после входа")
        elif sxl is not None and scalp_on and (floor is None or floor < sxl):
            warnings.append(f"Выход шорта по DS ≤ {sxl:g}, а вход разрешён и при DS " + ("ниже" if floor is None else f"от {floor:g}") + f": шорт, открытый при DS до {sxl:g}, закроется на следующем отчёте — задайте нижнюю границу входа «от {sxl:g}»")
    return (cap if (scalp_on and side != "short") else None, floor if (scalp_on and side != "long") else None)


def _filters(eff):
    extra = {}
    if eff.get("cooldown_h"):
        extra["cooldown_h"] = eff["cooldown_h"]
    liq = cool = None
    if eff.get("liq_hours"):
        liq = dict(hours=eff["liq_hours"], frac=eff["liq_frac"], pct=eff["liq_pct"])
    if eff.get("cool_drop"):
        cool = dict(metric=eff["cool_metric"], drop=eff["cool_drop"])
    elif eff.get("cool_declines"):
        cool = dict(metric=eff["cool_metric"], declines=eff["cool_declines"])
    return extra, liq, cool


DAY_MS = 86_400_000


def apply_sizing(trades, deposit, trade_pct, leverage, compound=True, pyramid_pct=None, pyramid_leverage=None):
    """Размер каждой сделки = база × доля% × плечо (база: при compound — текущий баланс, иначе начальный депозит; баланс = депозит + УЖЕ закрытые
    результаты, т.е. сложный процент). Первая нога позиции берёт trade_pct, доборы (leg > 1) — pyramid_pct.
    pnl_pct у сделки — доходность на объём, поэтому pnl_usd пересчитывается по порядку открытия; результат ноги попадает в баланс с момента её
    закрытия (ноги одной позиции перекрываются). Баланс ≤ 0 — торговля прекращается (счёт слит)."""
    bal = deposit
    pending = []                                         # (время закрытия, результат $) ещё открытых ног
    for t in sorted(trades, key=lambda x: (x["entry_ts"], x.get("leg", 1))):
        while pending and pending[0][0] <= t["entry_ts"]:
            bal += heapq.heappop(pending)[1]
        base = bal if compound else deposit            # простой процент: каждый раз доля от НАЧАЛЬНОГО депозита
        lev_add = pyramid_leverage or leverage            # плечо доборов; не задано — как у первой ноги
        live = max(base, 0.0) if bal > 0 else 0.0
        if t.get("avg"):                                 # усреднённая позиция: одна сделка на вход + все доборы
            adds_pct = t.get("adds_n", 0) * (pyramid_pct or 0)
            margin = live * (trade_pct + adds_pct) / 100
            notional = live * (trade_pct * leverage + adds_pct * lev_add) / 100
        else:
            add_leg = t.get("leg", 1) > 1 and pyramid_pct
            lev = lev_add if add_leg else leverage
            notional = live * (pyramid_pct if add_leg else trade_pct) / 100 * lev
            margin = notional / lev
        t["margin"] = margin
        t["notional"] = notional
        t["pnl_usd"] = notional * t["pnl_pct"] / 100
        heapq.heappush(pending, (t["exit_ts"], t["pnl_usd"]))
        t["balance_after"] = bal + t["pnl_usd"]


def sharpe_ratio(trades, deposit):
    """Шарп по дневным доходностям баланса (результат за день / баланс на начало дня), годовой: × √365, безрисковая ставка 0.
    Дни без сделок считаются нулевой доходностью. Меньше 2 дней или нулевой разброс — None."""
    if not trades:
        return None
    d0 = trades[0]["entry_ts"] // DAY_MS
    d1 = max(t["exit_ts"] for t in trades) // DAY_MS
    if d1 - d0 < 1:
        return None
    by_day = {}
    for t in trades:
        d = t["exit_ts"] // DAY_MS
        by_day[d] = by_day.get(d, 0.0) + t["pnl_usd"]
    bal, rets = deposit, []
    for d in range(d0, d1 + 1):
        p = by_day.get(d, 0.0)
        rets.append(p / bal if bal > 0 else 0.0)
        bal += p
    n = len(rets)
    mean = sum(rets) / n
    var = sum((r - mean) ** 2 for r in rets) / (n - 1)
    if var <= 0:
        return None
    return mean / math.sqrt(var) * math.sqrt(365)


def _extra_stats(trades, span_ms, deposit=None):
    pn = [t["pnl_usd"] for t in trades]
    wins = [x for x in pn if x > 0]
    losses = [x for x in pn if x <= 0]
    streak = best = 0
    for x in (t["pnl_usd"] for t in sorted(trades, key=lambda x: (x["exit_ts"], x["entry_ts"]))):
        streak = streak + 1 if x <= 0 else 0
        best = max(best, streak)
    held, cur_end = 0, None                            # время в позиции: объединение интервалов (ноги одной позиции перекрываются)
    for t in sorted(trades, key=lambda x: x["entry_ts"]):
        a, b = t["entry_ts"], t["exit_ts"]
        if cur_end is None or a > cur_end:
            held += b - a
            cur_end = b
        elif b > cur_end:
            held += b - cur_end
            cur_end = b
    return {
        "avg_win_usd": sum(wins) / len(wins) if wins else 0.0,
        "avg_loss_usd": sum(losses) / len(losses) if losses else 0.0,
        "best_usd": max(pn) if pn else 0.0,
        "worst_usd": min(pn) if pn else 0.0,
        "max_loss_streak": best,
        "exposure_pct": 100 * held / span_ms if span_ms > 0 else 0.0,
        "expectancy_usd": sum(pn) / len(pn) if pn else 0.0,
        "sharpe": sharpe_ratio(trades, deposit) if deposit else None,
        "return_pct": 100 * sum(pn) / deposit if deposit else None,
        "max_dd_pct": _max_dd_pct(pn, deposit) if deposit else None,
        # сколько сделок дошли до первого / второго / третьего тейка
        "tp_reach": [sum(t["tp_hits"] >= k for t in trades) for k in (1, 2, 3)],
        "positions": len({t.get("group", i) for i, t in enumerate(trades)}),
        "adds": sum(1 for t in trades if t.get("leg", 1) > 1) + sum(t.get("adds_n", 0) for t in trades),
        "funding_usd": sum(t.get("funding_usd") or 0.0 for t in trades),             # сколько фандинга уплачено (+) / получено (−) за всё время
    }


def _metrics_at(report_ts, reports, hold=None):
    """Метрики последнего отчёта не позже ts (то, что показывал бот в момент события): lookup(ts, side) -> {dg, dl, ds[, strong]} или None.
    strong (только если включено «не ставить SL, пока метрики сильны») — выполнялось ли в этот момент условие входа, т.е. был ли снят стоп."""
    def at(ts, d=None):
        k = bisect_right(report_ts, ts) - 1
        if k < 0:
            return None
        r = reports[k]
        m = {"dg": r[7] if len(r) > 7 else None, "dl": r[1], "ds": r[2]}
        if hold is not None and d is not None:
            m["strong"] = bool(hold(d, ts))
        return m
    return at


METRIC_NAMES = {"scalp": "DS", "local": "DL", "global": "DG"}
PLATFORM_NAMES = {**METRIC_NAMES, "local": "DI"}          # режим PLATFORM: на месте Local стоит Delta Index
WAIT_ORDER = ("cool", "liq", "trend")


def waiting_lines(d, w, names=METRIC_NAMES):
    """Что именно ждёт вход, человеческим языком (одни и те же строки идут в интерфейс и в бота): w = {"cool": …, "liq": …, "trend": …} с цифрами."""
    side = "лонга" if d == 1 else "шорта"
    out = []
    c = w.get("cool")
    if c:
        name = names.get(c["metric"], c["metric"])
        if c["kind"] == "drop":
            ref = "максимума" if d == 1 else "минимума"
            out.append(f"откат {name}: нужен ≥ {c['need']:g} от {ref} серии ({c['ext']:.2f}), сейчас {c['have']:.3f} (значение {c['now']:.2f})")
        else:
            out.append(f"остывание {name}: {c['have']} из {c['need']} отчётов подряд")
    q = w.get("liq")
    if q:
        who = "лонгов" if d == 1 else "шортов"
        if q["reason"] == "no_data":
            out.append(f"ликвидации {who}: в отчёте нет данных")
        elif q["reason"] == "no_spike":
            thr = f", нужен всплеск не ниже {q['thr']:.1f}k" if q.get("thr") is not None else ", мало истории для перцентиля"
            out.append(f"ликвидации {who}: за {q['hours']:g} ч не было достаточного всплеска (максимум {q['max']:.1f}k{thr})")
        else:
            out.append(f"ликвидации {who}: сейчас {q['now']:.1f}k, нужно ≤ {q['limit']:.1f}k ({q['frac']:g} от пика {q['max']:.1f}k)")
    t = w.get("trend")
    if t:
        out.append(f"тренд: для {side} цена должна быть {'выше' if d == 1 else 'ниже'} EMA {'/'.join(str(x) for x in t['emas'])} на {t['tf']}")
    return out


SPLIT_REASONS = ("TP", "BE", "SL", "REV", "LIQ", "WKND", "DS", "OPEN")


def weekday_split(trades, before_min=0.0):
    """Сделки по причине выхода отдельно для будней и выходных. Будни — внутри торговой недели (с открытия Токио в понедельник до закрытия Нью-Йорка в пятницу,
    см. core/tradingweek.py), выходные — пятница после закрытия, суббота, воскресенье. Причина относится к моменту ВЫХОДА (закрытие в пятницу считается будним),
    «открыто» — отдельно по моменту входа."""
    out = {k: {"trades": 0, "reasons": {r: 0 for r in SPLIT_REASONS}, "pnl_usd": 0.0, "wins": 0} for k in ("weekday", "weekend")}
    entered = {"weekday": 0, "weekend": 0}
    for t in trades:
        k = "weekday" if tradingweek.in_window(t["exit_ts"] - 60_000, before_min) else "weekend"
        b = out[k]
        b["trades"] += 1
        b["reasons"][t["reason"] if t["reason"] in b["reasons"] else "TP"] += 1
        b["pnl_usd"] += t["pnl_usd"]
        b["wins"] += t["pnl_usd"] > 0
        entered["weekday" if tradingweek.in_window(t["entry_ts"], before_min) else "weekend"] += 1
    return {**out, "entered": entered}


SESSIONS = (("asia", "Азия (Токио)", 0, 8), ("europe", "Европа (Лондон)", 8, 13), ("us", "США (Нью-Йорк)", 13, 21), ("night", "Вечер / ночь", 21, 24))     # часы UTC, без пересечений


def session_of(ts_ms):
    h = (ts_ms // 3_600_000) % 24
    return next(k for k, _n, a, b in SESSIONS if a <= h < b)


def _bucket():
    return {"trades": 0, "reasons": {r: 0 for r in SPLIT_REASONS}, "pnl_usd": 0.0, "wins": 0, "gross_win": 0.0, "gross_loss": 0.0}


def _add(b, t):
    b["trades"] += 1
    b["reasons"][t["reason"] if t["reason"] in b["reasons"] else "TP"] += 1
    b["pnl_usd"] += t["pnl_usd"]
    if t["pnl_usd"] > 0:
        b["wins"] += 1
        b["gross_win"] += t["pnl_usd"]
    else:
        b["gross_loss"] += -t["pnl_usd"]


def time_stats(trades):
    """Статистика по дням недели (пн…вс, UTC) и по сессиям (Азия 00–08, Европа 08–13, США 13–21, вечер/ночь 21–24 UTC; границы фиксированные, без перехода на летнее время)
    отдельно по моменту ВХОДА и по моменту ВЫХОДА: число сделок, причины выхода, winrate, итог. Ноги пирамидинга считаются сделками."""
    out = {}
    for which, key in (("entry", "entry_ts"), ("exit", "exit_ts")):
        days = [_bucket() for _ in range(7)]
        sess = {k: _bucket() for k, *_ in SESSIONS}
        for t in trades:
            ts = t[key]
            _add(days[(ts // 86_400_000 + 3) % 7], t)           # 1970-01-01 — четверг: (дни от эпохи + 3) % 7 → 0 = понедельник
            _add(sess[session_of(ts)], t)
        out[which] = {"day": days, "session": [{"key": k, "name": n, "hours": [a, b], **sess[k]} for k, n, a, b in SESSIONS]}
    return out


HOLD_EDGES = (0, 1, 4, 12, 24, 48, 96)            # часы; последняя группа — дольше 96 ч
HOLD_LABELS = ("< 1 ч", "1–4 ч", "4–12 ч", "12–24 ч", "1–2 сут", "2–4 сут", "> 4 сут")


def _quantile(sorted_vals, q):
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def hold_stats(trades):
    """Сколько держатся позиции и как это связано с результатом. Берутся закрытые сделки (открытые на конец данных не считаются — их срок ещё не известен).
    buckets — группы по сроку удержания (те же поля, что у дней/сессий), summary — медиана/среднее/p90 в часах (всего, у плюсовых, у минусовых, по причинам выхода)
    и корреляция Пирсона между log(срок) и результатом сделки в % (None, если мало данных или нет разброса)."""
    closed = [t for t in trades if t["reason"] != "OPEN"]
    buckets = [dict(_bucket(), label=lab, from_h=lo, to_h=(HOLD_EDGES[i + 1] if i + 1 < len(HOLD_EDGES) else None)) for i, (lab, lo) in enumerate(zip(HOLD_LABELS, HOLD_EDGES))]
    for t in closed:
        h = t["hold_h"]
        k = max(i for i, lo in enumerate(HOLD_EDGES) if h >= lo)
        _add(buckets[k], t)
        buckets[k]["hold_sum"] = buckets[k].get("hold_sum", 0.0) + h

    def stat(sel):
        v = sorted(t["hold_h"] for t in sel)
        return {"n": len(v), "median": _quantile(v, 0.5), "mean": (sum(v) / len(v)) if v else None, "p90": _quantile(v, 0.9)}

    corr = None
    if len(closed) >= 10:
        xs = [math.log(max(t["hold_h"], 1 / 60)) for t in closed]
        ys = [t["pnl_pct"] for t in closed]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
        sy = math.sqrt(sum((y - my) ** 2 for y in ys))
        if sx > 0 and sy > 0:
            corr = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)
    reasons = {r: stat([t for t in closed if t["reason"] == r]) for r in SPLIT_REASONS if r != "OPEN" and any(t["reason"] == r for t in closed)}
    return {"buckets": buckets, "open": len(trades) - len(closed),
            "summary": {"all": stat(closed), "wins": stat([t for t in closed if t["pnl_usd"] > 0]), "losses": stat([t for t in closed if t["pnl_usd"] <= 0]), "by_reason": reasons, "corr": corr}}


def _trade_out(n, t, rep, at=None, sec=None):
    r = rep.get(t["signal_ts"])
    out = {
        "n": n, "side": t["side"], "signal_ts": t["signal_ts"], "entry_ts": t["entry_ts"], "exit_ts": t["exit_ts"],
        "entry": t["entry"], "exit": t["exit"], "exit_avg": t["exit_avg"], "tp": t["tp"], "tps": t["tps"],
        "tp_shares": t["tp_shares"], "sl": t["sl"], "be": t["be"], "be_ts": t["be_ts"], "tp_hits": t["tp_hits"],
        "fills": [{**f, "metrics": at(f["ts"], 1 if t["side"] == "long" else -1)} for f in t["fills"]] if at else t["fills"], "reason": t["reason"],
        "pnl_pct": t["pnl_pct"], "pnl_usd": t["pnl_usd"], "notional": t.get("notional"), "margin": t.get("margin"), "hold_h": (t["exit_ts"] - t["entry_ts"]) / 3.6e6,
        "bal_entry": (t["balance_after"] - t["pnl_usd"]) if "balance_after" in t else None,
        "local": r[1] if r else None, "scalp": r[2] if r else None, "global": r[7] if r and len(r) > 7 else None,
        "liq_long_k": r[3] if r and len(r) > 3 else None, "liq_short_k": r[4] if r and len(r) > 4 else None,
    }
    if sec is not None:                                                # режим «Два источника»: метрики второго источника на момент сигнала
        v = sec.get(t["signal_ts"])
        out.update(local2=v[0] if v else None, scalp2=v[1] if v else None, global2=v[2] if v else None)
    for k in ("symbol", "coin", "top_value", "partial", "window_end", "leg", "group", "pyramid", "avg", "adds_n", "adds", "entry_first", "w_total", "funding_pct", "funding_usd", "limit", "sl_market", "atr"):
        if k in t:
            out[k] = t[k]
    return out


def _top_section(store, eff, confirmed, rep, available_fn, now_ms, warnings, at=None):
    """Сделки по топ-коинам для подтверждённых сигналов основной стратегии (см. core/topcoins.py)."""
    if not eff.get("top_enabled"):
        return {"enabled": False}
    try:
        backtest.normalize_tps([(l["pct"], l["share"]) for l in eff["top_tps"]])
    except ValueError as e:
        raise ParamError(f"Топ-коины: {e}")
    triggers = []
    for ts, d in confirmed:
        r = rep.get(ts)
        triggers.append({"ts": ts, "d": d, "coin": r[5] if r and len(r) > 5 else None, "value": r[6] if r and len(r) > 6 else None})
    available = None
    if any(t["coin"] for t in triggers):            # список рынков нужен только если в отчётах есть топ-коины
        if available_fn is not None:
            try:
                available = set(available_fn())
            except Exception as e:                  # биржа недоступна: работаем только с уже скачанными монетами
                warnings.append(f"Топ-коины: список рынков биржи недоступен ({e}); использованы только уже скачанные монеты")
        if available is None:
            available = store.cached_symbols()
    tf_ms = backtest.tf_to_ms(store.s.candle_tf)
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    res = topcoins.build_top(triggers, eff, available, store.coin_covered, store.coin_candles, tf_ms, now_ms)
    trades = res["trades"]
    out_trades = [_trade_out(i, t, rep, at) for i, t in enumerate(trades, 1)]
    span_ms = (max(t["exit_ts"] for t in trades) - trades[0]["entry_ts"]) if trades else 0
    by = {}
    for t in trades:
        d = by.setdefault(t["symbol"], {"symbol": t["symbol"], "coin": t["coin"], "trades": 0, "wins": 0, "pnl_usd": 0.0})
        d["trades"] += 1
        d["wins"] += t["pnl_usd"] > 0
        d["pnl_usd"] += t["pnl_usd"]
    equity, cum = [], 0.0
    for t in sorted(trades, key=lambda x: x["exit_ts"]):
        cum += t["pnl_usd"]
        equity.append([t["exit_ts"], cum])
    pending = res["pending"]
    items = [{"symbol": sym, "from": a, "to": b} for sym, ws in pending.items() for a, b in ws]
    return {
        "enabled": True,
        "stats": {**backtest.stats(trades), **_extra_stats(trades, span_ms)},
        "trades": out_trades,
        "by_coin": sorted(by.values(), key=lambda x: -x["pnl_usd"]),
        "skipped": res["skipped"][:2000],
        "skipped_total": len(res["skipped"]),
        "equity": equity,
        "pending": {"symbols": len(pending), "windows": len(items), "requests": topcoins.estimate_requests(pending, tf_ms), "items": items},
    }


def _max_dd_pct(pn, deposit):
    eq = peak = deposit
    dd = 0.0
    for x in pn:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, (peak - eq) / peak if peak > 0 else 0.0)
    return 100 * dd


def _closed_prefix(sim, ttl_ms=0):
    """Из снимка прошлого расчёта берёт позиции, результат которых уже не изменится от новых данных: закрыты (не OPEN) строго раньше последних данных, по которым считали
    (safe_ts = меньшее из времени последней свечи и последнего отчёта: отчёт мог бы прийти «задним числом» внутри уже посчитанных свечей).
    ttl_ms — срок жизни лимитного входа: сигнал новее safe_ts − ttl мог бы исполниться уже на новых свечах, поэтому такие сигналы (и пропуски по ним) заново.
    -> (сделки, пропущенные сигналы, resume для run_events, с какого момента подавать события); пусто — считать с начала."""
    safe_ts, trades = sim["safe_ts"], sim["trades"]
    limit_ts = safe_ts - ttl_ms
    order, by_group = [], {}
    for t in trades:
        if t["group"] not in by_group:
            order.append(t["group"])
        by_group.setdefault(t["group"], []).append(t)
    cut = limit_ts
    if ttl_ms:                                          # ордер, не исполнившийся в расчёте, всё ещё «стоит» до срока и гасит повторные сигналы: не режем по его середине
        stale = [x[0] for x in sim["skipped"] if str(x[2]).startswith("лимитка не исполнилась")]
        moved = True
        while moved:
            moved = False
            for ts_ in stale:
                if ts_ < cut < ts_ + ttl_ms:
                    cut, moved = ts_, True
    kept_groups = []
    for g in order:
        ts_ = by_group[g]
        if any(t["reason"] == "OPEN" or t["exit_ts"] >= safe_ts for t in ts_) or max(max(t["signal_ts"], t["entry_ts"]) for t in ts_) >= cut:      # сигналы, пока ордер ждал исполнения, тоже должны быть до разреза
            cut = min(cut, min(t["signal_ts"] for t in ts_))
            break
        kept_groups.append(g)
    kept = [t for g in kept_groups for t in by_group[g]]
    if not kept:
        return [], [], None, None
    last = by_group[kept_groups[-1]]
    resume = {"group": kept[-1]["group"], "last_group": last, "last_open_ts": min(t["entry_ts"] for t in last)}
    return kept, [x for x in sim["skipped"] if x[0] < cut], resume, cut


def run_backtest(store: DataStore, defaults: dict, params: BacktestParams, available_fn=None, now_ms=None, use_cache=True) -> dict:
    eff = effective_params(defaults, params)
    if eff.get("entry_mode") == "tradfi":                              # отдельный режим: свои данные (marketdata.db), свой расчёт и сделки; остальные режимы не затрагиваются
        from .tradfi.service import run_tradfi
        return run_tradfi(store, eff, now_ms)
    source_id = eff.get("source") or store.s.default_source
    liq_id = eff.get("liq_source")
    platform = None
    try:
        if liq_id:
            store.source(liq_id)
        if eff.get("entry_mode") == "platform":                        # вместо отчётов Telegram-ботов — загруженные индикаторы; «источник метрик» здесь не участвует
            sigs_all, platform = _platform_rows(store, eff, liq_id)
        else:
            store.source(source_id)
            sigs_all, _hit = store.signals(source_id, liq_id)
    except KeyError as e:
        raise ParamError(str(e.args[0]))
    symbol = eff.get("symbol") or store.s.symbol
    try:
        candles_all = store.candles(symbol)
        ts_all = store.candle_ts(symbol)
    except KeyError as e:
        raise ParamError(str(e.args[0]))
    warnings = []
    dual_info, sec = None, None
    if eff.get("entry_mode") == "dual_source":                       # два источника отчётов одновременно: дальше работаем с парами (метрики основного источника, время пары)
        sigs_all, sec, dual_info = _dual_source_rows(store, eff, source_id, sigs_all, warnings)
    # отчёты раньше первой свечи в кеше симулировать нельзя (вход «по open первой свечи» был бы ложным)
    early = sum(1 for s in sigs_all if s[0] < ts_all[0])
    if early:
        sigs_all = [s for s in sigs_all if s[0] >= ts_all[0]]
        warnings.append(f"{early} отчётов раньше начала свечей отброшены — нажмите «Обновить свечи», чтобы докачать историю")
    if not sigs_all:
        raise ParamError("Нет отчётов внутри диапазона свечей")

    t0 = _day_ms(eff["date_from"]) if eff.get("date_from") else None
    t1 = _day_ms(eff["date_to"], end=True) if eff.get("date_to") else None
    sigs = [s for s in sigs_all if (t0 is None or s[0] >= t0) and (t1 is None or s[0] <= t1)]
    if not sigs:
        raise ParamError("В выбранном диапазоне дат нет отчётов")
    lo = bisect_left(ts_all, t0) if t0 is not None else 0
    hi = bisect_right(ts_all, t1) if t1 is not None else len(ts_all)
    candles = candles_all if (lo == 0 and hi == len(ts_all)) else candles_all[lo:hi]
    if not candles:
        raise ParamError("В выбранном диапазоне дат нет свечей")

    eff_in = eff                                                      # что прислал пользователь — в ответе параметры показываются как есть
    if platform:
        eff = _platform_eff(eff)
    long_pred, gate, coin_info = None, None, None
    if eff.get("entry_mode") in ("coin_index", "deep_coin"):
        coin_pred, coin_info = _coin_index_entry(store, eff, source_id, symbol, sigs, warnings)
        if eff.get("top_enabled"):
            warnings.append("Режимы с Coin Index: «Топ-коины» отключены — сделки идут по выбранной монете")
        if eff["entry_mode"] == "coin_index":
            long_pred = coin_pred                                     # вместо порогов Deep; только лонг
            eff = {**eff, "side": "long", "only": None, "top_enabled": False, "global_min": None, "short_global_max": None}       # пороги Deep и режим «метрика» не участвуют
        else:
            gate = coin_pred                                          # к порогам Deep (обе стороны, как в обычном режиме) добавляется условие по монете
            eff = {**eff, "top_enabled": False}
    if dual_info is not None:
        gate = _src2_gates(eff, sec)                                  # к порогам основного источника добавляются пороги второго (для лонга и шорта свои)

    extra, liq, cool = _filters(eff)
    if liq and not any(s[3] is not None for s in sigs):
        raise ParamError("Для фильтра ликвидаций нет данных: выберите «Ликвидации из» источник, где они есть")

    side = eff["side"]
    long_min, scalp_min = eff["local_min"], eff["scalp_min"]
    glob_min, short_glob = eff.get("global_min"), eff.get("short_global_max")
    short = None if side == "long" else (eff["short_local_max"], eff["short_scalp_max"])
    if side == "short":
        long_min = scalp_min = INF          # лонг никогда не срабатывает
        glob_min = INF
    if eff["only"] == "global":
        need_long = side != "short" and glob_min is None
        need_short = side != "long" and short_glob is None
        if need_long or need_short:
            raise ParamError("Режим «только Deep Global»: задайте порог Global для " + ("лонга" if need_long else "шорта"))
    if (glob_min is not None and glob_min != INF) or short_glob is not None or eff["only"] == "global" or eff.get("cool_metric") == "global":
        if not any(len(s) > 7 and s[7] is not None for s in sigs):
            raise ParamError("В отчётах выбранного источника нет Deep Global — уберите условия по Global")
    try:
        tps = [(l["pct"], l["share"]) for l in eff["tps"]]
        backtest.normalize_tps(tps)
    except ValueError as e:
        raise ParamError(str(e))

    # снимок прошлого расчёта этой стратегии: если данные только дописались, считаем только новые отчёты и свечи (см. runcache.py)
    rc = runcache.for_dir(store.s.cache_dir) if (use_cache and runcache.enabled()) else None
    ckey = runcache.make_key(eff, source_id, liq_id, symbol, store.platform.version() if platform else None) if rc else None
    snap = rc.get(ckey) if rc else None
    if snap and not (snap["n_sigs"] <= len(sigs) and runcache.matches(snap["sig_probe"], sigs, snap["n_sigs"])
                     and snap["n_candles"] <= len(candles_all) and runcache.matches(snap["c_probe"], candles_all, snap["n_candles"])):
        snap = None
    est = dict(snap["ent"]) if snap else {}
    tst = dict(snap["trend"]) if snap and snap.get("trend") else {}
    ast = dict(snap["atr"]) if snap and snap.get("atr") else {}
    allow = None
    if eff.get("trend_enabled"):
        emas = sorted(set(eff.get("trend_emas") or []))
        if not emas:
            raise ParamError("Фильтр тренда: выберите хотя бы одну EMA")
        allow = trend.build_trend(candles_all, eff["trend_tf"], emas, state=tst)       # EMA считается по всей истории свечей (прогрев), а не только по периоду; докладываются только новые свечи
    atr = None
    sl_atr, tp_atr = eff.get("sl_unit") == "atr", eff.get("tp_unit") == "atr"
    if sl_atr or tp_atr:                                          # стоп и/или тейки в ATR: расстояния считаются по ATR закрытых свечей выбранного таймфрейма на момент входа
        if eff.get("atr_tf") not in atr_mod.TFS:
            raise ParamError(f"Таймфрейм ATR: {eff.get('atr_tf')!r} — допустимы {', '.join(atr_mod.TFS)}")
        if not (isinstance(eff.get("atr_period"), int) and 1 <= eff["atr_period"] <= atr_mod.MAX_PERIOD):
            raise ParamError(f"Период ATR: целое число от 1 до {atr_mod.MAX_PERIOD}")
        atr = {"at": atr_mod.build_atr(candles_all, eff["atr_tf"], eff["atr_period"], state=ast), "sl": sl_atr, "tp": tp_atr}      # по всей истории свечей (прогрев), как EMA тренда
    lev = eff["leverage"]
    lev_add = eff.get("pyramid_leverage") or lev                  # плечо доборов; не задано — как у первой ноги
    mmr = eff["maint_margin_pct"] / 100 if eff.get("liquidation_sim") else None
    pyramid, pyr_pct = None, None
    if eff.get("pyramid_enabled"):
        room = int((100 - eff["trade_pct"]) // eff["pyramid_pct"])          # сколько доборов помещается в 100% депозита вместе с первой ногой
        if room < 1:
            raise ParamError(f"Пирамидинг: первая нога {eff['trade_pct']:g}% депозита, на добор ({eff['pyramid_pct']:g}%) места не остаётся")
        if room < eff["pyramid_max"]:
            warnings.append(f"Пирамидинг: {eff['trade_pct']:g}% + {eff['pyramid_max']} × {eff['pyramid_pct']:g}% больше депозита — доборов не больше {room}")
        pyramid, pyr_pct = {"max": min(eff["pyramid_max"], room), "gap_h": eff.get("pyramid_gap_h") or 0.0, "move_pct": eff.get("pyramid_move_pct") or 0.0, "move_dir": eff.get("pyramid_move_dir") or "any", "avg": bool(eff.get("pyramid_avg")),
                            "w0": eff["trade_pct"] * lev, "w": eff["pyramid_pct"] * lev_add}, eff["pyramid_pct"]      # веса усреднения — объём (доля × плечо)
    wk_entry, wk_close, wk_before = tradingweek.options(eff)
    week = {"before_min": wk_before, "no_entry": wk_entry, "close": wk_close} if (wk_entry or wk_close) else None
    lx, sx = eff.get("exit_long_ds"), eff.get("exit_short_ds")
    lxh, sxl = eff.get("exit_long_ds_max"), eff.get("exit_short_ds_min")                 # «экстремум» DS: лонг закрывается при DS ≥ lxh, шорт — при DS ≤ sxl
    dsx = backtest.ds_exit_checker(sigs, lx, sx, lxh, sxl) if any(x is not None for x in (lx, sx, lxh, sxl)) else None
    ds_range = None if long_pred else _ds_range(eff, warnings)           # границы DS для входа — только в обычном режиме
    if long_pred:
        pass                                                        # предупреждения о порогах входа по DS ниже к режиму Coin Index не относятся
    elif lx is not None and eff["side"] != "short" and eff.get("scalp_min") is not None and lx >= eff["scalp_min"] and eff["only"] != "local":
        warnings.append(f"Выход лонга по DS ≤ {lx:g} не ниже порога входа DS ≥ {eff['scalp_min']:g}: лонг, открытый при DS от {eff['scalp_min']:g} до {lx:g}, закроется уже на следующем отчёте")
    if not long_pred and sx is not None and eff["side"] != "long" and eff.get("short_scalp_max") is not None and sx <= eff["short_scalp_max"] and eff["only"] != "local":
        warnings.append(f"Выход шорта по DS ≥ {sx:g} не выше порога входа DS ≤ {eff['short_scalp_max']:g}: шорт, открытый при DS от {sx:g} до {eff['short_scalp_max']:g}, закроется уже на следующем отчёте")
    lm, sm, gm, sh, sgm = backtest.resolve_entry(long_min, scalp_min, glob_min, short, short_glob, eff["only"])
    cross = _cross_of(eff, lm, sm, gm, sh, sgm, long_pred)
    pend = []
    if gate is not None and dual_info is not None:
        dual_info["primary_ok"], dual_info["both_ok"] = _gate_counts(sigs, lm, sm, gm, sh, sgm, ds_range, gate)
        if dual_info["primary_ok"] and not dual_info["both_ok"]:
            warnings.append(f"Режим «Два источника»: пороги основного источника «{dual_info['source']}» выполняются в {dual_info['primary_ok']} отчётах, но ни в одном из них второй источник «{dual_info['source2']}» не проходит свои пороги — входов не будет")
    elif gate is not None:
        coin_info["deep_reports"], coin_info["deep_with_coin"] = _gate_counts(sigs, lm, sm, gm, sh, sgm, ds_range, gate)
        if coin_info["deep_reports"] and not coin_info["deep_with_coin"] and coin_info["passing"]:
            warnings.append(f"Режим «Deep + Coin Index»: пороги Deep выполняются в {coin_info['deep_reports']} отчётах, но ни в одном из них монета {coin_info['coin']} не проходит Coin Index ≥ {coin_info['min']:g} — входов не будет")
    confirmed = entries(sigs, lm, sm, eff["confirm"], sh, liq, cool, gm, sgm, pending=pend, state=est, ds_range=ds_range, long_pred=long_pred, gate=gate, cross=cross)     # все подтверждённые сигналы (с пропущенными)
    events = [e for e in confirmed if allow(*e)] if allow else confirmed
    levels = backtest.normalize_tps(tps)
    sl_market = bool(eff.get("sl_market"))
    hold = backtest.strong_checker(sigs, lm, sm, sh, gm, sgm, ds_range, long_pred, gate) if (eff.get("sl_hold_strong") or sl_market) else None
    entry_limit = {"pct": eff["entry_limit_pct"], "dir": eff.get("entry_limit_dir") or "pullback", "ttl_h": eff.get("entry_limit_ttl_h") or 4.0,
                   "adds": bool(eff.get("entry_limit_adds") and pyramid)} if eff.get("entry_limit_pct") else None
    if eff.get("entry_limit_adds") and not (eff.get("entry_limit_pct") and pyramid):
        warnings.append("Доборы лимиткой: нужны включённый пирамидинг и вход лимиткой (% движения цены больше 0) — пока опция ни на что не влияет")
    lim_ttl_ms = int(entry_limit["ttl_h"] * 3.6e6) if entry_limit else 0
    run_kw = dict(sl_pct=eff["sl_pct"], fee=eff["fee"], size=eff["size"], slip=eff["slip"], cooldown_h=extra.get("cooldown_h", 0.0), be_after_tp1=bool(eff.get("be_after_tp1")), be_move=eff.get("be_after_move_pct") or None, pyramid=pyramid,
                  signal_gap_h=eff.get("signal_gap_h") or 0.0, hold=None if sl_market else hold, mstop=hold if sl_market else None, leverage=lev, add_leverage=lev_add, mmr=mmr, week=week, entry_limit=entry_limit, dsx=dsx, atr=atr)
    kept, kept_skipped, resume, from_ts = [], [], None, None
    if snap and snap.get("sim"):
        kept, kept_skipped, resume, from_ts = _closed_prefix(snap["sim"], lim_ttl_ms)
    skipped = list(kept_skipped)
    new_trades = backtest.run_events([e for e in events if from_ts is None or e[0] >= from_ts] if kept else events, candles, levels, skipped=skipped, resume=resume, **run_kw)
    raw_trades = kept + new_trades
    trades = [dict(t) for t in raw_trades]           # размер позиции и фандинг дописываются в копии: снимок хранит сделки без них
    funding_mod.apply_funding(trades, eff.get("funding_apr") or 0.0, eff.get("funding_period_h") or 8, eff.get("funding_mode") or "signed")
    if rc:
        try:
            changed = not snap or snap["n_sigs"] != len(sigs) or snap["n_candles"] != len(candles_all)
            if changed:
                rc.put(ckey, {"n_sigs": len(sigs), "sig_probe": runcache.probe(sigs), "n_candles": len(candles_all), "c_probe": runcache.probe(candles_all),
                              "ent": est, "trend": tst or None, "atr": ast or None,
                              "sim": {"trades": raw_trades, "skipped": skipped, "safe_ts": min(candles[-1][0], sigs[-1][0])}})
        except Exception as e:
            log.warning("runcache: снимок не сохранён: %s", e)

    apply_sizing(trades, eff["deposit"], eff["trade_pct"], eff["leverage"], eff.get("compound", True), pyr_pct, eff.get("pyramid_leverage"))
    funding_mod.fill_funding_usd(trades)
    if not mmr and not sl_atr:                                    # стоп в ATR: расстояние зависит от входа, заранее его с ликвидацией не сравнить
        for who, lv in (("", eff["leverage"]), (" доборов", lev_add if pyramid else None)):
            if lv and eff["sl_pct"] * lv >= 100:
                warnings.append(f"Плечо{who} {lv:g}× при стопе {eff['sl_pct']:g}%: стоп находится за ценой ликвидации — на бирже позицию ликвидируют раньше стопа; включите «моделировать ликвидацию», чтобы учесть это в расчёте")

    # все подтверждённые сигналы (в том числе пропущенные: позиция открыта, пауза после стопа)
    trend_blocked = 0
    if allow:
        passed = [e for e in confirmed if allow(*e)]
        trend_blocked = len(confirmed) - len(passed)
        blocked_ts = {e[0] for e in confirmed} - {e[0] for e in passed}
    else:
        blocked_ts = set()
    # «ждёт подтверждения»: серия уже подтверждена, но вход держат фильтры (откат метрики, ликвидации, тренд)
    trend_info = {"emas": sorted(set(eff.get("trend_emas") or [])), "tf": eff.get("trend_tf")} if allow else None
    pend_items = {}
    for ts_, d_, w_ in pend:
        item = dict(w_)
        if allow and not allow(ts_, d_):
            item["trend"] = trend_info
        pend_items[(ts_, d_)] = item
    for ts_, d_ in confirmed:
        if ts_ in blocked_ts:
            pend_items.setdefault((ts_, d_), {})["trend"] = trend_info
    prev_ts = {sigs[i][0]: sigs[i - 1][0] for i in range(1, len(sigs))}
    pending_out = [{"ts": ts_, "side": "long" if d_ == 1 else "short", "waiting": [k for k in WAIT_ORDER if k in w_], "lines": waiting_lines(d_, w_, PLATFORM_NAMES if platform else METRIC_NAMES),
                    "run_start": (prev_ts.get(ts_), d_) not in pend_items}                       # первый отчёт непрерывного ожидания: на графике отмечается он, а не каждый
                   for (ts_, d_), w_ in sorted(pend_items.items())]
    last_report_ts = sigs[-1][0]
    ready_now = []
    for p_ in pending_out:
        if p_["ts"] != last_report_ts:
            continue
        open_same = any(t["reason"] == "OPEN" and t["side"] == p_["side"] for t in trades)
        if open_same and not eff.get("pyramid_enabled"):
            continue                                   # позиция уже открыта, сигнал всё равно был бы пропущен — ждать нечего
        ready_now.append({**p_, "add": open_same})

    taken = {t["signal_ts"] for t in trades} | {s_ for t in trades for s_ in t.get("add_signals", [])}
    limit = 5000
    why = {ts: reason for ts, _side, reason in skipped}
    for ts in blocked_ts:
        why[ts] = "против тренда"

    def sig_out(ts, d):
        return {"ts": ts, "side": "long" if d == 1 else "short", "taken": ts in taken, "trend_blocked": ts in blocked_ts,
                "reason": None if ts in taken else why.get(ts)}

    signals_out = [sig_out(ts, d) for ts, d in confirmed[:limit]]
    last_signals = [sig_out(ts, d) for ts, d in confirmed[-30:]]
    skipped_reasons = {}
    for ts, d in confirmed:
        if ts not in taken:
            r = why.get(ts, "другое")
            skipped_reasons[r] = skipped_reasons.get(r, 0) + 1

    rep = {s[0]: s for s in sigs}
    hold_chk = backtest.strong_checker(sigs_all, lm, sm, sh, gm, sgm, ds_range, long_pred, gate) if (eff.get("sl_hold_strong") or eff.get("sl_market")) else None
    at = _metrics_at([s[0] for s in sigs_all], sigs_all, hold_chk)
    out_trades = [_trade_out(i, t, rep, at, sec) for i, t in enumerate(trades, 1)]

    span_ms = (candles[-1][0] - trades[0]["entry_ts"]) if trades else 0
    split_ts = sigs[len(sigs) // 2][0]
    first_half = [t for t in trades if t["entry_ts"] < split_ts]
    second_half = [t for t in trades if t["entry_ts"] >= split_ts]

    def block(ts_):
        return {**backtest.stats(ts_), **_extra_stats(ts_, span_ms, eff["deposit"])}

    equity, cum = [], 0.0
    if trades:
        equity.append([trades[0]["entry_ts"], 0.0])
    for t in sorted(trades, key=lambda x: (x["exit_ts"], x["entry_ts"])):
        cum += t["pnl_usd"]
        equity.append([t["exit_ts"], cum])
    monthly = {}
    for t in trades:
        m = datetime.fromtimestamp(t["exit_ts"] / 1000, timezone.utc).strftime("%Y-%m")
        d = monthly.setdefault(m, {"month": m, "trades": 0, "pnl_usd": 0.0, "wins": 0})
        d["trades"] += 1
        d["pnl_usd"] += t["pnl_usd"]
        d["wins"] += t["pnl_usd"] > 0

    top = _top_section(store, eff, confirmed, rep, available_fn, now_ms, warnings, at)
    if platform:
        source_out = {"id": "platform", "label": f"PLATFORM {platform['exchange']} {platform['tf']}", "liq_source": liq_id}
    else:
        src = store.source(source_id)
        source_out = {"id": src.id, "label": src.label, "liq_source": liq_id if liq_id and liq_id != source_id else None}
    return _clean({
        "params": eff_in,
        "symbol": symbol,
        "source": source_out,
        "warnings": warnings,
        "range": {"first_ts": sigs[0][0], "last_ts": sigs[-1][0], "split_ts": split_ts, "candles_last_ts": candles[-1][0]},
        "stats": {
            "total": {**block(trades), **equity_mod.mtm_drawdown(trades, candles, eff["deposit"])},
            "long": block([t for t in trades if t["side"] == "long"]),
            "short": block([t for t in trades if t["side"] == "short"]),
            "first_half": block(first_half),
            "second_half": block(second_half),
        },
        "trades": out_trades,
        "signals": signals_out,
        "signals_truncated": len(confirmed) > limit,
        "skipped_reasons": skipped_reasons,
        "time_stats": time_stats(trades),
        "hold_stats": hold_stats(out_trades),
        "weekday_split": weekday_split(trades, eff.get("friday_close_before_min") or 0.0),
        "pending": pending_out[-3000:],
        "ready_now": ready_now,
        "atr_now": atr_now(atr, candles_all, eff),     # стоп / тейки в ATR: ATR на последней минутной свече (бот строит по нему план входа от текущей цены); иначе None
        "hold_now": ({"long": bool(hold(1, 1 << 62)), "short": bool(hold(-1, 1 << 62)), "report_ts": sigs[-1][0]} if hold is not None else None),     # «SL не ставить, пока метрики сильны»: по ПОСЛЕДНЕМУ отчёту (бот ставит / снимает стоп на бирже)
        "last_signals": last_signals,                  # самые свежие подтверждённые сигналы (для бота: список signals обрезается по первым 5000)
        "equity": equity,
        "monthly": list(monthly.values()),
        "top": top,
        "trend": {"enabled": bool(allow), "blocked": trend_blocked, "confirmed": len(confirmed)},
        "coin_index": coin_info,
        "dual": dual_info,
        "platform": platform,
    })


def atr_now(atr, candles, eff):
    """ATR на момент последней минутной свечи (конец свечи): {value, ts, tf, period}; None — ATR не нужен или ещё не прогрет / равен нулю. По закрытой свече таймфрейма, как при входе в бэктесте."""
    if not atr or not len(candles):
        return None
    ts = candles[-1][0] + 60_000
    value = atr["at"](ts)
    return None if value is None else {"value": value, "ts": ts, "tf": eff["atr_tf"], "period": eff["atr_period"]}


def run_montecarlo(store: DataStore, defaults: dict, req, available_fn=None) -> dict:
    """Монте-Карло по сделкам основной стратегии (топ-коины не входят). Сам бэктест считается как обычно, потом сделки превращаются в доходности
    (доля баланса на входе при сложном проценте, доля начального депозита — при простом) и прогоняются в разном порядке."""
    params = BacktestParams(**req.model_dump(exclude={"runs", "mode", "seed"}, exclude_unset=True))
    res = run_backtest(store, defaults, params, available_fn=available_fn)
    eff = res["params"]
    compound = bool(eff.get("compound", True))
    returns = []
    for t in res["trades"]:
        base = t.get("bal_entry") if compound else eff["deposit"]
        if base and base > 0:
            returns.append(t["pnl_usd"] / base)
    out = montecarlo.run(returns, req.runs, req.mode, compound, req.seed)
    if out is None:
        raise ParamError("Для Монте-Карло нужно минимум 2 сделки")
    return _clean({**out, "symbol": res["symbol"], "source": res["source"]})
