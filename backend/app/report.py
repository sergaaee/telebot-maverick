"""Отчёт бота за период (/report): тейк-профиты и ROI по инструментам. ROI сделки — её результат к её марже (то есть с плечом), поэтому от депозита не зависит;
настройки портфеля (общий депозит, размеры «что если», защита) здесь не применяются."""
from .monitor import cached_result
from .service import ParamError
from .tradfi import views as tradfi_views

DAY = 86_400_000
PERIODS = (1, 7, 30)                  # дни


def asset_of(symbol):
    """«BTC/USDT:USDT» -> «BTC», «tradfi:gold» -> «GOLD»."""
    s = symbol or "?"
    return s.split(":", 1)[1].upper() if s.startswith("tradfi:") else s.split("/")[0]


def roi(t, leverage):
    """ROI сделки, %. pnl_pct — результат в % от объёма (с комиссиями и фандингом), объём / маржа — фактическое плечо; маржи нет (баланс расчёта обнулился) — плечо из конфига."""
    lev = t["notional"] / t["margin"] if t.get("margin") and t.get("notional") else leverage
    return t["pnl_pct"] * lev


def collect(store, defaults, configs, subs, available_fn=None):
    """Расчёты всех стратегий пользователя (крипто-конфиги и TradFi, без поставленных на паузу). -> (строки [{symbol, leverage, trades}], ошибки [(название, текст)])."""
    jobs = [(f"#{c['id']} {c['name']}", lambda c=c: cached_result(store, defaults, c["params"], available_fn)) for c in configs if not c["paused"]]
    jobs += [(f"TradFi · {sub['name']}", lambda sub=sub: tradfi_views.result_of(store, defaults, sub)) for sub in subs if not sub["paused"]]
    rows, errors = [], []
    for name, run in jobs:
        try:
            res = run()
        except (ParamError, FileNotFoundError, KeyError, ValueError) as e:
            errors.append((name, str(e.args[0]) if e.args else str(e)))
            continue
        rows.append({"symbol": res["symbol"], "leverage": res["params"]["leverage"], "trades": res["trades"]})
    return rows, errors


def summarize(rows, since, until):
    """Итоги за [since; until] (мс) по инструментам и всего. Тейки — исполнения тейк-профита в периоде (в том числе у ещё открытых позиций); сделки и ROI — по закрытым в периоде
    (ROI — сумма ROI сделок); открытые сейчас сделки считаются отдельно и в итог не входят."""
    by, open_n, open_roi = {}, 0, 0.0
    for r in rows:
        name = asset_of(r["symbol"])
        for t in r["trades"]:
            takes = sum(1 for f in t.get("fills") or [] if str(f.get("label", "")).startswith("TP") and since <= f["ts"] <= until)
            closed = t["reason"] != "OPEN" and since <= t["exit_ts"] <= until
            if t["reason"] == "OPEN":
                open_n += 1
                open_roi += roi(t, r["leverage"])
            if not takes and not closed:
                continue
            e = by.setdefault(name, {"asset": name, "takes": 0, "trades": 0, "wins": 0, "losses": 0, "roi": 0.0})
            e["takes"] += takes
            if closed:
                x = roi(t, r["leverage"])
                e["trades"] += 1
                e["wins"] += x > 0
                e["losses"] += x < 0
                e["roi"] += x
    items = sorted(by.values(), key=lambda e: (-e["roi"], e["asset"]))
    total = {k: sum(e[k] for e in items) for k in ("takes", "trades", "wins", "losses", "roi")}
    return {"items": items, "total": total, "open_n": open_n, "open_roi": open_roi}
