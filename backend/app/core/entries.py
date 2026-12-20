"""Генерация точек входа из потока отчётов + необязательные фильтры (ликвидации, «остывание» метрик).

entries(signals, ...) -> [(ts_ms, d)], d = +1 лонг / -1 шорт. Без фильтров ведёт себя так же, как Confirmer в боте.

Фильтры (оба действуют только на отчёте, где серия подтверждена):

  cool  — «заходить, когда метрики начали остывать». Внутри текущей серии подряд идущих подходящих отчётов:
          {"metric": "scalp"|"local", "drop": x}      лонг: метрика ушла вниз от максимума серии на >= x
                                                      (шорт зеркально: поднялась от минимума серии на >= x);
          {"metric": ..., "declines": k}              метрика k отчётов подряд двигалась в «остывающую» сторону.
  liq   — «заходить, когда закончились ликвидации» (для лонга смотрим ликвидации лонгов, для шорта — шортов):
          {"hours": L, "frac": f, "pct": p}           за последние L часов был всплеск (максимум >= p-го перцентиля
                                                      прошлых значений; p=0 — достаточно max > 0), а сейчас значение
                                                      <= f * максимум, т.е. ликвидации спали.
          Перцентиль считается только по прошлым отчётам — заглядывания в будущее нет.

Момент входа (cross) — на какой именно отчёт серии приходится вход; задаётся отдельно для лонга и шорта и касается одного порога (метрики Scalp / Local / Global).
Направление — по самому значению метрики, одинаково для лонга и шорта: «вверх» — значение стало выше порога, «вниз» — ниже. Условие лонга «метрика ≥ порога», шорта «метрика ≤ порога»,
поэтому для лонга «вверх» — это вход в зону порога, а «вниз» — выход из неё; для шорта наоборот. Вход в зону (лонг вверх / шорт вниз):
  вход один раз за серию, на отчёте, где метрика пересекла порог: прошлый отчёт был за порогом, этот — в пределах; остальные пороги на этом отчёте выполняются и подтверждение набрано
  (серия из confirm отчётов подряд, начавшаяся с пересечения); если вход задержал фильтр (cool / liq), он будет на первом отчёте серии, где фильтры пройдены.
Выход из зоны (лонг вниз / шорт вверх):
  вход на отчёте, где метрика вышла за порог: до этого условие входа выполнялось confirm отчётов подряд, а на этом метрика «за порогом» при остальных выполненных порогах.
  Фильтры cool/liq считаются так, будто отчёт пересечения ещё входит в серию (откат от максимума серии, ликвидации на этом отчёте).
Режим по умолчанию — level: вход на каждом отчёте, где серия подтверждена (как раньше).
"""
import csv
import logging
import math
import sys
from bisect import bisect_right, insort
from collections import deque
from datetime import datetime

from .signal_parser import parse_liquidation, parse_signal, parse_top_coin, should_long, should_short


# по умолчанию csv не читает поля длиннее 128 КБ («field larger than field limit»): в истории бывают очень длинные сообщения
# (или лишняя кавычка, склеившая строки), поэтому лимит поднят; такие строки попадают в лог
csv.field_size_limit(min(sys.maxsize, 2 ** 30))
TEXT_WARN = 100_000
log = logging.getLogger("entries")


def _ts(s):
    return int(datetime.fromisoformat(s).timestamp() * 1000)


def load_signals(path):
    """[(ts, local, scalp, liq_long_k, liq_short_k, top_coin, top_value, global)] — global (Deep Global) может быть None, если его нет в отчёте; ликвидации из колонок liq_*_k или из текста, иначе None;
    топ-коин (тикер как в отчёте и его значение) берётся из текста отчёта, если он там есть."""
    out = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if not r["deep_local"] or not r["deep_scalp"]:
                continue
            ll = ls = None
            if r.get("liq_long_k") not in (None, ""):
                ll, ls = float(r["liq_long_k"]), float(r["liq_short_k"])
            else:
                liq = parse_liquidation(r.get("text") or "")
                if liq:
                    ll, ls = liq["long"], liq["short"]
            top = parse_top_coin(r.get("text") or "")
            if len(r.get("text") or "") > TEXT_WARN:
                log.warning("%s: строка id=%s содержит текст на %d символов — возможно, в файле лишняя кавычка (строки склеились)", path, r.get("id"), len(r["text"]))
            dg = None
            if r.get("deep_global") not in (None, ""):
                dg = float(r["deep_global"])
            else:
                dg = (parse_signal(r.get("text") or "") or {}).get("global")
            out.append((_ts(r["date_utc"]), float(r["deep_local"]), float(r["deep_scalp"]), ll, ls,
                        top["coin"] if top else None, top["value"] if top else None, dg))
    out.sort(key=lambda x: x[0])
    return out


def attach_liq(signals, liq_signals, max_age_h=3.0):
    """Подставляет в отчёты ликвидации из другого файла (последняя запись не старше max_age_h часов)."""
    series = [(s[0], s[3], s[4]) for s in liq_signals if s[3] is not None]
    keys = [x[0] for x in series]
    out, hit = [], 0
    for s in signals:
        k = bisect_right(keys, s[0]) - 1
        if k >= 0 and s[0] - keys[k] <= max_age_h * 3.6e6:
            out.append((*s[:3], series[k][1], series[k][2], *s[5:]))
            hit += 1
        else:
            out.append((*s[:3], None, None, *s[5:]))
    return out, hit


def _advance(s, d, m):
    """Серия подряд идущих подходящих отчётов продолжается отчётом со значением метрики остывания m (d: +1 лонг / -1 шорт)."""
    s["streak"] += 1
    s["ext"] = m if s["ext"] is None else (max(s["ext"], m) if d == 1 else min(s["ext"], m))
    cooling = s["prev"] is not None and ((m < s["prev"]) if d == 1 else (m > s["prev"]))
    s["dec"] = s["dec"] + 1 if cooling else 0
    s["prev"] = m


def _split(d, metric, local_min, scalp_min, global_min, short, short_global_max, long_cap, short_floor):
    """Условие входа стороны d, разделённое по выбранной метрике: (rest, level).
    rest(sig)  — все остальные условия (пороги других метрик и границы диапазона DS), порог выбранной метрики не проверяется;
    level(sig) — выбранная метрика есть в отчёте и в пределах своего порога (лонг: не ниже, шорт: не выше)."""
    if d == 1:
        thr = {"local": local_min, "scalp": scalp_min, "global": global_min}.get(metric)
    else:
        thr = None if short is None else {"local": short[0], "scalp": short[1], "global": short_global_max}.get(metric)
    if metric not in ("scalp", "local", "global"):
        raise ValueError(f"метрика {metric!r}: допустимы scalp, local, global")
    if thr is None or not math.isfinite(thr):
        raise ValueError(f"пересечение порога {metric}: у этой метрики нет порога входа")
    if d == 1:
        lo, sc, gl = local_min, scalp_min, global_min
        if metric == "local":
            lo = -math.inf
        elif metric == "scalp":
            sc = -math.inf
        else:
            gl = None
        rest = lambda s: should_long(s, lo, sc, gl, long_cap)
        level = lambda s: s[metric] is not None and s[metric] >= thr
    else:
        lo, sc = short
        gl = short_global_max
        if metric == "local":
            lo = math.inf
        elif metric == "scalp":
            sc = math.inf
        else:
            gl = None
        rest = lambda s: should_short(s, lo, sc, gl, short_floor)
        level = lambda s: s[metric] is not None and s[metric] <= thr
    return rest, level


def entries(signals, local_min, scalp_min, confirm=1, short=None, liq=None, cool=None, global_min=None, short_global_max=None, pending=None, state=None, ds_range=None, long_pred=None, gate=None, cross=None):
    """ds_range — необязательный диапазон DS (Scalp): (верхняя граница для лонга, нижняя граница для шорта); None в элементе — без границы. Выше верхней границы лонг не открывается, ниже нижней — шорт.
    gate — необязательный дополнительный фильтр («И») к условию входа: функция от отчёта {local, scalp, global, ts} -> bool для обеих сторон (режим «Deep + Coin Index») либо пара (для лонга, для шорта), элемент None — без фильтра (режим «Два источника»).
    long_pred — необязательное СВОЁ условие входа в лонг вместо порогов Deep (режим Coin Index): функция от отчёта {local, scalp, global, ts} -> bool; шорт в этом режиме задаёт вызывающий (short=None).
    global_min / short_global_max — необязательные пороги Deep Global для лонга (≥) и шорта (≤); None — метрика не участвует.
    pending — список, в который добавляются (ts, d, waiting): отчёты, где серия УЖЕ подтверждена, но вход ждёт фильтр; waiting = {"cool": …, "liq": …} с цифрами:
    чего не хватает (откат метрики / ликвидации). Фильтр тренда применяется снаружи (service), здесь его нет.
    state — необязательный словарь для докладывания новых отчётов: на выходе в нём лежит снимок состояния после последнего отчёта (state["n"] — сколько отчётов
    обработано); если на входе в нём уже есть снимок (и первые state["n"] отчётов не изменились — это проверяет вызывающий), обрабатываются только отчёты после него,
    а результат тот же, что при расчёте с нуля: каждый отчёт зависит только от предыдущих.
    cross — необязательный момент входа по сторонам: {1: (метрика, режим), -1: (метрика, режим)}, метрика scalp | local | global, режим up | down — направление пересечения по значению метрики (level и отсутствие записи — как раньше);
    метрика должна иметь конечный порог на этой стороне, у режима Coin Index (long_pred) лонг по пересечению не бывает (ValueError)."""
    long_cap, short_floor = ds_range or (None, None)
    sides = [(1, long_pred or (lambda s: should_long(s, local_min, scalp_min, global_min, long_cap)))]
    if short is not None:
        sides.append((-1, lambda s: should_short(s, *short, short_global_max, short_floor)))
    cross = {d: x for d, x in (cross or {}).items() if x and x[1] in ("up", "down") and d in dict(sides)}
    rests, levels = {}, {}                                                      # для сторон с пересечением: «остальные условия» (без порога выбранной метрики) и «метрика в пределах порога»
    for d, (cm, _mode) in cross.items():
        if d == 1 and long_pred:
            raise ValueError("пересечение порога для лонга не работает в режиме Coin Index")
        rests[d], levels[d] = _split(d, cm, local_min, scalp_min, global_min, short, short_global_max, long_cap, short_floor)
    if gate is not None:
        gl, gs = gate if isinstance(gate, tuple) else (gate, gate)             # один фильтр на обе стороны или свой для лонга и для шорта (None — без фильтра)
        gt = {1: gl, -1: gs}
        sides = [(d, (lambda s, f=f, g=gt[d]: f(s) and (g is None or g(s)))) for d, f in sides]
        rests = {d: (lambda s, f=f, g=gt[d]: f(s) and (g is None or g(s))) for d, f in rests.items()}
    st = {d: {"streak": 0, "ext": None, "prev": None, "dec": 0} for d, _ in sides}
    for d in cross:
        st[d].update(t=None, cross=False, fired=False)                         # t — метрика на прошлом отчёте в пределах порога; cross — серия началась с пересечения порога (вход в зону); fired — вход по этой серии уже был
    window = {1: deque(), -1: deque()}   # монотонная очередь для скользящего максимума
    past = {1: [], -1: []}               # отсортированные прошлые значения ликвидаций
    metric = (cool or {}).get("metric", "scalp")
    out, pend_all, start = [], [], 0
    if state and state.get("n"):                  # продолжаем со снимка (копии, чтобы не испортить сохранённый)
        start = state["n"]
        st = {d: dict(v) for d, v in state["st"].items()}
        window = {d: deque(v) for d, v in state["window"].items()}
        past = {d: list(v) for d, v in state["past"].items()}
        out, pend_all = list(state["out"]), list(state["pending"])
        if pending is not None:
            pending.extend(pend_all)
    for row in signals[start:]:
        sts, loc, scalp = row[:3]
        liqv = {1: row[3] if len(row) > 3 else None, -1: row[4] if len(row) > 4 else None}
        sig = {"local": loc, "scalp": scalp, "global": row[7] if len(row) > 7 else None, "ts": sts}
        m = sig[metric]
        thr, mx = {}, {}
        if liq:
            for d in (1, -1):
                v = liqv[d]
                if v is None:
                    continue
                w = window[d]
                while w and w[0][0] < sts - liq["hours"] * 3.6e6:
                    w.popleft()
                while w and w[-1][1] <= v:
                    w.pop()
                w.append((sts, v))
                mx[d] = w[0][1]
                p = liq.get("pct", 0)
                thr[d] = 0.0 if p <= 0 else (past[d][int(len(past[d]) * p / 100)] if len(past[d]) >= 50 else float("inf"))
        chosen = 0
        for d, pred in sides:
            s = st[d]
            x = cross.get(d)
            ref = s                                                  # состояние серии, по которому считается фильтр «остывания»
            if x is None:
                if pred(sig) and m is not None:          # нет значения метрики остывания (например, Deep Global) — отчёт серию не продолжает
                    _advance(s, d, m)
                else:
                    s.update(streak=0, ext=None, prev=None, dec=0)
                ok = s["streak"] >= confirm
            else:
                cm, mode = x
                enter = (mode == "up") == (d == 1)            # вход в зону порога (лонг вверх, шорт вниз) или выход из неё
                lvl, rest_ok = levels[d](sig), rests[d](sig)
                was, ok = s["streak"], False
                if rest_ok and lvl and m is not None:
                    if not was:
                        s["cross"] = s["t"] is False         # серия началась с пересечения порога: на прошлом отчёте метрика была за порогом
                    _advance(s, d, m)
                    ok = enter and s["streak"] >= confirm and s["cross"] and not s["fired"]
                else:
                    if not enter and rest_ok and not lvl and sig[cm] is not None and m is not None and was >= confirm:
                        ref = dict(s)                        # серия была подтверждена, а на этом отчёте метрика ушла за порог: вход; фильтры — как будто отчёт ещё в серии
                        _advance(ref, d, m)
                        ok = True
                    s.update(streak=0, ext=None, prev=None, dec=0, cross=False, fired=False)
                s["t"] = lvl
            waiting = {}
            if ok and cool:
                if "drop" in cool:
                    have = (ref["ext"] - m) if d == 1 else (m - ref["ext"])
                    if not (have >= cool["drop"] - 1e-9 and have > 0):
                        waiting["cool"] = {"kind": "drop", "metric": metric, "need": cool["drop"], "have": max(have, 0.0), "ext": ref["ext"], "now": m}
                elif ref["dec"] < cool["declines"]:
                    waiting["cool"] = {"kind": "declines", "metric": metric, "need": cool["declines"], "have": ref["dec"]}
            if ok and liq:
                if d not in mx:
                    waiting["liq"] = {"reason": "no_data"}
                elif mx[d] <= 0 or mx[d] < thr[d]:
                    waiting["liq"] = {"reason": "no_spike", "hours": liq["hours"], "max": mx[d], "thr": None if thr[d] == float("inf") else thr[d]}
                elif liqv[d] > liq["frac"] * mx[d]:
                    waiting["liq"] = {"reason": "not_calmed", "now": liqv[d], "max": mx[d], "limit": liq["frac"] * mx[d], "frac": liq["frac"]}
            if ok and waiting:
                pend_all.append((sts, d, waiting))
                if pending is not None:
                    pending.append((sts, d, waiting))
            ok = ok and not waiting
            if ok and not chosen:
                chosen = d
                if x is not None and (x[1] == "up") == (d == 1):
                    s["fired"] = True                            # один вход на серию: следующие отчёты той же серии входа не дают
        if liq:
            for d in (1, -1):
                if liqv[d] is not None:
                    insort(past[d], liqv[d])
        if chosen:
            out.append((sts, chosen))
    if state is not None:
        state.clear()
        state.update(n=len(signals), st=st, window=window, past=past, out=list(out), pending=pend_all)
    return out
