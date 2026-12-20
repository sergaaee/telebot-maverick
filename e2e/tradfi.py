"""E2E-проверка режима «TradFi» в настоящем браузере на синтетической базе marketdata.db (боевые данные не нужны).

    pip install playwright            # браузер: либо системный Chromium (CHROME_PATH), либо `playwright install chromium`
    (cd frontend && npm ci && npm run build)
    python e2e/tradfi.py

Скрипт сам создаёт демо-базу TradFi и обычные демо-данные во временной папке, поднимает бэкенд и `vite preview`, проверяет: режим выключен без базы и
включён с ней, переключение «Вход по», график со свечами из базы, сделки и навигацию по ним, правку сигналов и выходов отдельно для лонга и шорта,
загрузку набора tradfi_smart (комиссия делится пополам), выгрузку набора, запрет добавления в мониторинг, автопересчёт и подсказку о новых данных,
возврат в обычный режим со своими настройками. Код возврата 0 — все проверки прошли.
"""
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "backend" / "tests"))

fails = []
STEP = ["start"]


def check(name, cond, extra=""):
    STEP[0] = name
    print(("OK   " if cond else "FAIL ") + name, extra)
    if not cond:
        fails.append(name)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_http(url, timeout=40):
    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except Exception:
            time.sleep(0.4)
    raise SystemExit(f"не дождался {url}")


DAYS = 14
START = int(datetime(2026, 1, 5, 6, 0, tzinfo=timezone.utc).timestamp())      # понедельник 06:00 UTC: торговая неделя идёт


def make_tradfi_db(path):
    """Две недели минутных свечей и стакана «среднее за 30 минут» для GOLD и SP500: цена блуждает, отношение покупок к продажам колеблется около 1."""
    from tradfi_fixture import add_book, add_candles, add_instrument, connect
    rnd = random.Random(7)
    con = connect(path)
    for name, coin, lev, base in (("gold", "xyz:GOLD", 25, 4000.0), ("sp500", "xyz:SP500", 50, 6000.0)):
        add_instrument(con, name, coin, lev)
        price, closes = base, []
        for _ in range(DAYS * 1440):
            price *= 1 + rnd.gauss(0, 0.0003)
            closes.append(price)
        add_candles(con, name, "1m", START, DAYS * 1440, 60, price=base, closes=closes, wiggle=0.0002)
        level, rows = 1.0, []
        for k in range(1, DAYS * 48 + 1):
            level = max(0.4, min(3.0, level * (1 + rnd.gauss(0, 0.2)) + (1 - level) * 0.15))
            rows.append({"ts": START + 1800 * k, "ratios": [round(level * (1 + rnd.gauss(0, 0.08)), 3) for _ in range(4)]})
        add_book(con, name, "30m_avg", rows)
        end = START + DAYS * 86400                       # последний час минутного стакана: из него строится «сейчас» (последние значения)
        add_book(con, name, "1m", [{"ts": end - 3600 + 60 * i, "snapshot_ts": end - 3600 + 60 * i - 20, "ratios": [1.0 + i / 100, 1.1, 1.2, 1.3]} for i in range(1, 61)])
    con.commit()
    con.close()


def append_data(path, name="gold"):
    """Дописывает базу как фоновое обновление: минутные свечи и новый снимок стакана, поднимает метку rev."""
    from tradfi_fixture import add_book, add_candles, bump, connect
    import sqlite3
    con = sqlite3.connect(str(path))
    last = con.execute("SELECT MAX(close_ts) FROM candles WHERE instrument = ? AND interval = '1m'", (name,)).fetchone()[0]
    price = con.execute("SELECT close FROM candles WHERE instrument = ? AND interval = '1m' AND close_ts = ?", (name, last)).fetchone()[0]
    con.close()
    con = connect(path)
    add_candles(con, name, "1m", last, 60, 60, price=price, drift=0.0001)
    k = (last - START) // 1800 + 1
    add_book(con, name, "30m_avg", [{"ts": START + 1800 * k, "ratios": [1.0, 2.6, 1.2, 1.0]}])
    bump(con, name)
    con.commit()
    con.close()


def append_candles(path, name="gold"):
    """Дописывает только минутные свечи (час) без новой получасовки стакана — как идёт обновление между получасовками."""
    from tradfi_fixture import add_candles, bump, connect
    import sqlite3
    con = sqlite3.connect(str(path))
    last = con.execute("SELECT MAX(close_ts) FROM candles WHERE instrument = ? AND interval = '1m'", (name,)).fetchone()[0]
    price = con.execute("SELECT close FROM candles WHERE instrument = ? AND interval = '1m' AND close_ts = ?", (name, last)).fetchone()[0]
    con.close()
    con = connect(path)
    add_candles(con, name, "1m", last, 20, 60, price=price, drift=0.0001)
    bump(con, name)
    con.commit()
    con.close()


def make_regular(d: Path):
    """Минимальные обычные данные (BTC и отчёты), чтобы страница открывалась и обычный режим работал рядом с TradFi."""
    M = 60_000
    t0 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    import csv
    random.seed(3)
    (d / "cache").mkdir()
    price, rows = 100.0, []
    for i in range(20 * 1440):
        o = price
        price *= 1 + random.gauss(0, 0.0004)
        rows.append((t0 + i * M, o, max(o, price) * 1.0002, min(o, price) * 0.9998, price))
    with open(d / "cache" / "binanceusdm_BTCUSDT_USDT_1m.csv", "w", newline="") as f:
        csv.writer(f).writerows(rows)
    with open(d / "history_bn.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["id", "date_utc", "deep_global", "deep_local", "deep_scalp", "liq_long_k", "liq_short_k", "text"])
        for i in range(1, 400):
            ts = t0 + i * 30 * M
            w.writerow([i, datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat(), 1.0, 1.0 + (i % 7) * 0.4, 1.0 + (i % 5) * 0.4, 10.0, 20.0, ""])


PRESET = {
    "name": "тестовый набор", "savedAt": "2026-11-27T07:20:48+00:00",
    "settings": {
        "signals": [{"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": "1.2"}]},
                    {"color": "down", "on": True, "conditions": [{"depth": "5", "op": "<=", "value": "0.8"}]}],
        "trade": {"fee": "0.018", "maxLong": "", "maxShort": "2", "reverse": True, "weekendNoEntry": True, "weekendClose": False, "deposit": "5000", "share": "20", "leverage": "10",
                  "compound": True, "streakUp": "2", "streakDown": "1", "streakMode": "once",
                  "exits": {"long": {"takeCount": "2", "take": "0.3", "take2": "0.6", "take3": "3", "stop": "0.4", "breakeven": True, "shares": {"1": ["100"], "2": ["60", "40"], "3": ["40", "30", "30"]}},
                            "short": {"takeCount": "1", "take": "0.5", "take2": "2", "take3": "3", "stop": "0.7", "breakeven": False, "shares": {"1": ["100"], "2": ["50", "50"], "3": ["40", "30", "30"]}}}},
        "trend": {"long": {"direction": "above", "periods": [], "frames": []}, "short": {"direction": "below", "periods": [], "frames": []}},
        "incomplete": False, "source": "average",
    },
}


class FakeTelegram:
    """Заглушка Bot API на локальном порту: запоминает отправленное (метод, чат, текст, есть ли картинка) и отвечает «ok»."""

    def __init__(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs
        self.sent = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                method = self.path.rsplit("/", 1)[-1]
                if method == "sendMessage":
                    form = parse_qs(body.decode("utf-8"))
                    outer.sent.append({"method": method, "chat": form["chat_id"][0], "text": form["text"][0], "photo": False})
                elif method == "sendPhoto":
                    text = body.decode("utf-8", "replace")
                    outer.sent.append({"method": method, "chat": text.split('name="chat_id"')[1].split("\r\n")[2], "text": text, "photo": b"\x89PNG" in body})
                answer = b'{"ok": true, "result": {"username": "e2e_bot", "message_id": 1}}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def wait(self, text, timeout=25):
        """Ждёт сообщения, в тексте которого есть text; возвращает его (или None)."""
        end = time.time() + timeout
        while time.time() < end:
            for m in self.sent:
                if text in m["text"]:
                    return m
            time.sleep(0.3)
        return None


def field(pg, label):
    return pg.locator("aside.params label.field", has_text=label)


def stat_total(pg):
    return pg.locator(".card-value").first.inner_text()


def scenario(pg, base, db_path, errors):
    reqs = []
    pg.on("request", lambda r: reqs.append(r.url) if "/api/candles?" in r.url else None)
    pg.on("dialog", lambda d: d.accept("набор из e2e") if d.type == "prompt" else d.accept())
    pg.goto(base + "/?debug")
    pg.wait_for_selector("table.trades tbody tr", timeout=30000)
    pg.wait_for_timeout(1500)
    mode = pg.locator("[data-testid=entry-mode]")
    opts = mode.locator("option").all_inner_texts()
    check("в «Вход по» есть TradFi, пока есть база", any(o.startswith("TradFi") for o in opts), str(opts))
    regular_trades = pg.locator("table.trades tbody tr").count()
    check("обычный режим по умолчанию: пороги Deep на месте", pg.locator("aside.params", has_text="Лонг: Deep").count() == 1 and regular_trades > 0)
    field(pg, "Local ≥").locator("input").fill("1.5")                       # своя настройка обычного режима — она должна пережить заход в TradFi
    pg.get_by_role("button", name="Запустить").click()
    pg.wait_for_timeout(2500)
    regular_total = stat_total(pg)

    # --- вход в режим TradFi
    mode.select_option("tradfi")
    pg.wait_for_selector("[data-testid=tf-instrument]", timeout=30000)
    pg.wait_for_selector("table.trades tbody tr", timeout=60000)
    pg.wait_for_timeout(2500)
    check("режим TradFi: левая панель своя, Deep-пороги скрыты", pg.locator("aside.params", has_text="Лонг: Deep").count() == 0 and pg.locator("aside.params", has_text="Сигналы (стрелки)").count() == 1)
    check("инструмент по умолчанию — первый из базы", "GOLD" in pg.locator("[data-testid=tf-instrument]").input_value() or pg.locator("[data-testid=tf-instrument]").input_value() == "tradfi:gold")
    check("в шапке чипы TradFi и до какого момента данные", "TradFi · GOLD" in pg.locator("[data-testid=tf-chips]").inner_text() and "стакан" in pg.locator("[data-testid=tf-chips]").inner_text(), pg.locator("[data-testid=tf-chips]").inner_text())
    check("свечи графика запрошены у базы TradFi (tradfi:gold)", any("tradfi%3Agold" in r or "tradfi:gold" in r for r in reqs))
    now = pg.locator("[data-testid=tf-now-latest]").inner_text()
    check("шапка «Сейчас»: последний минутный стакан по глубинам и насколько он отстаёт", "Стакан на" in now and "1.5 %" in now and "8 %" in now and "1.60" in now and "отстают" in now, now)
    check("предварительного значения нет, пока минутный стакан старый (в демо-базе он из января)", pg.locator("[data-testid=tf-now-preview]").count() == 0)
    n_gold = pg.locator("table.trades tbody tr").count()
    check("есть сделки, в таблице вместо Local/Scalp — сигнал и серия", n_gold > 5 and pg.locator("table.trades th", has_text="сигнал").count() == 1 and pg.locator("table.trades th", has_text="Local").count() == 0, f"сделок {n_gold}")
    check("метрики Maverick и «обновить свечи» в режиме TradFi скрыты", pg.locator("[data-testid=metrics-bar]").count() == 0 and pg.get_by_role("button", name="Обновить свечи").count() == 0)
    check("карточка «как в tradfi_smart» показана", pg.locator(".card-label", has_text="tradfi_smart").count() == 1)
    check("walk-forward для TradFi скрыт", pg.locator("h3", has_text="Walk").count() == 0 and pg.locator("text=Walk-forward").count() == 0)

    # --- сделки и навигация
    rows = pg.locator("table.trades tbody tr")
    rows.nth(3).click()
    pg.wait_for_timeout(2500)
    info = pg.locator(".sel-info").inner_text()
    if os.getenv("TRADFI_SHOT"):                                  # снимок экрана для просмотра глазами: TRADFI_SHOT=/путь/к/папке
        pg.screenshot(path=str(Path(os.environ["TRADFI_SHOT"]) / "tradfi-main.png"))
        pg.locator("aside.params").evaluate("e => e.scrollTo(0, 900)")
        pg.screenshot(path=str(Path(os.environ["TRADFI_SHOT"]) / "tradfi-params-scrolled.png"))
        pg.locator("aside.params").evaluate("e => e.scrollTo(0, 0)")
    check("выбор сделки: видно сигнал и серию", info.startswith("#4") and "сигнал" in info and "серия" in info, info[:160])
    pg.get_by_title("Следующая сделка").click()
    pg.wait_for_timeout(2000)
    check("▶ — следующая сделка", pg.locator(".sel-info").inner_text().startswith("#5"))
    pg.keyboard.press("ArrowLeft")
    pg.wait_for_timeout(1500)
    check("← — предыдущая сделка", pg.locator(".sel-info").inner_text().startswith("#4"))
    v = pg.evaluate("(() => { const r = window.__chart.timeScale().getVisibleRange(); return r ? [r.from, r.to] : null })()")
    check("график приблизился к сделке (а не показывает все 14 дней)", v is not None and v[1] - v[0] < 9 * 86400, str(v))

    # --- правка сигналов и выходов
    total0 = stat_total(pg)
    stop = field(pg, "Стоп-лосс").nth(0).locator("input")
    stop.fill("0.2")
    pg.get_by_role("button", name="Запустить").click()
    pg.wait_for_timeout(3500)
    total1 = stat_total(pg)
    check("стоп лонга меняет результат, а стоп шорта — нет изменений в лонговых сделках", total1 != total0, f"{total0} -> {total1}")
    long_stop, short_stop = field(pg, "Стоп-лосс").nth(0).locator("input").input_value(), field(pg, "Стоп-лосс").nth(1).locator("input").input_value()
    check("у лонга и шорта свои стопы", long_stop == "0.2" and short_stop != "0.2", f"{long_stop} / {short_stop}")
    move = pg.locator("[data-testid=tf-be-move-long]")                     # «В безубыток после движения» (только бэктест): у каждой стороны своё поле, пусто — выключено
    check("у обеих сторон есть поле «В безубыток после движения», по умолчанию пустое",
          pg.locator("[data-testid^=tf-be-move-]").count() == 2 and move.input_value() == "")
    move.fill("abc")
    check("неверное «В безубыток после движения» блокирует запуск", pg.get_by_role("button", name="Исправьте настройки").is_disabled())
    move.fill("0.1")
    pg.get_by_role("button", name="Запустить").click()
    pg.wait_for_timeout(3500)
    check("«В безубыток после движения» принимается, бэктест считается", pg.locator("table.trades tbody tr").count() > 0 and not pg.get_by_role("button", name="Исправьте настройки").count())
    move.fill("")

    # --- стоп и тейки в ATR вместо % (у каждой стороны свои единицы, таймфрейм и период)
    on = lambda tid: pg.locator(f"[data-testid={tid}].on").count() == 1
    pg.get_by_role("button", name="Запустить").click()
    pg.wait_for_timeout(3000)
    total_pct = stat_total(pg)                                                # стоп лонга 0.2 %, шорта по умолчанию, всё в %
    check("по умолчанию стоп и тейки лонга и шорта в %, полей ATR нет", on("tf-stop-unit-long-pct") and on("tf-take-unit-long-pct") and on("tf-stop-unit-short-pct") and on("tf-take-unit-short-pct")
          and pg.locator("[data-testid^=tf-atr-tf-]").count() == 0 and pg.locator("[data-testid^=tf-atr-period-]").count() == 0)
    pg.locator("[data-testid=tf-stop-unit-long-atr]").click()
    check("стоп лонга в ATR: подпись «ATR», у лонга появились таймфрейм и период, у шорта — нет",
          pg.locator("[data-testid=tf-stop-long] + em").inner_text() == "ATR" and pg.locator("[data-testid=tf-atr-tf-long]").count() == 1 and pg.locator("[data-testid=tf-atr-period-long]").count() == 1
          and pg.locator("[data-testid=tf-atr-tf-short]").count() == 0 and pg.locator("[data-testid=tf-exit-long] .tp-row em").first.inner_text() == "%")
    pg.locator("[data-testid=tf-take-unit-long-atr]").click()
    check("тейки лонга в ATR: у уровней подпись «ATR», у шорта по-прежнему %", pg.locator("[data-testid=tf-exit-long] .tp-row em").first.inner_text() == "ATR"
          and pg.locator("[data-testid=tf-exit-short] .tp-row em").first.inner_text() == "%")
    pg.locator("[data-testid=tf-stop-long]").fill("1.5")
    pg.locator("[data-testid=tf-take-long-1]").fill("2")
    pg.locator("[data-testid=tf-atr-tf-long]").select_option("1h")
    pg.locator("[data-testid=tf-atr-period-long]").fill("0")
    check("период ATR 0 блокирует запуск", pg.get_by_role("button", name="Исправьте настройки").is_disabled())
    pg.locator("[data-testid=tf-atr-period-long]").fill("10")
    with pg.expect_request(lambda r: r.url.endswith("/api/backtest") and r.method == "POST") as req:
        pg.get_by_role("button", name="Запустить").click()
    ex = req.value.post_data_json["tradfi"]["exits"]
    check("в запрос уходят единицы, таймфрейм и период ATR каждой стороны",
          ex["long"]["stopUnit"] == "atr" and ex["long"]["takeUnit"] == "atr" and ex["long"]["atrTf"] == "1h" and str(ex["long"]["atrPeriod"]) == "10" and ex["long"]["stop"] == "1.5"
          and ex["short"]["stopUnit"] == "pct" and ex["short"]["takeUnit"] == "pct", str(ex))
    pg.wait_for_timeout(3500)
    atr_api = pg.evaluate("""(b) => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify(b)}).then(r => r.json())""", req.value.post_data_json)
    longs = [t for t in atr_api["trades"] if t["side"] == "long"]
    ok = longs and all(t["atr"] > 0 and abs(abs(t["entry"] - t["sl"]) - 1.5 * t["atr"]) < 1e-6 * t["entry"] and abs(abs(t["tp"] - t["entry"]) - 2 * t["atr"]) < 1e-6 * t["entry"] for t in longs)
    check("лонги в ответе: стоп 1.5 ATR(1h, 10), тейк 2 ATR от цены входа", bool(ok), f"{len(longs)} лонгов")
    check("шорты (в %) без ATR", all("atr" not in t for t in atr_api["trades"] if t["side"] == "short"))
    check("в ATR запуск считается, таблица сделок на месте", pg.locator("table.trades tbody tr").count() > 0 and not pg.get_by_role("button", name="Исправьте настройки").count())
    pg.locator("[data-testid=tf-stop-unit-long-pct]").click(); pg.locator("[data-testid=tf-take-unit-long-pct]").click()
    pg.locator("[data-testid=tf-stop-long]").fill("0.2"); pg.locator("[data-testid=tf-take-long-1]").fill("1")
    check("обратно в %: поля ATR скрыты", pg.locator("[data-testid^=tf-atr-tf-]").count() == 0 and on("tf-stop-unit-long-pct"))
    pg.get_by_role("button", name="Запустить").click()
    pg.wait_for_timeout(3000)
    check("после возврата в % результат прежний", stat_total(pg) == total_pct, f"{total_pct} -> {stat_total(pg)}")
    n_rules = pg.locator("[data-testid^=tf-rule-]").count()
    pg.locator("[data-testid=tf-add-up]").click()
    check("правило сигнала добавляется", pg.locator("[data-testid^=tf-rule-]").count() == n_rules + 1)
    pg.locator("[data-testid^=tf-rule-]").last.locator(".tf-del").first.click()
    check("правило сигнала удаляется", pg.locator("[data-testid^=tf-rule-]").count() == n_rules)
    first_cond = pg.locator("[data-testid=tf-rule-0] .tf-cond input").first
    first_cond.fill("5")
    pg.get_by_role("button", name="Запустить").click()
    pg.wait_for_timeout(3500)
    check("слишком высокий порог: сделок нет, страница не падает", pg.locator("table.trades").count() == 0 or pg.locator("table.trades tbody tr").count() < n_gold)
    first_cond.fill("2")
    field(pg, "Плечо").locator("input").fill("60")
    check("плечо выше максимума инструмента блокирует запуск", pg.get_by_role("button", name="Исправьте настройки").is_disabled())
    field(pg, "Плечо").locator("input").fill("5")

    # --- условие «по уровню / при пересечении вверх / вниз» (только бэктест)
    sel = lambda i, j: pg.locator(f"[data-testid=tf-cross-{i}-{j}]")
    check("у каждого условия правила есть выбор момента срабатывания, по умолчанию «по уровню»", sel(0, 0).count() == 1 and sel(0, 1).count() == 1 and sel(0, 0).input_value() == "level" and sel(0, 1).input_value() == "level"
          and pg.locator("[data-testid^=tf-cross-issue-]").count() == 0)
    check("у выбора момента есть подсказка «?»", pg.locator("[data-testid=tf-rule-0] .tf-cond .help").count() >= 2)
    api = lambda b: pg.evaluate("""(b) => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify(b)}).then(r => r.json())""", b)
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    sel(0, 0).select_option("up")
    with pg.expect_request(lambda r: r.url.endswith("/api/backtest") and r.method == "POST") as req:
        pg.get_by_role("button", name="Запустить").click()
    body = req.value.post_data_json
    conds = body["tradfi"]["signals"][0]["conditions"]
    check("в запрос уходит «cross» только у условия с пересечением", conds[0].get("cross") == "up" and "cross" not in conds[1], str(conds))
    pg.wait_for_timeout(3500)
    lvl_body = {**body, "tradfi": {**body["tradfi"], "signals": [{**s, "conditions": [{k: v for k, v in c.items() if k != "cross"} for c in s["conditions"]]} for s in body["tradfi"]["signals"]]}}
    n_lvl, n_up = len(api(lvl_body)["trades"]), len(api(body)["trades"])
    check("API: при пересечении вверх входов не больше, чем «по уровню»", 0 <= n_up <= n_lvl and n_lvl > 0, f"{n_up} из {n_lvl}")
    rules_txt = pg.locator("[data-testid=tf-rule-0]").inner_text()
    check("после расчёта правило работает (не помечено «не работает»)", "не работает" not in rules_txt, rules_txt[-120:])
    sel(0, 1).select_option("down")
    check("условия на вход в зону и на выход из неё в одном правиле — предупреждение", pg.locator("[data-testid=tf-cross-issue-0]").count() == 1 and "одного вида" in pg.locator("[data-testid=tf-cross-issue-0]").inner_text())
    sel(0, 1).select_option("level")
    check("предупреждение исчезло", pg.locator("[data-testid=tf-cross-issue-0]").count() == 0)
    pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(1500)
    check("после перезагрузки выбор пересечения сохранился", sel(0, 0).input_value() == "up" and sel(0, 1).input_value() == "level")
    sel(0, 0).select_option("level")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    check("обратно «по уровню»: результат прежний", len(api(lvl_body)["trades"]) == n_lvl and pg.locator("table.trades tbody tr").count() > 0)

    # --- вход лимиткой: настройка в конфиге, результаты пересчитываются, 0 возвращает вход по рынку
    pg.get_by_role("button", name="Запустить").click()                      # настройки выше менялись без запуска: сначала расчёт «по рынку» с текущими настройками
    pg.wait_for_timeout(3500)
    market_total = stat_total(pg)
    market_trades = pg.locator("table.trades tbody tr").count()
    check("вход по умолчанию — по рынку: лимитка выключена, итогов по лимитке нет", pg.locator("[data-testid=tf-limit-pct]").input_value() == "0" and pg.locator("[data-testid=tf-limit-dir]").is_disabled()
          and pg.locator("[data-testid=tf-limit-info]").count() == 0)
    pg.locator("[data-testid=tf-limit-pct]").fill("0.3")
    check("лимитка включена: направление доступно", not pg.locator("[data-testid=tf-limit-dir]").is_disabled() and pg.locator("[data-testid=tf-limit-dir]").input_value() == "pullback" and pg.locator("[data-testid=tf-limit-ttl]").input_value() == "4")
    pg.get_by_role("button", name="Запустить").click()
    pg.wait_for_selector("[data-testid=tf-limit-info]", timeout=30000)
    pg.wait_for_timeout(1500)
    info_limit = pg.locator("[data-testid=tf-limit-info]").inner_text()
    limit_total = stat_total(pg)
    check("лимитка пересчитала результат: итоги по ордерам видны, итог и таблица изменились", "лимиткой открыто" in info_limit and (limit_total != market_total or pg.locator("table.trades tbody tr").count() != market_trades), f"{market_total} -> {limit_total}; {info_limit}")
    check("в таблице у сделок, открытых лимиткой, цена входа помечена ⏱ (в подсказке — уровень ордера и сколько ждал)", pg.locator("table.trades tbody td", has_text="⏱").count() > 0 and (pg.locator("table.trades tbody td", has_text="⏱").first.get_attribute("title") or "").startswith("лимитка на откат"), pg.locator("table.trades tbody").inner_text()[:200])
    pg.locator("[data-testid=tf-limit-dir]").select_option("breakout")
    pg.locator("[data-testid=tf-limit-ttl]").fill("2")
    pg.get_by_role("button", name="Запустить").click()
    pg.wait_for_timeout(3500)
    check("«по ходу цены» и срок 2 ч считаются без ошибок", pg.locator("[data-testid=tf-limit-info]").count() == 1 and pg.locator("[data-testid=tf-limit-problem]").count() == 0)
    pg.locator("[data-testid=tf-limit-pct]").fill("30")
    check("слишком большое движение (30 % при максимуме 20) подсвечено и блокирует запуск", pg.locator("[data-testid=tf-limit-problem]").inner_text().startswith("Вход лимиткой") and pg.get_by_role("button", name="Исправьте настройки").is_disabled())
    pg.locator("[data-testid=tf-limit-pct]").fill("0.3")
    pg.locator("[data-testid=tf-limit-ttl]").fill("200")
    check("срок больше 168 ч блокирует запуск", "срок" in pg.locator("[data-testid=tf-limit-problem]").inner_text() and pg.get_by_role("button", name="Исправьте настройки").is_disabled())
    pg.locator("[data-testid=tf-limit-ttl]").fill("4")
    pg.locator("[data-testid=tf-limit-dir]").select_option("pullback")
    with pg.expect_download() as dl_limit:
        pg.get_by_role("button", name="⬇ Набор tradfi_smart").click()
    st_limit = json.loads(Path(dl_limit.value.path()).read_text(encoding="utf-8"))["settings"]["trade"]
    check("выгруженный набор несёт настройки лимитки", st_limit["limitPct"] == "0.3" and st_limit["limitDir"] == "pullback" and st_limit["limitTtl"] == "4", json.dumps(st_limit)[:200])
    pg.locator("[data-testid=tf-limit-pct]").fill("0")
    pg.get_by_role("button", name="Запустить").click()
    pg.wait_for_timeout(3500)
    check("0 % возвращает вход по рынку: итог прежний, лимитных итогов нет", stat_total(pg) == market_total and pg.locator("[data-testid=tf-limit-info]").count() == 0 and pg.locator("table.trades tbody tr").count() == market_trades, f"{stat_total(pg)} vs {market_total}")

    # --- библиотека наборов на сервере: список текущего инструмента, итог из набора, применение одним нажатием
    sel = pg.locator("[data-testid=tf-preset-select]")
    opts = sel.locator("option").all_inner_texts()
    check("в списке наборов — наборы текущего инструмента с сохранённой доходностью, набор для недоступного стакана L4 отключён", any("тестовый набор" in o and "+13%" in o or "тестовый набор" in o and "+12" in o for o in opts)
          and sel.locator("option", has_text="набор на L4").get_attribute("disabled") is not None, str(opts))
    sel.select_option(label=[o for o in opts if o.startswith("тестовый набор")][0])
    check("под списком — итог, сохранённый в наборе", "доходность +12.5%" in pg.locator("[data-testid=tf-preset-info]").inner_text() and "сделок 7" in pg.locator("[data-testid=tf-preset-info]").inner_text(), pg.locator("[data-testid=tf-preset-info]").inner_text())
    pg.locator("[data-testid=tf-preset-apply]").click()
    pg.wait_for_timeout(4000)
    check("«Применить» загрузил набор с сервера: комиссия за сторону 0.009, депозит 5000, серия 2, инструмент прежний", field(pg, "Комиссия за сторону").locator("input").input_value() == "0.009" and field(pg, "Депозит").first.locator("input").input_value() == "5000"
          and pg.locator("[data-testid=tf-streak-up]").input_value() == "2" and pg.locator("[data-testid=tf-instrument]").input_value() == "tradfi:gold")
    check("после применения расчёт запущен, а в наборе записано «применён»", pg.locator("table.trades tbody tr").count() > 0 and pg.locator("[data-testid=tf-presets]", has_text="применён набор «тестовый набор»").count() == 1)

    # --- набор tradfi_smart из файла: загрузка (комиссия делится пополам) и выгрузка
    pg.get_by_role("button", name="⬆ Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(json.dumps(PRESET, ensure_ascii=False))
    pg.get_by_role("button", name="Применить и запустить").click()
    pg.wait_for_timeout(4000)
    check("набор tradfi_smart применён: комиссия за сторону = половина от «за вход и выход»", field(pg, "Комиссия за сторону").locator("input").input_value() == "0.009", field(pg, "Комиссия за сторону").locator("input").input_value())
    check("поля набора попали в панель (депозит, плечо, доля, отчёты подряд)", field(pg, "Депозит").first.locator("input").input_value() == "5000" and field(pg, "Плечо").locator("input").input_value() == "10"
          and field(pg, "Доля депозита").locator("input").input_value() == "20" and pg.locator("[data-testid=tf-streak-up]").input_value() == "2")
    check("режим «один раз на серию» и разворот из набора", pg.locator("[data-testid=tf-streak-mode]").input_value() == "once" and pg.locator("[data-testid=tf-reverse]").is_checked())
    check("инструмент после загрузки набора остался прежним", pg.locator("[data-testid=tf-instrument]").input_value() == "tradfi:gold")
    check("после набора идёт расчёт: тост и таблица", pg.locator(".toast", has_text="Набор tradfi_smart").count() >= 1)
    with pg.expect_download() as dl:
        pg.get_by_role("button", name="⬇ Набор tradfi_smart").click()
    saved = json.loads(Path(dl.value.path()).read_text(encoding="utf-8"))
    st = saved["settings"]["trade"]
    check("выгруженный набор — формат tradfi_smart: комиссия снова за вход и выход вместе", saved["name"] == "набор из e2e" and st["fee"] == "0.018" and st["deposit"] == "5000" and st["streakUp"] == "2"
          and st["exits"]["long"]["breakeven"] is True and saved["settings"]["signals"][0]["conditions"][0]["value"] == "1.2", json.dumps(st)[:200])

    # --- в мониторинг нельзя
    pg.get_by_test_id("cfg-to-monitor").click()
    pg.wait_for_timeout(500)
    check("«В мониторинг» для TradFi отказывает понятным текстом", pg.locator(".src-info", has_text="только в бэктесте").count() == 1)

    # --- автообновление данных
    pg.locator("[data-testid=tf-auto] input").check()
    before = pg.locator(".chips .chip", has_text="свечи до").inner_text()
    append_data(db_path)
    pg.wait_for_function("(prev) => document.querySelector('[data-testid=tf-chips]').innerText !== prev", arg=pg.locator("[data-testid=tf-chips]").inner_text(), timeout=60000)
    pg.wait_for_timeout(2500)
    after = pg.locator(".chips .chip", has_text="свечи до").inner_text()
    check("автопересчёт: новые свечи подтянулись без нажатия кнопок", after != before and pg.locator("[data-testid=tf-stale]").count() == 0, f"{before} -> {after}")
    pg.locator("[data-testid=tf-auto] input").uncheck()
    append_data(db_path)
    pg.wait_for_selector("[data-testid=tf-stale]", timeout=60000)
    check("автопересчёт выключен: страница говорит «есть новые данные»", pg.locator("[data-testid=tf-stale]").count() == 1)
    pg.locator("[data-testid=tf-stale] button").click()
    pg.wait_for_selector("[data-testid=tf-stale]", state="detached", timeout=30000)
    check("«пересчитать» убирает подсказку", pg.locator("[data-testid=tf-stale]").count() == 0)
    # минутные свечи без новой получасовки: график подтягивает их, но стратегию страница не пересчитывает и «есть новые данные» не говорит
    runs = []
    pg.on("request", lambda r: runs.append(r.url) if r.url.endswith("/api/backtest") and r.method == "POST" else None)
    chips = pg.locator("[data-testid=tf-chips]").inner_text()
    append_candles(db_path)
    pg.wait_for_function("(prev) => document.querySelector('[data-testid=tf-chips]').innerText !== prev", arg=chips, timeout=60000)
    pg.wait_for_timeout(2500)
    check("минутные свечи без новой получасовки: свечи в шапке обновились, пересчёта нет и подсказки «есть новые данные» нет", len(runs) == 0 and pg.locator("[data-testid=tf-stale]").count() == 0, f"расчётов: {len(runs)}")

    # --- другой инструмент и возврат в обычный режим
    pg.locator("[data-testid=tf-instrument]").select_option("tradfi:sp500")
    pg.wait_for_timeout(3500)
    check("смена инструмента: свои настройки (набор по умолчанию, а не загруженный)", field(pg, "Депозит").first.locator("input").input_value() != "5000" and "SP500" in pg.locator("[data-testid=tf-chips]").inner_text())
    mode.select_option("deep")
    pg.wait_for_selector("aside.params >> text=Лонг: Deep", timeout=30000)
    pg.wait_for_timeout(2500)
    check("возврат в обычный режим: снова Deep-пороги и BTC", pg.locator("aside.params", has_text="Лонг: Deep").count() == 1 and "BTC" in pg.locator("header .chips").first.inner_text())
    check("настройка обычного режима пережила заход в TradFi", field(pg, "Local ≥").locator("input").input_value() == "1.5" and stat_total(pg) == regular_total, f"{stat_total(pg)} vs {regular_total}")
    mode.select_option("tradfi")
    pg.wait_for_selector("[data-testid=tf-instrument]", timeout=30000)
    pg.wait_for_timeout(2500)
    check("при возврате в TradFi — последний выбранный инструмент", pg.locator("[data-testid=tf-instrument]").input_value() == "tradfi:sp500")

    # --- настройки переживают перезагрузку страницы
    pg.wait_for_timeout(1500)
    pg.reload()
    pg.wait_for_selector("[data-testid=tf-instrument]", timeout=30000)
    pg.wait_for_selector("table.trades tbody tr", timeout=60000)
    check("после перезагрузки открыт тот же режим и инструмент", pg.locator("[data-testid=tf-instrument]").input_value() == "tradfi:sp500")
    errs = [e for e in errors if "status of 422" not in e]
    check("в консоли нет неожиданных ошибок", not errs, "\n".join(errs)[:2000])


def signals_scenario(pg, fake, errors, base, presets_dir):
    """Сигналы в Telegram: проверка связи, включение по настройкам страницы и по набору из библиотеки, пример, пауза, список после перезагрузки, удаление."""
    pg.locator("[data-testid=tf-instrument]").select_option("tradfi:gold")
    pg.wait_for_timeout(3500)
    pg.locator("aside.params button.group-title", has_text="Сигналы в Telegram").click()
    pg.wait_for_selector("[data-testid=tf-signals]", timeout=15000)
    pg.wait_for_timeout(1000)
    check("Telegram привязан и отправка работает: предупреждений нет", pg.locator("[data-testid=tf-signals-off]").count() == 0 and pg.locator("[data-testid=tf-signals-unlinked]").count() == 0)
    check("пока ничего не отслеживается", "пока ничего не отслеживается" in pg.locator("[data-testid=tf-signals]").inner_text())
    pg.locator("[data-testid=tf-signals-test]").click()
    check("проверка связи: в чат пришло сообщение", fake.wait("Сигналы TradFi подключены") is not None and fake.sent[-1]["chat"] == "4242")
    name = pg.locator("[data-testid=tf-signals-name]")
    check("имя по умолчанию содержит инструмент", "GOLD" in name.input_value(), name.input_value())
    name.fill("золото e2e")
    dep0 = field(pg, "Депозит").first.locator("input").input_value()                # настройки страницы в момент включения слежения: их и должна вернуть кнопка «В бэктест»
    pg.locator("[data-testid=tf-signals-watch]").click()
    pg.wait_for_selector("[data-testid=tf-sub-1]", timeout=20000)
    welcome = fake.wait("Сигналы включены")
    check("включение: в Telegram пришло, что именно включено", welcome is not None and "конфиг «золото e2e»" in welcome["text"] and "Лонг" in welcome["text"] and "Шорт" in welcome["text"])
    check("в списке видны имя и «сделок ещё нет»", "золото e2e" in pg.locator("[data-testid=tf-sub-1]").inner_text() and "сделок по сигналам ещё нет" in pg.locator("[data-testid=tf-sub-stats-1]").inner_text())
    pg.locator("[data-testid=tf-signals-name]").fill("золото e2e")
    pg.locator("[data-testid=tf-signals-watch]").click()
    pg.wait_for_selector("[data-testid=tf-signals-error]", timeout=15000)
    check("то же имя второй раз: понятная ошибка, список не задвоился", "уже отслеживается" in pg.locator("[data-testid=tf-signals-error]").inner_text() and pg.locator("[data-testid^=tf-sub-stats-]").count() == 1)
    pg.locator("[data-testid=tf-sub-example-1]").click()
    sample = fake.wait("ПРИМЕР")
    check("пример: пришёл вход с картинкой", sample is not None and sample["method"] == "sendPhoto" and sample["photo"], str(sample and sample["text"][:200]))
    check("пример: пришёл и итог", fake.wait("итог прошлого сигнала") is not None)
    # --- автоторговля: настройки по биржам, тикеры (счетов в демо нет — действия шли бы в журнал как симуляция)
    check("автоторговля выключена по умолчанию", "автоторговля выключена" in pg.locator("[data-testid=tf-sub-auto-summary-1]").inner_text())
    pg.locator("[data-testid=tf-sub-auto-toggle-1]").click()
    pg.wait_for_selector("[data-testid=tf-auto-block-1]", timeout=10000)
    row = pg.locator("[data-testid=tf-auto-1-bybit]")
    check("в блоке биржи с тикерами золота: Bybit XAUUSDT, Upscale XAU, Hyperliquid xyz:GOLD",
          "XAUUSDT" in row.inner_text() and "симуляция" in row.inner_text() and "XAU" in pg.locator("[data-testid=tf-auto-1-upscale]").inner_text() and "xyz:GOLD" in pg.locator("[data-testid=tf-auto-1-hyperliquid]").inner_text())
    rx = pg.locator("[data-testid=tf-auto-1-risex]").inner_text()
    check("в блоке биржи есть RISEx с тикером XAU/USDC и подсказкой про /risex в боте", "RISEx" in rx and "XAU/USDC" in rx and "/risex" in rx and "симуляция" in rx, rx)
    bf = pg.locator("[data-testid=tf-auto-1-blofin]").inner_text()
    check("в блоке биржи есть BloFin с тикером XAU-USDT и подсказкой про /blofin в боте", "BloFin" in bf and "XAU-USDT" in bf and "/blofin" in bf and "симуляция" in bf, bf)
    pg.locator("[data-testid=tf-auto-open-1-bybit]").click()
    pg.wait_for_selector("[data-testid=tf-sub-auto-summary-1]:has-text('торгует: Bybit')", timeout=15000)
    check("автоторговля включена на Bybit: видно в сводке и появились настройки размера", pg.locator("[data-testid=tf-auto-1-bybit] select").count() == 1)
    pg.locator("[data-testid=tf-auto-1-bybit] input[aria-label$='доля на сделку']").fill("5")
    pg.locator("[data-testid=tf-auto-1-bybit] input[aria-label$='плечо']").fill("4")
    pg.locator("[data-testid=tf-auto-1-bybit] input[aria-label$='плечо']").press("Enter")          # Enter = подтвердить (как уход из поля)
    pg.locator("[data-testid=tf-auto-1-bybit] select").select_option("account")
    stack = pg.locator("[data-testid=tf-auto-stack-1-bybit]")
    check("поле «поз. по тикеру» по умолчанию 1 и рядом есть «?»", stack.input_value() == "1" and pg.locator("[data-testid=tf-auto-1-bybit] .help").count() >= 1, stack.input_value())
    stack.fill("0")
    stack.press("Enter")                                                                            # 0 — не число позиций: возвращается прежнее значение, на сервер не уходит
    pg.wait_for_timeout(500)
    check("«поз. по тикеру»: 0 не принимается", stack.input_value() == "1", stack.input_value())
    foreign = pg.locator("[data-testid=tf-auto-foreign-1-bybit]")
    check("галочка «игнор. чужих поз.» по умолчанию выключена и рядом есть «?»", not foreign.is_checked() and pg.locator("[data-testid=tf-auto-1-bybit] label:has([data-testid=tf-auto-foreign-1-bybit]) .help").count() == 1)
    foreign.click()                                                                                 # галочка управляемая: состояние меняется после ответа сервера
    pg.wait_for_selector("text=чужие позиции не мешают входу", timeout=10000)
    stack.fill("3")
    stack.press("Enter")
    pg.wait_for_selector("text=позиций по тикеру на Bybit — 3", timeout=10000)
    pg.wait_for_timeout(1500)
    pg.reload()
    pg.wait_for_selector("[data-testid=tf-instrument]", timeout=30000)
    pg.locator("aside.params button.group-title", has_text="Сигналы в Telegram").click()
    pg.wait_for_selector("[data-testid=tf-sub-1]", timeout=20000)
    pg.locator("[data-testid=tf-sub-auto-toggle-1]").click()
    pg.wait_for_selector("[data-testid=tf-auto-1-bybit] select", timeout=10000)
    check("настройки автоторговли (биржа, база, доля, плечо) пережили перезагрузку", pg.locator("[data-testid=tf-auto-1-bybit] select").input_value() == "account"
          and pg.locator("[data-testid=tf-auto-1-bybit] input[aria-label$='доля на сделку']").input_value() == "5" and pg.locator("[data-testid=tf-auto-1-bybit] input[aria-label$='плечо']").input_value() == "4",
          str([pg.locator("[data-testid=tf-auto-1-bybit] select").input_value(), pg.locator("[data-testid=tf-auto-1-bybit] input[aria-label$='доля на сделку']").input_value(), pg.locator("[data-testid=tf-auto-1-bybit] input[aria-label$='плечо']").input_value()]))
    check("«поз. по тикеру» = 3 пережило перезагрузку", pg.locator("[data-testid=tf-auto-stack-1-bybit]").input_value() == "3", pg.locator("[data-testid=tf-auto-stack-1-bybit]").input_value())
    check("галочка «игнор. чужих поз.» пережила перезагрузку", pg.locator("[data-testid=tf-auto-foreign-1-bybit]").is_checked())
    pg.locator("[data-testid=tf-tickers-check]").click()
    pg.wait_for_selector("[data-testid=tf-tickers-xyz100]", timeout=15000)
    check("таблица тикеров: у XYZ100 на Bybit тикера нет, на Upscale — NAS100; у CL на Upscale — WTI",
          "Bybit: нет" in pg.locator("[data-testid=tf-tickers-xyz100]").inner_text() and "NAS100" in pg.locator("[data-testid=tf-tickers-xyz100]").inner_text() and "WTI" in pg.locator("[data-testid=tf-tickers-cl]").inner_text()
          and "XAUUSDT" in pg.locator("[data-testid=tf-tickers-gold]").inner_text(), pg.locator("[data-testid=tf-tickers]").inner_text()[:300])
    pg.locator("[data-testid=tf-auto-open-1-bybit]").click()
    pg.wait_for_selector("[data-testid=tf-sub-auto-summary-1]:has-text('автоторговля выключена')", timeout=15000)
    # отслеживаемый конфиг применяется в бэктесте: настройки страницы возвращаются к тем, с которыми включено слежение
    dep = field(pg, "Депозит").first.locator("input")
    dep.fill("777")
    dep.press("Tab")
    pg.wait_for_timeout(500)
    check("до применения на странице другой депозит", dep.input_value() == "777")
    pg.locator("[data-testid=tf-sub-apply-1]").click()
    pg.wait_for_function("(want) => { const el = [...document.querySelectorAll('aside.params label.field')].find(l => l.textContent.includes('Депозит')); return el && el.querySelector('input').value === want; }", arg=dep0, timeout=30000)
    pg.wait_for_selector("table.trades tbody tr", timeout=60000)
    check("«В бэктест»: настройки конфига применены на странице и расчёт запущен", field(pg, "Депозит").first.locator("input").input_value() == dep0 and pg.locator("table.trades tbody tr").count() > 0)
    pg.locator("[data-testid=tf-sub-pause-1]").click()
    pg.wait_for_selector("[data-testid=tf-sub-pause-1]:has-text('Снять с паузы')", timeout=15000)
    check("пауза включена", "на паузе" in pg.locator("[data-testid=tf-sub-1]").inner_text())
    pg.reload()
    pg.wait_for_selector("[data-testid=tf-instrument]", timeout=30000)
    pg.locator("aside.params button.group-title", has_text="Сигналы в Telegram").click()
    pg.wait_for_selector("[data-testid=tf-sub-1]", timeout=20000)
    check("после перезагрузки подписка и пауза на месте", "на паузе" in pg.locator("[data-testid=tf-sub-1]").inner_text())
    pg.locator("[data-testid=tf-sub-pause-1]").click()
    pg.wait_for_selector("[data-testid=tf-sub-pause-1]:has-text('Пауза')", timeout=15000)

    # --- конфиг TradFi на страницах «Стратегии и позиции» и «Портфель и риск»
    pg.get_by_test_id("nav-monitor").click()
    pg.get_by_test_id("monitor-page").wait_for(timeout=15000)
    pg.wait_for_selector("[data-testid=mon-tradfi-card]", timeout=30000)
    card = pg.locator("[data-testid=mon-tradfi-card]", has_text="золото e2e")
    check("мониторинг: конфиг TradFi виден карточкой со статусом, планом выхода и автоторговлей", card.count() == 1 and "автоторговля выключена" in card.inner_text() and "SL" in card.inner_text() and "TradFi · GOLD" in card.inner_text(), card.inner_text()[:300])
    card.locator("[data-testid=mon-tradfi-more]").click()
    pg.wait_for_selector("[data-testid=mon-tradfi-details] [role=tab]", timeout=20000)
    tabs = pg.locator("[data-testid=mon-tradfi-details] [role=tab]").all_inner_texts()
    check("мониторинг: у конфига TradFi подробности — позиция, история, статистика, журнал", tabs == ["Позиция", "История", "Статистика", "Журнал"], str(tabs))
    pg.locator("[data-testid=mon-tradfi-details] [role=tab]", has_text="История").click()
    pg.wait_for_selector("[data-testid=mon-history]", timeout=10000)
    check("мониторинг: в истории TradFi есть закрытые сделки расчёта", pg.locator("[data-testid=mon-history] tbody tr").count() > 3)
    pg.get_by_test_id("tab-portfolio").click()
    pg.get_by_test_id("portfolio-page").wait_for(timeout=15000)
    pg.wait_for_selector("[data-testid=pf-row]", timeout=30000)
    row = pg.locator("[data-testid=pf-row]", has_text="TradFi · золото e2e")
    check("портфель: конфиг TradFi — строка таблицы стратегий (бэктест по его настройкам) без кнопки «в конфиг»", row.count() == 1 and "TradFi" in row.inner_text() and pg.locator("[data-testid=pf-size-save]").count() == 0, row.inner_text()[:200])
    pg.get_by_test_id("tab-strategies").click()
    pg.get_by_test_id("monitor-page").wait_for(timeout=15000)
    pg.wait_for_selector("[data-testid=mon-tradfi-card]", timeout=30000)
    pg.locator("[data-testid=mon-tradfi-card]", has_text="золото e2e").locator("[data-testid=mon-tradfi-apply]").click()
    pg.wait_for_selector("[data-testid=tf-instrument]", timeout=60000)
    pg.wait_for_function("(want) => { const el = [...document.querySelectorAll('aside.params label.field')].find(l => l.textContent.includes('Депозит')); return el && el.querySelector('input').value === want; }", arg=dep0, timeout=30000)
    check("мониторинг → «В бэктест»: страница бэктеста открылась с настройками конфига TradFi", pg.locator("[data-testid=tf-instrument]").input_value() == "tradfi:gold" and field(pg, "Депозит").first.locator("input").input_value() == dep0)
    pg.locator("aside.params button.group-title", has_text="Сигналы в Telegram").click()
    pg.wait_for_selector("[data-testid=tf-sub-1]", timeout=20000)

    # набор из библиотеки включается без применения к странице
    deposit_before = field(pg, "Депозит").first.locator("input").input_value()
    pg.locator("[data-testid=tf-preset-select]").select_option(index=1)
    pg.locator("[data-testid=tf-preset-watch]").click()
    preset_welcome = fake.wait("конфиг «тестовый набор»")
    check("набор из библиотеки: пришло приветствие с его настройками (плечо 10×, депозит 5 000 $)", preset_welcome is not None and "плечо 10x" in preset_welcome["text"] and "5 000 $" in preset_welcome["text"], str(preset_welcome and preset_welcome["text"][:300]))
    pg.wait_for_selector("[data-testid=tf-sub-2]", timeout=15000)
    check("страница и её настройки набором не изменились", field(pg, "Депозит").first.locator("input").input_value() == deposit_before)

    # свой набор сохраняется в библиотеку на сервере (presets/<инструмент>/<имя>.json) и применяется снова
    pg.locator("[data-testid=tf-preset-name]").fill("мой набор e2e")
    pg.locator("[data-testid=tf-preset-save]").click()
    pg.wait_for_selector("[data-testid=tf-preset-saved]", timeout=15000)
    saved_file = presets_dir / "gold" / "мой набор e2e.json"
    check("набор с сайта сохранён файлом в папку наборов в формате tradfi_smart", saved_file.is_file() and "settings" in json.loads(saved_file.read_text(encoding="utf-8")) and json.loads(saved_file.read_text(encoding="utf-8")).get("maverick_owner") is not None)
    check("в списке набор помечен ★ и выбран", "★ мой набор e2e" in pg.locator("[data-testid=tf-preset-select] option:checked").inner_text(), pg.locator("[data-testid=tf-preset-select] option:checked").inner_text())
    pg.locator("[data-testid=tf-preset-name]").fill("мой набор e2e")
    pg.locator("[data-testid=tf-preset-save]").click()                        # то же имя второй раз: подтверждение замены (диалог принимается)
    pg.wait_for_selector("[data-testid=tf-preset-saved]", timeout=15000)
    pg.reload()
    pg.wait_for_selector("[data-testid=tf-instrument]", timeout=30000)
    pg.wait_for_selector("[data-testid=tf-preset-select]", timeout=15000)
    pg.wait_for_function("() => document.querySelector('[data-testid=tf-preset-select]') && [...document.querySelector('[data-testid=tf-preset-select]').options].some(o => o.text.includes('мой набор e2e'))", timeout=15000)
    pg.locator("[data-testid=tf-preset-select]").select_option(label="★ мой набор e2e")
    pg.locator("[data-testid=tf-preset-apply]").click()
    pg.wait_for_selector("text=применён набор «мой набор e2e»", timeout=15000)
    check("сохранённый набор после перезагрузки применяется как любой другой", True)
    pg.locator("aside.params button.group-title", has_text="Сигналы в Telegram").click()
    pg.wait_for_selector("[data-testid=tf-sub-1]", timeout=20000)
    pg.locator("[data-testid=tf-preset-delete]").click()
    pg.wait_for_function("() => ![...document.querySelector('[data-testid=tf-preset-select]').options].some(o => o.text.includes('мой набор e2e'))", timeout=15000)
    check("свой набор удаляется кнопкой 🗑: файл исчезает с сервера", not saved_file.exists())

    # удаление
    pg.locator("[data-testid=tf-sub-delete-1]").click()
    pg.locator("[data-testid=tf-sub-remove-1]").click()
    pg.wait_for_selector("[data-testid=tf-sub-1]", state="detached", timeout=15000)
    check("удаление: конфиг исчез из списка, второй остался", pg.locator("[data-testid=tf-sub-2]").count() == 1)
    errs = [e for e in errors if "status of 422" not in e and "status of 409" not in e]
    check("в консоли после сигналов нет неожиданных ошибок", not errs, "\n".join(errs)[:2000])


def hidden_tab_scenario(b, base):
    """Скрытая вкладка не опрашивает сервер (время страницы ускоряется часами Playwright), а при возвращении обновляется сразу."""
    ctx = b.new_context(viewport={"width": 1500, "height": 900})
    ctx.clock.install()
    pg = ctx.new_page()
    hits = []
    pg.on("request", lambda r: hits.append(r.url) if "/api/tradfi/status" in r.url else None)
    pg.goto(base + "/")
    pg.wait_for_selector("[data-testid=tf-instrument]", timeout=30000)
    pg.wait_for_timeout(1500)
    before = len(hits)
    pg.clock.run_for(25000)
    pg.wait_for_timeout(1500)
    visible = len(hits)
    check("видимая вкладка опрашивает состояние данных (раз в 20 с)", visible > before, f"{before} -> {visible}")
    pg.evaluate("() => { Object.defineProperty(document, 'hidden', { configurable: true, get: () => true }); document.dispatchEvent(new Event('visibilitychange')); }")
    pg.clock.run_for(70000)
    pg.wait_for_timeout(1500)
    check("скрытая вкладка за 70 секунд страницы не сделала ни одного опроса", len(hits) == visible, f"{visible} -> {len(hits)}")
    pg.evaluate("() => { Object.defineProperty(document, 'hidden', { configurable: true, get: () => false }); document.dispatchEvent(new Event('visibilitychange')); }")
    pg.wait_for_timeout(2000)
    check("вернулись на вкладку — данные обновились сразу, не дожидаясь таймера", len(hits) > visible, f"{visible} -> {len(hits)}")
    ctx.close()


def main():
    from playwright.sync_api import sync_playwright
    tmp = Path(tempfile.mkdtemp(prefix="maverick-tradfi-e2e-"))
    procs = []
    try:
        make_regular(tmp)
        (tmp / "presets" / "gold").mkdir(parents=True)                      # библиотека наборов tradfi_smart на сервере
        (tmp / "presets" / "gold" / "тестовый набор.json").write_text(json.dumps({**PRESET, "results": {"total": {"totalReturn": 12.5, "trades": 7, "sharpe": 1.1, "maxDrawdown": -3.2, "winRate": 57.1}}}, ensure_ascii=False), encoding="utf-8")
        (tmp / "presets" / "gold" / "набор на L4.json").write_text(json.dumps({**PRESET, "settings": {**PRESET["settings"], "source": "l4"}}, ensure_ascii=False), encoding="utf-8")
        db_path = tmp / "marketdata.db"
        make_tradfi_db(db_path)
        if not (ROOT / "frontend" / "dist" / "index.html").exists():
            sys.exit("Сначала соберите фронтенд: (cd frontend && npm ci && npm run build)")
        bp, fp = free_port(), free_port()
        fake = FakeTelegram()
        from app.db import Database
        users = Database(tmp / "e2e.db")                                   # пользователь без входа (AUTH_ENABLED=false) уже привязал Telegram: сигналам есть куда приходить
        users.add_user("local", "local-e2e-password")
        users.link_telegram("local", 4242)
        env = dict(os.environ, SIGNALBOT_TOKEN="123:E2E", TELEGRAM_API_URL=f"http://127.0.0.1:{fake.port}", TRADFI_SIGNALS="true", WATCHDOG="off", SOURCES="binance", SOURCE_DEFAULT="binance", SOURCE_BINANCE_LABEL="Binance Maverick", SOURCE_BINANCE_FILE=str(tmp / "history_bn.csv"),
                   CACHE_DIR=str(tmp / "cache"), LIQ_SOURCE="", HISTORY_FILE="", SYMBOLS="BTC/USDT:USDT", SYMBOL_DEFAULT="BTC/USDT:USDT", STATE_FILE=str(tmp / "ui_state.json"),
                   ASSETS_FILE=str(tmp / "assets.json"), DB_FILE=str(tmp / "e2e.db"), AUTH_ENABLED="false", TRADFI_DB=str(db_path), TRADFI_PRESETS=str(tmp / "presets"),
                   LOCAL_MIN="1.85", SCALP_MIN="1.25", CONFIRM="2", TP_PCT="6", SL_PCT="2", SIDE="both", ONLY="", COOL_DROP="", COOL_DECLINES="", LIQ_HOURS="", COOLDOWN_H="0",
                   FEE="0.0005", SLIPPAGE="0", ORDER_SIZE="0.1", TOP_ENABLED="false", HISTORY_SYNC="false", CANDLES_SYNC="false",
                   VITE_PROXY_TARGET=f"http://127.0.0.1:{bp}", VITE_PORT=str(fp))
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(bp), "--log-level", "warning"], cwd=ROOT / "backend", env=env, start_new_session=True))
        procs.append(subprocess.Popen(["npx", "vite", "preview", "--host", "127.0.0.1", "--port", str(fp), "--strictPort"], cwd=ROOT / "frontend", env=env, stdout=subprocess.DEVNULL, start_new_session=True))
        wait_http(f"http://127.0.0.1:{bp}/api/health")
        wait_http(f"http://127.0.0.1:{fp}/")
        errors = []
        with sync_playwright() as p:
            chrome = os.getenv("CHROME_PATH")
            b = p.chromium.launch(executable_path=chrome, args=["--no-sandbox"]) if chrome else p.chromium.launch(args=["--no-sandbox"])
            pg = b.new_page(viewport={"width": 1700, "height": 1000})
            pg.on("console", lambda m: errors.append(f"после «{STEP[0]}»: {m.type}: {m.text}") if m.type in ("error", "warning") else None)
            pg.on("pageerror", lambda e: errors.append(f"после «{STEP[0]}»: pageerror: {e}"))
            scenario(pg, f"http://127.0.0.1:{fp}", db_path, errors)
            signals_scenario(pg, fake, errors, f"http://127.0.0.1:{fp}", tmp / "presets")
            hidden_tab_scenario(b, f"http://127.0.0.1:{fp}")
            b.close()
        # режим выключен, если базы нет
        os.rename(db_path, tmp / "gone.db")
        r = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{bp}/api/config", timeout=10).read())
        check("без базы режим выключен (в конфиге available=false)", r["tradfi"]["available"] is False and r["tradfi"]["instruments"] == [])
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{bp}/api/candles?symbol=tradfi:gold", headers={"X-Maverick": "1"}), timeout=10)
            code = 200
        except urllib.error.HTTPError as e:
            code = e.code
        check("без базы свечи TradFi отвечают 404, а пустой файл базы не создаётся", code == 404 and not db_path.exists(), f"код {code}")
    finally:
        for pr in procs:
            try:
                os.killpg(pr.pid, 15)
            except OSError:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nИТОГ:", "все проверки прошли" if not fails else f"упало: {fails}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
