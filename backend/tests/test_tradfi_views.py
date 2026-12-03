"""Конфиги TradFi на страницах «Стратегии и позиции» и «Портфель и риск»: карточки по расчёту, подробности, журнал, строки портфеля рядом с крипто-стратегиями."""
import json

import pytest

from test_tradfi_api import SYM, params
from test_tradfi_autotrade import add_sub, web  # noqa: F401  (web — фикстура приложения с заглушками Telegram и биржи)
from app.tradfi import views


@pytest.fixture(autouse=True)
def fresh_caches():
    """Результаты расчёта кешируются на уровне модуля (ключ — настройки и версия данных): между тестами с разными базами кеш сбрасывается."""
    views._results.clear()
    views._candles.clear()


def test_monitor_lists_tradfi_configs_with_their_calculated_position_state(web):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    data = client.post("/api/monitor", json={}).json()
    assert [e["title"] for e in data["tradfi"]] == ["золото"]
    e = data["tradfi"][0]
    assert (e["kind"], e["tradfi_id"], e["config_id"], e["symbol"], e["name"]) == ("tradfi", sub_id, None, "tradfi:gold", "TradFi · золото")
    assert e["auto_ex"] == [] and e["exchange_trades"] == [] and e["paused"] is False and not e.get("error")
    assert e["plan"] == {"long": "SL 1% · TP 1%×100%", "short": "SL 1% · TP 2%×100%"}
    assert e["position"] is None and e["price"] == pytest.approx(96.5) and e["source"].startswith("TradFi · GOLD")
    assert data["entries"] == []                                                # крипто-конфигов у пользователя нет: общий список не затронут


def test_the_card_shows_which_exchanges_trade_the_config(web):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    client.put(f"/api/tradfi/signals/{sub_id}/auto", json={"exchange": "bybit", "open": True})
    client.put(f"/api/tradfi/signals/{sub_id}/auto", json={"exchange": "upscale", "open": True})
    state = db.tradfi_subs(db.get_user("local")["id"])[0]["state"]
    state["trades"] = [{"id": "p1", "instrument": "gold", "name": "золото", "side": "long", "time": 1, "closed_at": None, "ex": {"bybit": {"status": "open", "tries": 0}, "upscale": {"status": "pending", "tries": 0}}}]
    db.save_tradfi_state(sub_id, state)
    e = client.post("/api/monitor", json={}).json()["tradfi"][0]
    assert e["auto_ex"] == ["bybit", "upscale"] and e["exchange_trades"] == [{"time": 1, "side": "long", "ex": {"bybit": "open", "upscale": "pending"}, "closed": False}]


def test_the_detail_has_history_stats_and_only_its_own_journal_rows(web):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    uid = db.get_user("local")["id"]
    db.add_auto_log(uid, None, "open", "XAU/USDT:USDT", "long", "sent", {"config": "TradFi · золото", "target": "bybit"})
    db.add_auto_log(uid, None, "open", "XAU/USDT:USDT", "long", "sent", {"config": "TradFi · другое", "target": "bybit"})
    d = client.get(f"/api/monitor/tradfi/{sub_id}").json()
    assert [h["reason"] for h in d["history"]] == ["SL", "TP", "TP"] and d["stats"]["trades"] == 3 and d["stats"]["total_usd"] is not None
    assert [x["details"]["config"] for x in d["log"]] == ["TradFi · золото"] and "params" not in d
    assert client.get("/api/monitor/tradfi/99").status_code == 404


def test_a_broken_config_is_an_error_card_not_a_broken_page(web):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    uid = db.get_user("local")["id"]
    bad = db.tradfi_subs(uid)[0]
    with db.conn() as c:
        c.execute("UPDATE tradfi_subs SET params=? WHERE id=?", (json.dumps({**bad["params"], "symbol": "tradfi:nope"}), sub_id))
    e = client.post("/api/monitor", json={}).json()["tradfi"][0]
    assert e["error"] and e["position"] is None
    pf = client.post("/api/portfolio").json()
    assert pf["items"][0]["error"] and pf["items"][0]["included"] is False and pf["portfolio"]["strategies"] == 0


def test_the_portfolio_counts_a_tradfi_config_as_a_strategy(web):
    client, notifier, db, fakes = web
    sub_id = add_sub(client)
    pf = client.post("/api/portfolio").json()
    item = next(i for i in pf["items"] if i["id"] == views.ID_BASE + sub_id)
    assert item["name"] == "TradFi · золото" and item["included"] is True and item["trades"] == 3
    assert pf["portfolio"]["trades"] == 3 and pf["portfolio"]["curve"] and pf["settings"]["date_from"] is None
    assert item["total_usd"] == pytest.approx(pf["portfolio"]["total_usd"])
    # исключение, общий депозит и свой размер работают по номеру строки, как у крипто-стратегий
    assert client.put("/api/portfolio/prefs", json={"total_deposit": 5000, "sizing": {str(views.ID_BASE + sub_id): {"trade_pct": 20}}}).status_code == 200
    resized = client.post("/api/portfolio").json()
    assert resized["portfolio"]["total_usd"] != pf["portfolio"]["total_usd"] and resized["portfolio"]["trades"] == 3
    assert client.put("/api/portfolio/prefs", json={"exclude": [views.ID_BASE + sub_id]}).status_code == 200
    off = client.post("/api/portfolio").json()
    assert off["items"][0]["included"] is False and off["portfolio"]["strategies"] == 0


def test_the_portfolio_keeps_crypto_strategies_when_tradfi_is_added(web):
    client, notifier, db, fakes = web
    add_sub(client)
    r = client.post("/api/monitor/configs/import", json={"text": json.dumps({"name": "btc", "params": {"source": "binance", "symbol": SYM}})})
    assert r.status_code == 200 and r.json()["added"], r.text
    pf = client.post("/api/portfolio").json()
    names = [i["name"] for i in pf["items"]]
    assert "btc" in names and "TradFi · золото" in names
    assert client.post("/api/monitor", json={}).json()["entries"][0]["title"] == "btc"


def test_exit_text_reads_the_saved_exit_shape():
    assert views.exit_text({"takeCount": "2", "take": "0.5", "take2": "1.5", "stop": "1", "breakeven": True, "shares": {"1": ["100"], "2": ["60", "40"]}}) == "SL 1% · TP 0.5%×60% / 1.5%×40% · БУ после TP1"
    assert views.exit_text({"takeCount": "1", "take": "2", "stop": "1", "shares": {"1": ["100"]}}) == "SL 1% · TP 2%×100%"
    assert views.exit_text({"takeCount": "x"}) == "выход задан неверно"


def test_strategies_are_not_recalculated_every_minute_only_with_a_new_half_hour(web, monkeypatch):
    """Минутные свечи не пересчитывают конфиги TradFi (ни в мониторе, ни в портфеле): расчёт повторяется, когда в базе появилась новая получасовка стакана или изменились настройки."""
    from tradfi_fixture import add_book, add_candles, bump, connect
    from test_tradfi_api import S0, SNAP
    client, notifier, db, fakes = web
    add_sub(client)
    calls = []
    original = views.run_tradfi
    monkeypatch.setattr(views, "run_tradfi", lambda store, eff, **kw: calls.append(1) or original(store, eff, **kw))
    client.post("/api/monitor", json={})
    client.post("/api/portfolio")
    client.post("/api/monitor", json={})
    assert len(calls) == 1                                                       # один расчёт на монитор и портфель вместе, второй запрос — из кеша

    con = connect(notifier.store.path)
    last = con.execute("SELECT MAX(close_ts) FROM candles WHERE instrument='gold' AND interval='1m'").fetchone()[0]
    for _ in range(5):                                                           # пять минут новых свечей
        add_candles(con, "gold", "1m", last, 1, 60, price=96.5)
        last += 60
        bump(con, "gold")
        con.commit()
        client.post("/api/monitor", json={})
        client.post("/api/portfolio")
    assert len(calls) == 1                                                       # свечи пришли, а стратегии не пересчитаны

    add_book(con, "gold", "30m_avg", [{"ts": S0 + SNAP * 145, "ratios": [1.0, 1.0, 1.0, 1.0]}])        # новая получасовка
    bump(con, "gold")
    con.commit()
    con.close()
    client.post("/api/monitor", json={})
    client.post("/api/portfolio")
    assert len(calls) == 2                                                       # пересчитано один раз на обе страницы


def test_one_calculation_serves_the_notifier_the_pages_and_the_backtest_together(web, monkeypatch):
    """Конфиг на одних и тех же данных считается один раз: общий кеш E.compute используют уведомитель сигналов, мониторинг, портфель и страница бэктеста."""
    from app.tradfi import engine, shared
    client, notifier, db, fakes = web
    add_sub(client)
    shared.clear()
    views._results.clear()
    calls = []
    original = engine.compute
    monkeypatch.setattr(shared.E, "compute", lambda *a, **k: calls.append(1) or original(*a, **k))
    r = client.post("/api/backtest", json=params())                                    # страница бэктеста
    assert r.status_code == 200 and len(calls) == 1
    client.post("/api/monitor", json={})                                                 # мониторинг и портфель
    client.post("/api/portfolio")
    assert len(calls) == 1
    sub = db.tradfi_subs(db.get_user("local")["id"])[0]
    instrument, source, saved, fee = notifier.setup_of(sub["params"])
    from app.tradfi import signals
    found = signals.evaluate(notifier.store, instrument, saved, source, fee)
    assert found["problem"] is None and len(calls) == 1                                  # уведомитель взял тот же расчёт
    other = client.post("/api/backtest", json=params(leverage=5))                        # другие настройки — другой расчёт
    assert other.status_code == 200 and len(calls) == 2


def test_the_shared_cache_can_be_turned_off_and_keeps_its_size(web, monkeypatch):
    from app.tradfi import engine, shared
    client, notifier, db, fakes = web
    monkeypatch.setenv("TRADFI_COMPUTE_CACHE", "0")
    calls = []
    original = engine.compute
    monkeypatch.setattr(shared.E, "compute", lambda *a, **k: calls.append(1) or original(*a, **k))
    client.post("/api/backtest", json=params())
    client.post("/api/backtest", json=params())
    assert len(calls) == 2                                                               # кеш выключен — каждый запрос считает сам
    monkeypatch.setenv("TRADFI_COMPUTE_CACHE", "2")
    shared.clear()
    for lev in (3, 4, 5, 6):
        client.post("/api/backtest", json=params(leverage=lev))
    assert len(shared._cache) == 2
