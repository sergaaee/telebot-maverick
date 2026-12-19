"""Режим «TradFi» в бэктесте: расчёт движком (engine.py) по данным marketdata.db и приведение результата к тому же виду, что отдаёт обычный бэктест,
чтобы страница показывала его так же: график со сделками и сигналами, статистика, таблица сделок, «ждёт», переходы по сигналам.

Что считается иначе, чем в других режимах (и почему):
  * вход — по закрытию минутной свечи, закрывшейся в момент снимка стакана (не дальше 300 с до него), а не по открытию следующей свечи;
  * порядок цен внутри минуты неизвестен: стоп проверяется раньше тейков, неясные случаи считаются худшим исходом (в ответе — сколько их было);
  * размер сделки считает движок: маржа — доля от депозита (при сложном проценте — от счёта), пока не хватает свободной маржи, вход пропускается;
  * комиссия — за сторону, как везде в Maverick; движку (там % от объёма за вход и выход вместе) передаётся удвоенная: fee_pct = 200 * fee;
  * статистика «Лонг» и «Шорт» — срез общей симуляции по стороне (сделки те же, что в таблице), а не отдельные симуляции, как в tradfi_smart;
    строка «Всего» в цифрах дашборда tradfi_smart лежит в ответе в tradfi.total (для сверки с сохранёнными результатами наборов; строки «Лонг» и «Шорт» дашборда
    считает scripts/tradfi_parity.py).
В общий мониторинг и в бота крипто-конфигов режим не входит (botconfigs.validate и мониторинг его не принимают): сигналы в Telegram по настройкам бэктеста и автоторговлю по ним ведёт notify.py (отдельный поток, свои подписки, исполнение — autotrade.py).
"""
import logging
import math
from bisect import bisect_left, bisect_right
from datetime import datetime, timezone

from ..core import backtest
from ..schemas import TradfiParams
from . import engine as E
from . import shared
from .now import now_values
from .schema import instrument_of
from .store import Minutes
from .week import is_weekend

INF = math.inf
SOURCE_LABELS = {"snapshot": "снимок стакана раз в 30 минут", "average": "среднее за 30 минут", "l4": "L4, среднее за 30 минут"}
REASON = {"take": "TP", "stop": "SL", "breakeven": "BE", "liquidation": "LIQ", "reverse": "REV", "weekend": "WKND"}
LABEL = {"stop": "SL", "breakeven": "BE", "liquidation": "LIQ", "reverse": "REV", "weekend": "WKND", "open": "OPEN"}
SKIP_TEXT = {"busy": "позиция этой стороны уже открыта (лимит позиций)", "funds": "не хватает свободной маржи",
             "weekend": "выходные", "no_candle": "нет минутной свечи в момент сигнала",
             "atr": "ATR недоступен (не прогрет или равен нулю)", "cancel": "лимитка отменена: пришёл обратный сигнал", "pending": "лимитка ждёт исполнения"}      # «лимитка не исполнилась за N ч» — со сроком, см. run_tradfi
SIGNALS_LIMIT = 5000


def _ParamError(text):
    from ..service import ParamError            # service.py сам импортирует этот модуль только внутри run_backtest, поэтому здесь можно позже
    return ParamError(text)


def fee_percent(fee_per_side):
    """Комиссия за сторону (доля, как в Maverick: 0.0005 = 0.05 %) -> % от объёма за вход и выход вместе, как считает движок."""
    return 200.0 * float(fee_per_side)


def saved_settings(eff, source):
    """Набор настроек для движка: общие поля Maverick (депозит, доля, плечо, сложный процент, выходные) + поля tradfi (вид набора tradfi_smart)."""
    tf = eff.get("tradfi")
    tf = tf if isinstance(tf, dict) else (TradfiParams(signals=E.DEFAULT_SIGNALS).model_dump() if tf is None else dict(tf))
    trade = {k: tf[k] for k in ("streakUp", "streakDown", "streakMode", "maxLong", "maxShort", "reverse", "limitPct", "limitDir", "limitTtl") if k in tf}
    trade["exits"] = {side: dict(tf["exits"][side]) for side in E.SIDE_SIGN} if tf.get("exits") else {}
    trade.update(deposit=str(eff["deposit"]), share=str(eff["trade_pct"]), leverage=str(eff["leverage"]), compound=bool(eff.get("compound", True)),
                 weekendNoEntry=bool(eff.get("weekend_no_entry")), weekendClose=bool(eff.get("weekend_close")), fee="0")
    return {"signals": tf.get("signals") or [], "trade": trade, "trend": tf.get("trend") or {}, "incomplete": bool(tf.get("incomplete")), "source": source}


def be_ts(trade, fills, after_tp1, m):
    """Время переноса стопа в безубыток: после первого тейка (если включено) или по движению цены (свеча be_index) — что раньше; None — стоп не переносился."""
    at = [f["ts"] for f in fills if f["label"] == "TP1"][:1] if after_tp1 else []
    if trade.be_index is not None:
        at.append(m.start[trade.be_index] * 1000)
    return min(at) if at else None


def _slice(m, lo, hi):
    return m if (lo == 0 and hi == len(m)) else Minutes(m.start[lo:hi], m.end[lo:hi], m.o[lo:hi], m.h[lo:hi], m.l[lo:hi], m.c[lo:hi], parent=m.parent or m)


def _date_ms(text, end=False):
    d = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(d.timestamp()) + (86_400 - 1 if end else 0)


def _trend_lines(side, arrow_trend, direction):
    """Что мешает входу по тренду, человеческим языком."""
    out = []
    word = "выше" if direction == "above" else "ниже"
    if arrow_trend["against"]:
        out.append(f"тренд: цена не {word} {', '.join(arrow_trend['against'])}")
    if arrow_trend["unknown"]:
        out.append(f"тренд: для {', '.join(arrow_trend['unknown'])} ещё нет истории")
    return out


def run_tradfi(store, eff, now_ms=None):
    """Бэктест режима TradFi. eff — эффективные параметры (effective_params). Возвращает тот же словарь, что run_backtest."""
    from ..service import _clean, _extra_stats, hold_stats, time_stats, SPLIT_REASONS
    t = store.tradfi
    why = t.problem()
    if why:
        raise FileNotFoundError(f"Нет базы режима TradFi: {why}. Скопируйте marketdata.db (download/to_sqlite.py в tradfi_smart) и укажите путь в TRADFI_DB")
    symbol = eff.get("symbol")
    instrument = instrument_of(symbol)
    if not instrument:
        raise _ParamError("Режим TradFi работает только с инструментами TradFi: выберите XYZ100, SP500, SILVER, CL или GOLD")
    try:
        info = t.info(instrument)
    except KeyError as e:
        raise _ParamError(str(e.args[0]))
    if not info["ready"]:
        raise _ParamError(f"По инструменту {instrument} в базе нет данных: нужны минутные свечи и стакан")
    tf = eff.get("tradfi")
    source = (tf or {}).get("source") if isinstance(tf, dict) else None
    source = source or t.default_source(instrument)
    if source not in info["sources"]:
        raise _ParamError(f"Для {instrument} нет данных стакана «{SOURCE_LABELS.get(source, source)}»: доступны {', '.join(info['sources'])}")
    try:
        book, trend_meta = t.book(instrument, source)
    except (FileNotFoundError, KeyError) as e:
        raise _ParamError(str(e.args[0]) if e.args else str(e))
    minutes = t.minutes(instrument)
    if not len(minutes) or not book:
        raise _ParamError("Нет данных: в базе нет свечей или снимков стакана")
    warnings = []

    t0 = _date_ms(eff["date_from"]) if eff.get("date_from") else None
    t1 = _date_ms(eff["date_to"], end=True) if eff.get("date_to") else None
    times = [s.time for s in book]
    s_lo = bisect_left(times, t0) if t0 is not None else 0
    s_hi = bisect_right(times, t1) if t1 is not None else len(times)
    snaps = book[s_lo:s_hi]
    if not snaps:
        raise _ParamError("В выбранном диапазоне дат нет снимков стакана")
    m_lo = bisect_left(minutes.start, t0) if t0 is not None else 0
    m_hi = bisect_right(minutes.start, t1) if t1 is not None else len(minutes)
    m = _slice(minutes, m_lo, m_hi)
    if not len(m):
        raise _ParamError("В выбранном диапазоне дат нет свечей")

    fee_pct = fee_percent(eff["fee"])
    comp = shared.compute(store.tradfi, instrument, saved_settings(eff, source), snaps, info["depths"], trend_meta, m, info["max_leverage"], source, fee=fee_pct, rows=("total",))
    if comp.params is None or not comp.scanner.active:
        raise _ParamError(" ".join(comp.problems) or "Настройки заполнены неверно")
    if comp.first_time is None:
        raise _ParamError("Ни у одного снимка стакана нет минутной свечи (не дальше 5 минут до него): проверьте, что свечи докачаны")
    params = comp.params
    deposit = params["deposit"]
    engine_trades, engine_skipped = comp.rows["total"]
    engine_trades = sorted(engine_trades, key=lambda t_: (t_.open_index, t_.entry_index))       # вход лимиткой исполняется позже сигнала: по времени открытия
    limit = params.get("limit")
    skip_text = {**SKIP_TEXT, "limit": f"лимитка не исполнилась за {E.fmt(limit['ttl'])} ч"} if limit else SKIP_TEXT
    last = len(m) - 1
    last_close = m.c[last]
    by_time = {s.time: (s, res) for s, res in comp.found}

    # ---- сделки в формате Maverick ----
    def fill_ts(f):
        return (m.end[f.index] if f.reason in ("reverse", "weekend") else m.start[f.index]) * 1000

    def label(f):
        return f"TP{f.take}" if f.reason == "take" else LABEL[f.reason]

    trades = []
    for n, tr in enumerate(engine_trades, 1):
        d = tr.side
        side = "long" if d == 1 else "short"
        fills = [{"ts": fill_ts(f), "price": f.price, "share": f.share, "label": label(f)} for f in tr.fills]
        pnl = sum(f.pnl for f in tr.fills)
        done = sum(f.share for f in tr.fills)
        if tr.exit_index == INF:                      # данные кончились раньше закрытия: остаток оценивается по закрытию последней свечи
            rest = max(1.0 - done, 0.0)
            tail = E.Fill(last, last_close, rest, "open")
            tail.pnl = E.fill_pnl(tr, tail, fee_pct)
            pnl += tail.pnl
            fills.append({"ts": m.start[last] * 1000, "price": last_close, "share": rest, "label": "OPEN"})
            reason = "OPEN"
        else:
            reason = REASON[tr.fills[-1].reason]
        total_share = sum(f["share"] for f in fills) or 1.0
        entry_ts = (m.end[tr.entry_index] if tr.fill_index is None else m.start[tr.fill_index]) * 1000       # лимитка исполнилась внутри свечи fill_index
        signal_time = comp.time_of.get((tr.entry_index, d))
        exit_cfg = params["exits"][d]
        out = {
            "n": n, "side": side, "signal_ts": (signal_time or m.end[tr.entry_index]) * 1000, "entry_ts": entry_ts, "exit_ts": fills[-1]["ts"],
            "entry": tr.entry, "exit": fills[-1]["price"], "exit_avg": sum(f["share"] * f["price"] for f in fills) / total_share,
            "tp": tr.takes[-1], "tps": tr.takes, "tp_shares": [x["share"] for x in exit_cfg["takes"]], "sl": tr.stop, "be": exit_cfg["breakeven"],
            "be_ts": be_ts(tr, fills, exit_cfg["breakeven"], m),
            "tp_hits": sum(1 for f in fills if f["label"].startswith("TP")), "fills": fills, "reason": reason,
            "pnl_pct": pnl / tr.size * 100, "pnl_usd": pnl, "notional": tr.size, "margin": tr.margin,
            "hold_h": (fills[-1]["ts"] - entry_ts) / 3.6e6, "bal_entry": tr.cash,
            "local": None, "scalp": None, "global": None, "liq_long_k": None, "liq_short_k": None, "leg": 1, "group": n,
        }
        if tr.ambiguous:
            out["ambiguous"] = True
        if tr.fill_index is not None:                 # как у лимитных входов крипто-бэктеста: таблица сделок показывает путь «сигнал → уровень → время ожидания»
            out["limit"] = {"level": tr.entry, "ref": tr.ref, "dir": limit["dir"], "wait_h": (m.start[tr.fill_index] - m.end[tr.entry_index]) / 3600}
        if tr.liquidation is not None:
            out["liquidation"] = tr.liquidation
        if tr.atr is not None:                        # стоп и/или тейки в ATR: ATR на вход (в цене); % расстояний — как применены к этой сделке
            out["atr"] = tr.atr
            out["sl_pct"], out["tp_pcts"] = tr.stop_pct, list(tr.takes_pct)
        if signal_time in by_time:
            snapshot, res = by_time[signal_time]
            color = "up" if d == 1 else "down"
            own = [r for r in res["hits"] if r.color == color]
            arrow = res["arrows"].get(color) or {}
            used = sorted({c[0] for r in own for c in r.conditions})
            out["tradfi"] = {"rules": [E.describe_rule(r) for r in own], "numbers": [r.number for r in own],
                             "values": [{"depth": info["depths"][i], "value": snapshot.ratios[i]} for i in used],
                             "ratios": dict(zip(info["depths"], snapshot.ratios)), "streak": {"length": arrow.get("length"), "need": arrow.get("need")}}
        trades.append(out)

    # ---- сигналы: стрелки, давшие вход, и стрелки, которые остановил фильтр тренда ----
    skipped_by = {}
    for side_, index, reason in engine_skipped:
        ts = comp.time_of.get((index, side_))
        if ts is not None:
            skipped_by[(ts, side_)] = skip_text[reason]
    taken = {(t_["signal_ts"] // 1000, 1 if t_["side"] == "long" else -1) for t_ in trades}
    confirmed, blocked = [], set()                       # [(время снимка, сторона)]
    arrows_n = {"up": 0, "down": 0}
    blocked_n = {"up": 0, "down": 0}
    entries_n = {"up": 0, "down": 0}
    for snapshot, res in comp.found:
        for color, arrow in res["arrows"].items():
            arrows_n[color] += 1
            d = 1 if color == "up" else -1
            if arrow["trend"]:
                blocked_n[color] += 1
                confirmed.append((snapshot.time, d))
                blocked.add((snapshot.time, d))
            elif arrow["entry"]:
                entries_n[color] += 1
                confirmed.append((snapshot.time, d))

    def why_not(ts, d):
        if (ts, d) in blocked:
            return "против тренда"
        return skipped_by.get((ts, d))

    def sig_out(ts, d):
        key = (ts, d)
        return {"ts": ts * 1000, "side": "long" if d == 1 else "short", "taken": key in taken, "trend_blocked": key in blocked,
                "reason": None if key in taken else (why_not(ts, d) or "другое")}

    signals_out = [sig_out(ts, d) for ts, d in confirmed[:SIGNALS_LIMIT]]
    last_signals = [sig_out(ts, d) for ts, d in confirmed[-30:]]
    skipped_reasons = {}
    for ts, d in confirmed:
        if (ts, d) not in taken:
            r = why_not(ts, d) or "другое"
            skipped_reasons[r] = skipped_reasons.get(r, 0) + 1
    if comp.missing:
        skipped_reasons[SKIP_TEXT["no_candle"]] = comp.missing
    limit_counts = {"filled": sum(1 for t_ in engine_trades if t_.fill_index is not None),
                    "unfilled": sum(1 for s_ in engine_skipped if s_[2] == "limit"), "cancelled": sum(1 for s_ in engine_skipped if s_[2] == "cancel"),
                    "pending": sum(1 for s_ in engine_skipped if s_[2] == "pending")}

    # ---- «ждёт»: стрелка есть, а входа нет — фильтр тренда или ещё не набрана серия отчётов подряд ----
    pend_items = {}
    last_time = snaps[-1].time
    prev_time = {snaps[i].time: snaps[i - 1].time for i in range(1, len(snaps))}
    for snapshot, res in comp.found:
        for color, arrow in res["arrows"].items():
            d = 1 if color == "up" else -1
            side = E.COLOR_SIDE[color]
            if arrow["trend"]:
                pend_items[(snapshot.time, d)] = {"waiting": ["trend"], "lines": _trend_lines(side, arrow["trend"], comp.settings["trend"][side]["direction"])}
            elif snapshot.time == last_time and not arrow["entry"] and arrow["need"] is not None and arrow["length"] < arrow["need"]:
                pend_items[(snapshot.time, d)] = {"waiting": ["streak"], "lines": [f"серия отчётов подряд: {arrow['length']} из {fmt_num(arrow['need'])}"]}
    pending_out = [{"ts": ts * 1000, "side": "long" if d == 1 else "short", "waiting": it["waiting"], "lines": it["lines"],
                    "run_start": (prev_time.get(ts), d) not in pend_items} for (ts, d), it in sorted(pend_items.items())]
    ready_now = []
    for p in pending_out:
        if p["ts"] != last_time * 1000:
            continue
        open_same = any(t_["reason"] == "OPEN" and t_["side"] == p["side"] for t_ in trades)
        if open_same:
            continue                                   # позиция этой стороны уже открыта, сигнал всё равно был бы пропущен
        ready_now.append({**p, "add": False})

    # ---- статистика, как в обычном бэктесте ----
    span_ms = (m.start[last] * 1000 - trades[0]["entry_ts"]) if trades else 0
    split_ts = snaps[len(snaps) // 2].time * 1000
    first_half = [t_ for t_ in trades if t_["entry_ts"] < split_ts]
    second_half = [t_ for t_ in trades if t_["entry_ts"] >= split_ts]
    equity_curve = E.equity_curve(m, engine_trades, comp.start, deposit)
    peak, dd_usd, dd_pct, low = deposit, 0.0, 0.0, deposit
    for value in equity_curve:
        peak = max(peak, value)
        low = min(low, value)
        if peak > 0:
            dd_usd = max(dd_usd, peak - value)
            dd_pct = max(dd_pct, (peak - value) / peak * 100)

    def block(items):
        return {**backtest.stats(items), **_extra_stats(items, span_ms, deposit)}

    equity, cum = [], 0.0
    if trades:
        equity.append([trades[0]["entry_ts"], 0.0])
    for t_ in sorted(trades, key=lambda x: (x["exit_ts"], x["entry_ts"])):
        cum += t_["pnl_usd"]
        equity.append([t_["exit_ts"], cum])
    monthly = {}
    for t_ in trades:
        month = datetime.fromtimestamp(t_["exit_ts"] / 1000, timezone.utc).strftime("%Y-%m")
        row = monthly.setdefault(month, {"month": month, "trades": 0, "pnl_usd": 0.0, "wins": 0})
        row["trades"] += 1
        row["pnl_usd"] += t_["pnl_usd"]
        row["wins"] += t_["pnl_usd"] > 0

    # ---- предупреждения ----
    lev = params["leverage"]
    for d, name in ((1, "лонга"), (-1, "шорта")):
        move = E.liquidation_move(d, lev, params["maintenance"])
        if (params["exits"][d].get("atr") or {}).get("stop"):            # стоп в ATR: расстояние у каждой сделки своё — считаем сделки, у которых стоп оказался не ближе ликвидации
            far = sum(1 for tr in engine_trades if tr.side == d and tr.stop_pct >= move)
            if far:
                warnings.append(f"Стоп {name} в ATR: у {far} сделок он не ближе ликвидации ({move:.2f} % при плече {E.fmt(lev)}×) — там сработала ликвидация и пропала вся маржа")
        elif params["exits"][d]["stop"] >= move:
            warnings.append(f"Стоп {name} {E.fmt(params['exits'][d]['stop'])} % не ближе ликвидации ({move:.2f} % при плече {E.fmt(lev)}×): вместо него сработает ликвидация и пропадёт вся маржа")
    if comp.missing:
        warnings.append(f"{comp.missing} входов без минутной свечи (не дальше 5 минут до снимка стакана) пропущены")
    ambiguous = sum(1 for t_ in trades if t_.get("ambiguous"))
    if ambiguous:
        warnings.append(f"{ambiguous} сделок: в одной минуте были и стоп, и тейк (или безубыток) — порядок цен неизвестен, засчитан худший исход"
                        + (" (при входе лимиткой по ходу цены — и стоп в минуте исполнения: он мог сработать раньше входа)" if limit and limit["dir"] == "breakout" else ""))
    if limit:
        parts = [f"{limit_counts['filled']} сделок открыты лимиткой"]
        parts += [f"{n} сигналов пропущены: {text}" for n, text in ((limit_counts["unfilled"], skip_text["limit"]), (limit_counts["cancelled"], SKIP_TEXT["cancel"])) if n]
        if limit_counts["pending"]:
            parts.append(f"{limit_counts['pending']} ордеров ещё ждут исполнения (данные кончились)")
        warnings.append("Вход лимиткой: " + "; ".join(parts) + ". В минуте исполнения тейки не засчитываются (порядок цен внутри минуты неизвестен), стоп — засчитывается")
    unknown = sum(1 for _, res in comp.found if res["unknown"])
    if unknown and not comp.settings["incomplete"]:
        warnings.append(f"{unknown} снимков стакана не проверены: данные на нужных глубинах ненадёжны (опция «Неполные данные» их учитывает)")
    if book[-1].time > minutes.end[-1] + E.MAX_ENTRY_LAG:
        warnings.append("Стакан новее свечей: последние снимки ещё без минутных свечей, входов по ним пока нет")
    for text in comp.problems:
        warnings.append(text)

    summary = E.summarize(m, comp.rows["total"], comp.start, params, equity_curve)         # «Всего» как в дашборде tradfi_smart (для сверки с сохранёнными результатами наборов)
    status = t.status(instrument)
    try:                                    # «сейчас»: последний минутный стакан и ожидаемое к следующему отчёту; для периода, закончившегося раньше данных, не показывается
        now = None if t1 is not None else now_values(t, instrument, source, [float(d) for d in info["depths"]], comp.scanner, params["weekend"]["noEntry"])
    except Exception as e:                  # шапка «сейчас» — дополнение: её сбой не должен ронять расчёт
        logging.getLogger("tradfi").warning("«сейчас»: %s: %s", type(e).__name__, e)
        now = None
    out = {
        "params": eff,
        "symbol": symbol,
        "source": {"id": source, "label": f"TradFi · {info['id'].upper()} · {SOURCE_LABELS[source]}", "liq_source": None},
        "warnings": warnings,
        "range": {"first_ts": snaps[0].time * 1000, "last_ts": last_time * 1000, "split_ts": split_ts, "candles_last_ts": m.start[last] * 1000},
        "stats": {
            "total": {**block(trades), "max_dd_real_usd": dd_usd, "max_dd_real_pct": min(dd_pct, 100.0), "min_equity_usd": low},
            "long": block([t_ for t_ in trades if t_["side"] == "long"]),
            "short": block([t_ for t_ in trades if t_["side"] == "short"]),
            "first_half": block(first_half),
            "second_half": block(second_half),
        },
        "trades": trades,
        "signals": signals_out,
        "signals_truncated": len(confirmed) > SIGNALS_LIMIT,
        "skipped_reasons": skipped_reasons,
        "time_stats": time_stats(trades),
        "hold_stats": hold_stats(trades),
        "weekday_split": weekday_split(trades, SPLIT_REASONS),
        "pending": pending_out[-3000:],
        "ready_now": ready_now,
        "hold_now": None,
        "last_signals": last_signals,
        "equity": equity,
        "monthly": list(monthly.values()),
        "top": {"enabled": False},
        "trend": {"enabled": any(comp.scanner.combos.values()), "blocked": sum(blocked_n.values()), "confirmed": len(confirmed)},
        "coin_index": None,
        "dual": None,
        "tradfi": {
            "instrument": info["id"], "coin": info["coin"], "max_leverage": info["max_leverage"], "depths": info["depths"], "source": source,
            "rules": [{"number": r.number, "color": r.color, "state": r.state, "matches": r.matches,
                       "text": E.describe_rule(r) if r.conditions else ""} for r in comp.scanner.signals],
            "required": comp.scanner.required, "once": comp.scanner.once,
            "arrows": {"up": arrows_n["up"], "down": arrows_n["down"], "entries": entries_n, "blocked": blocked_n, "unknown": unknown},
            "book": {"snapshots": len(book), "in_range": len(snaps), "first_ts": snaps[0].time * 1000, "last_ts": last_time * 1000},
            "missing": comp.missing, "ambiguous": ambiguous,
            "limit": {**limit, **limit_counts} if limit else None,
            "total": summary,
            "liquidation": {"long": E.liquidation_move(1, lev, params["maintenance"]), "short": E.liquidation_move(-1, lev, params["maintenance"])},
            "data": {"version": t.version(instrument), "status": status},
            "fee_pct": fee_pct,
            "now": now,
        },
    }
    return _clean(out)


def fmt_num(value):
    return E.fmt(value)


def weekday_split(trades, reasons):
    """Сделки по причине выхода отдельно для будней и выходных традиционных рынков (пятница 20:00 — понедельник 00:00 по Нью-Йорку); как в обычном бэктесте,
    закрытие ровно в начале выходных считается будним, «вошли» — отдельно по моменту входа."""
    out = {k: {"trades": 0, "reasons": {r: 0 for r in reasons}, "pnl_usd": 0.0, "wins": 0} for k in ("weekday", "weekend")}
    entered = {"weekday": 0, "weekend": 0}
    for t in trades:
        k = "weekend" if is_weekend(t["exit_ts"] // 1000 - 60) else "weekday"
        b = out[k]
        b["trades"] += 1
        b["reasons"][t["reason"] if t["reason"] in b["reasons"] else "TP"] += 1
        b["pnl_usd"] += t["pnl_usd"]
        b["wins"] += t["pnl_usd"] > 0
        entered["weekend" if is_weekend(t["entry_ts"] // 1000) else "weekday"] += 1
    return {**out, "entered": entered}
