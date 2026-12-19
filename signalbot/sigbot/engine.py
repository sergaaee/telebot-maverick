"""Расчёт по конфигу: бэктест (те же правила, что в интерфейсе), поиск НОВЫХ сигналов и план сделки от текущей цены."""
import os
import time

from app import service
from app.core import backtest, topcoins, tradingweek
from app.schemas import BacktestParams
from app.service import ParamError


from app.legacy_off import LEGACY_OFF  # noqa: E402  (общий список «выключено по умолчанию» для старых конфигов)


class EvalError(RuntimeError):
    pass


class AtrUnavailable(EvalError):
    """Стоп / тейки заданы в ATR, а ATR посчитать нельзя (свечей меньше периода, ATR равен нулю) или нет цены входа: план без расстояний не строится."""


class Cancelled(Exception):
    """Пользователь отменил подсчёт (/cancel)."""


def fingerprint(settings, params):
    """Меняется, когда изменились файлы истории, от которых зависит конфиг, — тогда нужен пересчёт."""
    out = []
    for sid in {params.get("source"), params.get("liq_source")} - {None}:
        src = settings.sources.get(sid)
        try:
            st = os.stat(src.file) if src else None
            out.append((sid, st.st_mtime_ns, st.st_size) if st else (sid, None))
        except OSError:
            out.append((sid, None))
    return tuple(sorted(out, key=str))


class Engine:
    def __init__(self, settings, store, markets=None, price_fn=None, candles_fn=None, windows_fn=None):
        self.s, self.store, self.markets = settings, store, markets
        self.price_fn = price_fn or (lambda symbol: None)
        self._candles_fn = candles_fn or self._download_candles
        self._windows_fn = windows_fn or self._download_windows

    # ---------- данные ----------
    def _download_candles(self, symbol, progress=None):
        backtest.fetch_candles(self.s.exchange, symbol, self.s.candle_tf, self.store.first_signal_ts(), str(self.s.cache_dir), progress=progress)

    def _download_windows(self, windows):
        for sym, a, b in windows:
            backtest.fetch_window(self.s.exchange, sym, self.s.candle_tf, a, b, str(self.s.cache_dir))

    def refresh_candles(self, symbol, progress=None):
        """Первичная загрузка или докачка хвоста свечей актива. Ошибка сети не фатальна, если свечи уже есть."""
        try:
            self._candles_fn(symbol, progress)
            self.store.reload_candles(symbol)
            return None
        except Cancelled:
            raise
        except BaseException as e:                      # fetch_candles завершается SystemExit при недоступной бирже
            if not self.store.has_candles(symbol):
                raise EvalError(f"Нет свечей {symbol} и не удалось их скачать: {e or type(e).__name__}") from None
            return f"свечи {symbol} не обновились: {e or type(e).__name__}"

    def available(self):
        try:
            return set(self.markets.symbols()) if self.markets else self.store.cached_symbols()
        except Exception:
            return self.store.cached_symbols()

    # ---------- расчёт ----------
    def evaluate(self, params):
        try:
            return service.run_backtest(self.store, self.s.defaults, BacktestParams(**{**LEGACY_OFF, **params}), available_fn=(self.markets.symbols if self.markets else None))
        except (ParamError, FileNotFoundError) as e:
            raise EvalError(str(e)) from None

    def report(self, params, ts):
        """Метрики отчёта, по которому пришёл сигнал: DG/DL/DS, ликвидации, топ-коин."""
        try:
            rows, _ = self.store.signals(params["source"], params.get("liq_source"))
        except (KeyError, FileNotFoundError):
            return {}
        row = next((r for r in reversed(rows) if r[0] == ts), None)
        if not row:
            return {}
        out = {"dl": row[1], "ds": row[2], "liq_long_k": row[3], "liq_short_k": row[4], "top_coin": row[5], "top_value": row[6], "dg": row[7] if len(row) > 7 else None}
        try:
            last = self.store.latest(params["source"])
            if last and last["ts"] == ts and out["dg"] is None:
                out["dg"] = last["dg"]
        except (KeyError, FileNotFoundError):
            pass
        return out

    @staticmethod
    def pyramid_limit(p):
        """Сколько доборов реально разрешено (как в сервисе: первая нога + доборы не больше 100% депозита)."""
        if not p.get("pyramid_enabled"):
            return 0
        room = int((100 - p["trade_pct"]) // p["pyramid_pct"])
        return max(0, min(p["pyramid_max"], room))

    @staticmethod
    def new_signals(result, last_ts, price=None):
        """Сигналы после last_ts, по которым стратегия ОТКРЫЛА БЫ новую позицию или (при пирамидинге) сделала бы ДОБОР. Повторные подтверждения
        той же серии, пока позиция открыта и доборы не разрешены, сигналами не считаются. Внутри диапазона свечей это `taken` из бэктеста;
        свежие сигналы, для которых свечи входа ещё нет, определяются по состоянию позиции на конец данных и порядку самих сигналов
        (паузы, лимит и интервал доборов учитываются так же, как в расчёте). Отсечённые фильтром тренда пропускаются.
        price — текущая цена актива: по ней проверяется «движение от последнего входа» для свежих сигналов добора (нет цены — это условие для них не проверяется).
        У возвращаемого сигнала есть `pyramid` (добор или нет) и `leg` (номер ноги)."""
        p = result["params"]
        candles_last = result["range"]["candles_last_ts"]
        trades = result["trades"]
        by_signal = {t["signal_ts"]: t for t in trades}
        for t in trades:                                             # доборы усреднённой позиции: сигнал добора -> номер ноги и новая средняя
            for k, a in enumerate(t.get("adds", [])[1:], 2):
                sig_ts = a.get("signal_ts")
                last_add = k - 1 == t.get("adds_n")
                by_signal[sig_ts] = {"leg": k, "pyramid": True, **({"avg_entry": t["entry"], "avg_tps": t["tps"], "avg_sl": t["sl"]} if last_add else {})}
        max_adds = Engine.pyramid_limit(p)
        gap_sig = (p.get("signal_gap_h") or 0) * 3.6e6
        gap_pyr = (p.get("pyramid_gap_h") or 0) * 3.6e6
        # состояние на конец свечей: какая позиция ещё открыта (ноги с причиной OPEN), сколько в ней доборов и когда открывалась
        open_side = next((t["side"] for t in trades if t["reason"] == "OPEN"), None)
        group = [t for t in trades if t.get("group") == trades[-1].get("group")] if trades else []
        adds = max((t.get("leg", 1) for t in group), default=1) - 1 + sum(t.get("adds_n", 0) for t in group)
        last_open_ts = min((t["entry_ts"] for t in group), default=None)
        last_px = None
        if group:
            last_px = (group[-1]["adds"][-1]["price"] if group[-1].get("adds") else max(group, key=lambda t: t["entry_ts"])["entry"])
        move_pct, move_dir = p.get("pyramid_move_pct") or 0, p.get("pyramid_move_dir") or "any"
        last_leg_ts = max((t["entry_ts"] for t in group), default=None)
        cooldown_until = 0
        if group and p.get("cooldown_h"):
            last = max(group, key=lambda t: t["exit_ts"])
            if last["reason"] == "SL":
                cooldown_until = last["exit_ts"] + p["cooldown_h"] * 3.6e6
        out = []
        for s in result["last_signals"]:
            if s["trend_blocked"] or s["ts"] <= last_ts:
                continue
            if s["ts"] <= candles_last:
                if s["taken"] or (p.get("entry_limit_pct") and s.get("reason") == backtest.LIMIT_PENDING):          # лимитный вход: подтверждённый сигнал, ордер по которому ещё ждёт, — тоже новый сигнал
                    t = by_signal.get(s["ts"], {})
                    out.append({**s, "leg": t.get("leg", 1), "pyramid": bool(t.get("pyramid")),
                                **{k: t[k] for k in ("avg_entry", "avg_tps", "avg_sl") if k in t}})
                elif p.get("entry_limit_pct") and p.get("entry_limit_adds") and s.get("reason") == backtest.LIMIT_ADD_PENDING:        # добор лимиткой: ордер по сигналу в расчёте ещё ждёт — добор, номер ноги следующий
                    out.append({**s, "leg": adds + 2, "pyramid": True})
                continue
            wk_entry, wk_close, bm = tradingweek.options(p)
            if wk_entry and not tradingweek.in_window(s["ts"], bm):   # «не открывать позиции в выходные»: сигнал вне торгового окна пропускается
                continue
            if wk_close and open_side and last_open_ts is not None and s["ts"] >= tradingweek.next_close(last_open_ts, bm):       # «закрывать перед выходными»: позиция прошлой недели к этому сигналу уже закрыта
                open_side, adds = None, 0
            if open_side == s["side"]:                               # позиция открыта в ту же сторону: добор или пропуск
                if adds >= max_adds or (gap_pyr and last_leg_ts is not None and s["ts"] < last_leg_ts + gap_pyr):
                    continue
                if move_pct and price and last_px:
                    mv = (1 if s["side"] == "long" else -1) * (price / last_px - 1) * 100
                    if not ((mv >= move_pct) if move_dir == "favor" else (-mv >= move_pct) if move_dir == "against" else (abs(mv) >= move_pct)):
                        continue
                if price:
                    last_px = price
                adds += 1
                last_leg_ts = s["ts"]
                out.append({**s, "leg": adds + 1, "pyramid": True})
                continue
            if open_side is None and s["ts"] < cooldown_until:      # пауза после стопа (только когда позиции нет)
                continue
            if gap_sig and last_open_ts is not None and s["ts"] < last_open_ts + gap_sig:
                continue
            open_side, adds, last_open_ts, last_leg_ts, last_px = s["side"], 0, s["ts"], s["ts"], price or last_px
            out.append({**s, "leg": 1, "pyramid": False})
        return out

    # ---------- исполнения (TP / SL / БУ / разворот) ----------
    @staticmethod
    def fill_events(result):
        """Все исполнения по сделкам расчёта (кроме «данные кончились»), по времени: [{ts, label, price, share, side, leg, ...}].
        closed — исполнение последнее в ноге (позиция/нога закрыта); тогда есть итог сделки. Время — начало минутной свечи, в которой оно произошло."""
        out = []
        for t in result["trades"]:
            for k, f in enumerate(t["fills"]):
                if f["label"] == "OPEN":
                    continue
                closed = k == len(t["fills"]) - 1 and t["reason"] != "OPEN"
                out.append({"ts": f["ts"], "label": f["label"], "price": f["price"], "share": f["share"], "metrics": f.get("metrics"), "side": t["side"],
                            "leg": t.get("leg", 1), "pyramid": bool(t.get("pyramid")), "avg": bool(t.get("avg")), "adds_n": t.get("adds_n", 0),
                            "entry": t["entry"], "entry_ts": t["entry_ts"], "closed": closed, "reason": t["reason"] if closed else None,
                            "pnl_usd": t["pnl_usd"] if closed else None, "pnl_pct": t["pnl_pct"] if closed else None,
                            "hold_h": t["hold_h"] if closed else None, "be": t["be"], "tp1_be": t["be"] and f["label"] == "TP1"})
        out.sort(key=lambda e: e["ts"])
        return out

    @staticmethod
    def order_size(result, add=False, equity=None, over=None):
        """(объём, маржа) в $ нового входа / добора — как в sizing_line: доля от баланса (сложный процент) или от начального депозита, умноженная на плечо.
        equity — реальный капитал на бирже: тогда база размера он (а не депозит конфига и результат симуляции), доля и плечо остаются из конфига.
        over — настройки конфига для биржи (trade_pct, leverage, pyramid_pct, pyramid_leverage): поверх параметров конфига."""
        p, t = result["params"], result["stats"]["total"]
        if over:
            p = {**p, **{k: v for k, v in over.items() if k in ("trade_pct", "leverage", "pyramid_pct", "pyramid_leverage")}}
        compound = p.get("compound", True)
        bal = p["deposit"] + (t["total_usd"] if compound else 0)
        base = bal if compound else p["deposit"]
        if equity is not None:
            bal = base = equity
        if bal <= 0:
            return 0.0, 0.0
        pct = p["pyramid_pct"] if add and p.get("pyramid_pct") else p["trade_pct"]
        lev = (p.get("pyramid_leverage") or p["leverage"]) if add else p["leverage"]
        margin = base * pct / 100
        return margin * lev, margin

    # ---------- план сделки ----------
    def plan(self, side, entry, tps, sl_pct):
        d = 1 if side == "long" else -1
        return {"levels": [{"pct": l["pct"], "share": l["share"], "price": entry * (1 + d * l["pct"] / 100)} for l in tps],
                "sl": entry * (1 - d * sl_pct / 100), "sl_pct": sl_pct}

    @staticmethod
    def uses_atr(p):
        """Стоп или тейки конфига заданы в ATR (а не в %)."""
        return p.get("sl_unit") == "atr" or p.get("tp_unit") == "atr"

    def plan_for(self, p, side, entry, atr_now=None):
        """План сделки по параметрам конфига p от цены entry. Расстояния в % — как есть. В ATR: число × ATR / цена входа × 100 (то есть число × ATR в цене от входа),
        ATR — на последней минутной свече из расчёта (res['atr_now']): по закрытой свече таймфрейма, как при входе в бэктесте. AtrUnavailable, если ATR или цены нет."""
        if not self.uses_atr(p):
            return self.plan(side, entry, p["tps"], p["sl_pct"])
        value = (atr_now or {}).get("value")
        if not entry:
            raise AtrUnavailable("нет цены входа, а стоп / тейки заданы в ATR")
        if not value:
            raise AtrUnavailable(f"ATR {p.get('atr_tf')}·{p.get('atr_period')} недоступен (свечей меньше периода или рынок стоял)")
        k = value / entry * 100
        sl_atr, tp_atr = p.get("sl_unit") == "atr", p.get("tp_unit") == "atr"
        plan = self.plan(side, entry, [{**l, "pct": l["pct"] * k} for l in p["tps"]] if tp_atr else p["tps"], p["sl_pct"] * k if sl_atr else p["sl_pct"])
        plan["atr"] = {"value": value, "tf": p.get("atr_tf"), "period": p.get("atr_period"), "sl": p["sl_pct"] if sl_atr else None, "tps": [l["pct"] for l in p["tps"]] if tp_atr else []}
        return plan

    def top_plan(self, result, sig, report):
        """Сделка по топ-коину отчёта для нового сигнала (или причина, почему её нет)."""
        p = result["params"]
        if not p.get("top_enabled"):
            return None
        if p["top_side"] != "both" and p["top_side"] != sig["side"]:
            return None
        coin, val = report.get("top_coin"), report.get("top_value")
        if not coin:
            return {"skip": "в отчёте нет топ-коина"}
        if p.get("top_min_value") and (val or 0) < p["top_min_value"]:
            return {"skip": f"{coin} {val}: значение ниже порога {p['top_min_value']}"}
        sym = topcoins.resolve_symbol(coin, self.available())
        if not sym:
            return {"skip": f"{coin}: нет бессрочного USDT-контракта на бирже"}
        price = self.price_fn(sym)
        out = {"coin": coin, "value": val, "symbol": sym, "price": price, "plan": None}
        if price:
            out["plan"] = self.plan(sig["side"], price, p["top_tps"], p["top_sl_pct"])
        return out

    def pending_windows(self, result, limit):
        top = result.get("top") or {}
        items = ((top.get("pending") or {}).get("items") or []) if top.get("enabled") else []
        return [(i["symbol"], i["from"], i["to"]) for i in items[:limit]], len(items)

    def download_windows(self, windows):
        try:
            self._windows_fn(windows)
            for sym in {w[0] for w in windows}:
                self.store.reload_candles(sym)
            return None
        except BaseException as e:
            return f"не удалось докачать свечи топ-коинов: {e or type(e).__name__}"


def make_price_fn(exchange_id, ttl=20):
    """Текущая цена (last) фьючерса через публичный API биржи; None при любой ошибке."""
    cache = {}
    ex = {}

    def price(symbol):
        hit = cache.get(symbol)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            if "ex" not in ex:
                import ccxt
                ex["ex"] = getattr(ccxt, exchange_id)({"enableRateLimit": True})
            v = float(ex["ex"].fetch_ticker(symbol)["last"])
        except Exception:
            v = None
        cache[symbol] = (time.time(), v)
        return v

    return price
