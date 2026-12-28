"""E2E-проверка интерфейса в настоящем браузере на синтетических данных (боевые файлы не нужны и не трогаются).

    pip install playwright            # браузер: либо системный Chromium (CHROME_PATH), либо `playwright install chromium`
    (cd frontend && npm ci && npm run build)
    python e2e/run.py

Скрипт сам создаёт демо-данные во временной папке, поднимает бэкенд и `vite preview` на свободных портах,
проверяет выбор сделки, смену таймфрейма, листание, навигацию по сделкам, выбор источника и актива, сохранение
выбора между перезагрузками и подсказки «?», затем всё выключает.
Код возврата 0 — все проверки прошли.
"""
import csv
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
H = 3600
USER_PASS = "demo-pass-123"
fails = []
STEP = ["start"]       # последняя выполненная проверка — для привязки ошибок браузера к шагу сценария


def check(name, cond, extra=""):
    STEP[0] = name
    print(("OK   " if cond else "FAIL ") + name, extra)
    if not cond:
        fails.append(name)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def T(s):
    return int(datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())


def fmt(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%m-%d %H:%M")


def make_demo(d: Path):
    """150 дней минутных свечей и два источника отчётов: «coinbase» (без ликвидаций) и «binance» (с ликвидациями)."""
    random.seed(42)
    M, HMS = 60_000, 3_600_000
    t0 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    days = 150
    n = days * 1440
    price, drift, candles = 90000.0, 0.0, []
    for i in range(n):
        if i % 2000 == 0:
            drift = random.gauss(0, 0.00004)
        price *= 1 + drift + random.gauss(0, 0.00045)
        o = price
        h = o * (1 + abs(random.gauss(0, 0.0003)))
        l = o * (1 - abs(random.gauss(0, 0.0003)))
        c = o * (1 + random.gauss(0, 0.0002))
        candles.append((t0 + i * M, o, max(o, h, c), min(o, l, c), c))
    (d / "cache").mkdir()
    with open(d / "cache" / "binanceusdm_BTCUSDT_USDT_1m.csv", "w", newline="") as f:
        csv.writer(f).writerows(candles)
    k = 3000 / 90000        # второй актив с ценой ~3000: те же движения в другом масштабе
    with open(d / "cache" / "binanceusdm_ETHUSDT_USDT_1m.csv", "w", newline="") as f:
        csv.writer(f).writerows([(t, o * k, h * k, l * k, c * k) for t, o, h, l, c in candles])
    rows, loc, sc = [], 1.2, 1.2
    for k in range(days * 48):
        ts = t0 + k * HMS // 2
        idx = min(k * 30, n - 1)
        ret = (candles[idx][4] / candles[max(idx - 240, 0)][4] - 1) * 100
        loc = 0.9 * loc + 0.1 * (1.2 + ret * 0.8) + random.gauss(0, 0.12)
        sc = 0.8 * sc + 0.2 * (1.2 + ret * 1.1) + random.gauss(0, 0.2)
        rows.append((ts, loc, sc, max(0, random.gauss(300, 400)) * (1 + max(-ret, 0) * 3), max(0, random.gauss(200, 300)) * (1 + max(ret, 0) * 3)))
    hdr = ["id", "date_utc", "deep_global", "deep_local", "deep_scalp", "liq_long_k", "liq_short_k", "text"]
    for name, with_liq, noise in (("history_cb.csv", False, 0.0), ("history_bn.csv", True, 1.0)):
        with open(d / name, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(hdr)
            for i, (ts, a, b, ll, ls) in enumerate(rows, 1):
                # блок Top Coin как в настоящих отчётах: TIA и ARB торгуются, WBETH — нет (нет фьючерса)
                coin = ("TIA-USD      | 10.12", "ARBUSDT | 7.30", "WBETHUSDT | 12.40")[i % 3] if with_liq else None
                text = f"Deep\nTop Coin\n————————————————\n{coin}\nBTC-USD | 1.02\n" if coin else ""
                w.writerow([i, datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat(), 1.0,
                            round(a + random.gauss(0, 0.15 * noise), 2), round(b + random.gauss(0, 0.25 * noise), 2),
                            round(ll, 1) if with_liq else "", round(ls, 1) if with_liq else "", text])


def wait_http(url, timeout=40):
    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except Exception:
            time.sleep(0.4)
    raise SystemExit(f"не дождался {url}")


def field(pg, label):
    return pg.locator("aside.params label.field", has_text=label)


def num(pg, label):
    return field(pg, label).locator("input").first


def scenario(pg, base, state_url):
    reqs = []
    pg.on("request", lambda r: reqs.append(r.url.split("candles")[1]) if "/api/candles?" in r.url else None)
    pg.goto(base + "/?debug")
    pg.wait_for_selector("form.login-card", timeout=30000)
    check("без входа видна только форма логина, данных нет", pg.locator("table.trades").count() == 0 and pg.get_by_role("button", name="Войти").is_disabled())
    check("анонимный запрос к API отклонён", pg.evaluate("fetch('/api/config').then(r => r.status)") == 401)
    pg.get_by_label("Логин").fill("tester"); pg.get_by_label("Пароль").fill("не-тот-пароль")
    pg.get_by_role("button", name="Войти").click()
    pg.wait_for_selector(".login-card .banner.error", timeout=10000)
    check("неверный пароль: понятная ошибка, остаёмся на форме", "Неверный логин или пароль" in pg.locator(".login-card .banner.error").inner_text() and pg.locator("table.trades").count() == 0)
    pg.get_by_label("Пароль").fill(USER_PASS)
    pg.get_by_role("button", name="Войти").click()
    pg.wait_for_selector("table.trades tbody tr", timeout=30000)
    pg.wait_for_timeout(1500)
    check("после входа видны данные, в шапке имя пользователя", "tester" in pg.locator("[data-testid=user-button]").inner_text())
    vr = lambda: pg.evaluate("(() => { const r = window.__chart.timeScale().getVisibleRange(); return r ? [r.from, r.to] : null })()")
    rows = pg.locator("table.trades tbody tr")

    # --- источники
    sel = field(pg, "Источник метрик").locator("select")
    check("источники в списке", sel.locator("option").all_inner_texts() == ["Coinbase Maverick", "Binance Maverick"])
    check("источник по умолчанию из env", sel.input_value() == "binance")
    n_bn, tot_bn = rows.count(), pg.locator(".card-value").first.inner_text()
    sel.select_option("coinbase")
    pg.wait_for_timeout(3000)
    check("смена источника пересчитывает бэктест", (rows.count(), pg.locator(".card-value").first.inner_text()) != (n_bn, tot_bn))
    sel.select_option("binance")
    pg.wait_for_timeout(3000)

    # --- выбор сделки и ТФ
    tr = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({})}).then(r => r.json())""")["trades"][4]
    ea, eb = tr["entry_ts"] // 1000, tr["exit_ts"] // 1000
    pad = max((eb - ea) * 0.6, 6 * H)
    exp = (ea - pad, eb + pad)
    tol = (exp[1] - exp[0]) * 0.08
    near = lambda v: bool(v) and abs(v[0] - exp[0]) < tol and abs(v[1] - exp[1]) < tol
    check("старт: виден весь период", vr()[1] - vr()[0] > 100 * 86400)
    rows.nth(4).click()
    pg.wait_for_timeout(2500)
    v = vr()
    check("выбор сделки приближает график к ней", near(v), f"{fmt(v[0])} .. {fmt(v[1])}")
    for label, sec in (("1h", 3600), ("15m", 900), ("4h", 14400)):
        n0 = len(reqs)
        pg.locator(".seg button", has_text=label).first.click()
        pg.wait_for_timeout(2500)
        v = vr()
        check(f"ТФ {label}: вид остаётся на сделке и запрошен tf={sec}", near(v) and any(f"tf={sec}" in r for r in reqs[n0:]), f"{fmt(v[0])} .. {fmt(v[1])}")

    # --- навигация по сделкам
    pg.get_by_title("Следующая сделка").click()
    pg.wait_for_timeout(2500)
    check("▶ — следующая сделка", pg.locator(".sel-info").inner_text().startswith("#6"))
    pg.keyboard.press("ArrowLeft")
    pg.wait_for_timeout(2000)
    check("← — предыдущая сделка", pg.locator(".sel-info").inner_text().startswith("#5"))
    pg.locator(".seg button", has_text="Авто").first.click()
    pg.wait_for_timeout(2500)
    v = vr()
    check("возврат в «Авто» оставляет вид на сделке", abs((v[0] + v[1]) / 2 - (ea + eb) / 2) < 12 * H, f"{fmt(v[0])} .. {fmt(v[1])}")

    # --- листание из середины истории
    rows.nth(60).scroll_into_view_if_needed()
    rows.nth(60).click()
    pg.wait_for_timeout(2000)
    pg.locator(".seg button", has_text="15m").first.click()
    pg.wait_for_timeout(2500)
    v0, n0 = vr(), len(reqs)
    box = pg.locator(".price").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    pg.mouse.move(x, y)
    pg.mouse.down()
    pg.mouse.move(x + 900, y, steps=20)
    pg.mouse.up()
    pg.wait_for_timeout(2500)
    v1 = vr()
    check("листание сдвигает вид в прошлое", v0[0] - v1[0] > (v0[1] - v0[0]) * 0.3)
    span = v1[1] - v1[0]
    for _ in range(3):
        pg.mouse.move(x, y)
        pg.mouse.down()
        pg.mouse.move(x + 1400, y, steps=30)
        pg.mouse.up()
        pg.wait_for_timeout(2200)
    v2 = vr()
    check("дальнее листание догружает свечи, масштаб сохраняется", v2[0] < v1[0] - span and len(reqs) > n0 and abs((v2[1] - v2[0]) - span) < span * 0.15,
          f"{fmt(v2[0])} .. {fmt(v2[1])}, запросов +{len(reqs) - n0}")
    rows.nth(60).click()
    pg.wait_for_timeout(2500)
    v3 = vr()
    check("повторный клик по сделке возвращает к ней", v3[0] > v2[0], f"{fmt(v3[0])} .. {fmt(v3[1])}")

    # --- актив: другие свечи и пересчёт
    asset = field(pg, "Актив")
    check("активы в списке", asset.locator("option").all_inner_texts() == ["BTC/USDT:USDT", "ETH/USDT:USDT", "＋ Добавить актив…"])
    btc_price = float(rows.nth(0).locator("td").nth(3).inner_text().replace("\xa0", "").replace(" ", "").replace(",", "."))
    asset.locator("select").select_option("ETH/USDT:USDT")
    pg.wait_for_timeout(3500)
    eth_price = float(rows.nth(0).locator("td").nth(3).inner_text().replace("\xa0", "").replace(" ", "").replace(",", "."))
    check("смена актива пересчитала сделки на ценах актива", btc_price > 20000 > eth_price > 100, f"BTC {btc_price} -> ETH {eth_price}")
    check("после смены актива шкала цены подобрана под ETH", 0 < float(pg.locator(".price .chart-host").get_attribute("data-price-top")) < 20000, pg.locator(".price .chart-host").get_attribute("data-price-top"))
    asset.locator("select").select_option("BTC/USDT:USDT")
    pg.wait_for_timeout(3500)
    # ручное масштабирование по цене (перетаскивание шкалы справа) отключает автошкалу — после смены актива она должна вернуться
    box = pg.locator(".price .chart-host").bounding_box()
    pg.mouse.move(box["x"] + box["width"] - 25, box["y"] + box["height"] / 2); pg.mouse.down()
    pg.mouse.move(box["x"] + box["width"] - 25, box["y"] + box["height"] / 2 - 120, steps=8); pg.mouse.up()
    asset.locator("select").select_option("ETH/USDT:USDT")
    pg.wait_for_timeout(3500)
    check("шкала цены, сдвинутая вручную, после смены актива снова подобрана автоматически", 0 < float(pg.locator(".price .chart-host").get_attribute("data-price-top")) < 20000, pg.locator(".price .chart-host").get_attribute("data-price-top"))
    asset.locator("select").select_option("BTC/USDT:USDT")
    pg.wait_for_timeout(3500)

    # --- сохранение выбора по связкам «источник + актив»
    src = field(pg, "Источник метрик").locator("select")
    num(pg, "Стоп-лосс").fill("7")
    pg.locator(".seg button", has_text="1h").first.click()
    pg.wait_for_timeout(1200)                     # дебаунс сохранения
    src.select_option("coinbase")
    pg.wait_for_timeout(3000)
    check("новая связка начинает с умолчаний из env", num(pg, "Стоп-лосс").input_value() == "2")
    num(pg, "Стоп-лосс").fill("8")
    pg.locator(".seg button", has_text="4h").first.click()
    pg.wait_for_timeout(1200)
    src.select_option("binance")
    pg.wait_for_timeout(3000)
    check("возврат к связке восстанавливает её параметры и ТФ", num(pg, "Стоп-лосс").input_value() == "7"
          and "on" in (pg.locator(".seg button", has_text="1h").first.get_attribute("class") or ""))
    asset.locator("select").select_option("ETH/USDT:USDT")
    pg.wait_for_timeout(3000)
    check("у другого актива свои настройки", num(pg, "Стоп-лосс").input_value() == "2")
    pg.wait_for_timeout(1000)
    saved = pg.evaluate(f"fetch('{state_url}').then(r => r.json())")
    check("состояние записано на сервере", saved.get("last") == {"source": "binance", "symbol": "ETH/USDT:USDT"} and len(saved.get("profiles", {})) >= 3,
          str(saved.get("last")))
    pg.reload()
    pg.wait_for_selector("table.trades tbody tr", timeout=30000)
    pg.wait_for_timeout(1500)
    check("после перезагрузки восстановлены последние источник и актив",
          field(pg, "Источник метрик").locator("select").input_value() == "binance" and field(pg, "Актив").locator("select").input_value() == "ETH/USDT:USDT")
    field(pg, "Актив").locator("select").select_option("BTC/USDT:USDT")
    pg.wait_for_timeout(3000)
    check("после перезагрузки сохранены параметры связки", num(pg, "Стоп-лосс").input_value() == "7")

    # --- добавление актива: проверка на бирже, фоновая загрузка, уведомления
    sel_asset = field(pg, "Актив").locator("select")
    toast = pg.locator(".toast")

    def add_asset(text):
        sel_asset.select_option("__add_asset__")
        pg.locator(".add-asset input[type=text]").fill(text)
        pg.get_by_role("button", name="Добавить и скачать").click()

    add_asset("xyz")
    pg.wait_for_timeout(800)
    check("несуществующий актив: понятная ошибка и подсказка, список не изменился",
          "нет на binanceusdm" in pg.locator(".add-asset").inner_text() and sel_asset.locator("option").count() == 3, pg.locator(".add-asset .bad-text").inner_text()[:80])
    pg.locator(".add-asset input[type=text]").fill("ethz")
    pg.get_by_role("button", name="Добавить и скачать").click(); pg.wait_for_timeout(600)
    check("в ошибке есть похожие активы", "ETH/USDT:USDT" in pg.locator(".add-asset .bad-text").inner_text())
    pg.locator(".add-asset input[type=text]").fill("sol")
    pg.get_by_role("button", name="Добавить и скачать").click(); pg.wait_for_selector(".toast", timeout=8000); pg.wait_for_timeout(300)
    t_all = toast.all_inner_texts()
    check("после добавления сообщение: качается в фоне, придёт уведомление",
          len(t_all) == 1 and "скачиваются в фоне" in t_all[0] and "придёт уведомление" in t_all[0], f"тостов {len(t_all)}: {t_all}")
    opts = sel_asset.locator("option").all_inner_texts()
    check("новый актив в списке с пометкой «загружается»", any(o.startswith("SOL/USDT:USDT") and "загружается" in o for o in opts), str(opts))
    check("в шапке виден ход загрузки", pg.locator(".chip-job", has_text="SOL").count() == 1)
    check("пока качается, актив выбрать нельзя", sel_asset.locator("option", has_text="SOL").first.get_attribute("disabled") is not None)
    pg.wait_for_selector(".toast-success", timeout=30000)
    check("по завершении приходит уведомление об успехе", "Свечи SOL/USDT:USDT загружены" in pg.locator(".toast-success").first.inner_text(), pg.locator(".toast-success").first.inner_text()[:80])
    check("ход загрузки из шапки исчез", pg.locator(".chip-job").count() == 0)
    pg.get_by_role("button", name="Открыть SOL/USDT:USDT").click()
    pg.wait_for_timeout(3500)
    sol_price = float(rows.nth(0).locator("td").nth(3).inner_text().replace("\xa0", "").replace(" ", "").replace(",", "."))
    check("кнопка «Открыть» переключила на новый актив, бэктест на его ценах", sel_asset.input_value() == "SOL/USDT:USDT" and sol_price < 1000, f"цена входа {sol_price}")
    check("уведомление закрылось после действия", pg.locator(".toast-success").count() == 0)

    # уведомление не теряется при перезагрузке страницы во время загрузки
    add_asset("doge")
    pg.wait_for_timeout(1500)
    pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(1200)
    check("после перезагрузки загрузка всё ещё отображается", pg.locator(".chip-job", has_text="DOGE").count() == 1)
    pg.wait_for_selector(".toast-success", timeout=30000)
    check("уведомление пришло и после перезагрузки", "DOGE/USDT:USDT загружены" in pg.locator(".toast-success").first.inner_text())
    pg.locator(".toast-close").first.click(); pg.wait_for_timeout(600)
    pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(2500)
    check("закрытое уведомление больше не показывается", pg.locator(".toast").count() == 0)

    # ошибка загрузки
    add_asset("fail")
    pg.wait_for_selector(".toast-error", timeout=30000)
    check("ошибка загрузки показана в уведомлении с причиной", "429" in pg.locator(".toast-error").first.inner_text(), pg.locator(".toast-error").first.inner_text()[:100])
    pg.locator(".toast-close").first.click()

    # убрать добавленный актив
    sel_asset.select_option("SOL/USDT:USDT"); pg.wait_for_timeout(3000)
    pg.get_by_role("button", name="убрать «SOL/USDT:USDT» из списка").click(); pg.wait_for_timeout(3000)
    check("убранный актив исчез из списка, выбран актив по умолчанию", "SOL/USDT:USDT" not in sel_asset.locator("option").all_inner_texts() and sel_asset.input_value() == "BTC/USDT:USDT")
    sel_asset.select_option("BTC/USDT:USDT"); pg.wait_for_timeout(2500)

    # --- тейки частями и безубыток
    pg.wait_for_timeout(500)
    check("по умолчанию один тейк на 100%", pg.locator(".tp-row").count() == 1 and "Σ долей: 100%" in pg.locator(".tp-sum").inner_text())
    pg.locator(".tp-editor .seg button", has_text="2").click()
    check("кнопка «2» даёт два тейка по 50%", pg.locator(".tp-row").count() == 2 and pg.locator(".tp-row input").nth(1).input_value() == "50")
    pg.locator(".tp-editor .seg button", has_text="3").first.click()
    pg.locator(".tp-editor .seg button", has_text="1").first.click()
    check("с 3 тейков можно вернуться на 1 (регрессия)", pg.locator(".tp-row").count() == 1 and pg.locator(".tp-row input").nth(1).input_value() == "100")
    pg.locator(".tp-editor .seg button", has_text="2").first.click()
    tp_in = pg.locator(".tp-row input")                      # [pct1, share1, pct2, share2]
    tp_in.nth(0).fill("3"); tp_in.nth(2).fill("6")
    tp_in.nth(1).fill("70")                                  # 70 + 50 = 120% — ошибка
    run_btn = pg.locator("button.run")
    check("доли не 100% блокируют запуск и объясняют почему", run_btn.is_disabled() and "Исправьте" in run_btn.inner_text() and "120" in pg.locator(".tp-sum").inner_text(),
          pg.locator(".tp-sum").inner_text()[:60])
    pg.get_by_role("button", name="дополнить до 100%").click()
    check("«дополнить до 100%» кладёт остаток на последний тейк", tp_in.nth(3).input_value() == "30" and not run_btn.is_disabled())
    be = pg.locator(".tp-editor label.field.check input")
    be.check()
    run_btn.click(); pg.wait_for_timeout(3500)
    n_rows = rows.count()
    cells = [rows.nth(i).locator("td").nth(7).inner_text() for i in range(n_rows)]
    check("в таблице сделок есть колонка тейков вида n/2", n_rows > 0 and all(c in ("0/2", "1/2", "2/2") or c == "–" for c in cells) and any(c in ("1/2", "2/2") for c in cells),
          f"{n_rows} сделок, {sorted(set(cells))}")
    check("в статистике появилась карточка «Дошли до тейков»", pg.locator(".card-label", has_text="Дошли до тейков").count() == 1)
    hit = next(i for i, c in enumerate(cells) if c in ("1/2", "2/2"))
    rows.nth(hit).scroll_into_view_if_needed(); rows.nth(hit).click(); pg.wait_for_timeout(2500)
    info = pg.locator(".sel-info").inner_text()
    check("сводка сделки показывает исполнения частями с метриками DG/DL/DS на момент каждого", "TP1 70%" in info and info.count("DG ") >= 2 and info.count("DS ") >= 2 and "TP1 70% @" in info, info[-160:])
    bes = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'},
        body: JSON.stringify({tps:[{pct:3,share:70},{pct:6,share:30}], be_after_tp1:true})}).then(r => r.json())""")
    reasons = {t["reason"] for t in bes["trades"]}
    check("API: сделки с безубытком и частичными тейками", {"TP", "SL"} & reasons and all(abs(sum(f["share"] for f in t["fills"]) - 1) < 1e-9 for t in bes["trades"]), str(sorted(reasons)))
    pg.wait_for_timeout(1200)
    pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(1500)
    check("после перезагрузки сохранились тейки частями и БУ", pg.locator(".tp-row").count() == 2 and pg.locator(".tp-row input").nth(1).input_value() == "70"
          and pg.locator(".tp-editor label.field.check input").is_checked())
    check("у блока тейков есть подсказки «?»", pg.locator(".tp-editor .help").count() >= 4)

    # --- стоп и тейки в ATR вместо %
    on = lambda tid: pg.locator(f"[data-testid={tid}].on").count() == 1
    check("по умолчанию стоп и тейки в %, настроек ATR нет", on("sl-unit-pct") and on("tp-unit-pct") and pg.locator("[data-testid=atr-tf]").count() == 0
          and pg.locator(".tp-row em").first.inner_text() == "%" and field(pg, "Стоп-лосс").locator("em").inner_text() == "%")
    pg.locator("[data-testid=sl-unit-atr]").click()
    check("стоп в ATR: подпись поля «ATR», появились таймфрейм и период ATR", field(pg, "Стоп-лосс").locator("em").inner_text() == "ATR"
          and pg.locator("[data-testid=atr-tf]").count() == 1 and field(pg, "ATR: период").count() == 1 and pg.locator(".tp-row em").first.inner_text() == "%")
    pg.locator("[data-testid=tp-unit-atr]").click()
    check("тейки в ATR: подпись уровней «ATR», настройки ATR общие", pg.locator(".tp-row em").first.inner_text() == "ATR" and pg.locator("[data-testid=atr-tf]").count() == 1)
    num(pg, "Стоп-лосс").fill("1.5")
    pg.locator("[data-testid=atr-tf]").select_option("1h")
    num(pg, "ATR: период").fill("10")
    with pg.expect_request(lambda r: r.url.endswith("/api/backtest") and r.method == "POST") as req:
        run_btn.click()
    body = req.value.post_data_json
    check("в запрос уходят единицы, таймфрейм и период ATR", body.get("sl_unit") == "atr" and body.get("tp_unit") == "atr" and body.get("atr_tf") == "1h" and body.get("atr_period") == 10 and body.get("sl_pct") == 1.5, str({k: body.get(k) for k in ("sl_unit", "tp_unit", "atr_tf", "atr_period", "sl_pct")}))
    pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(1500)
    atr_api = pg.evaluate("""(b) => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify(b)}).then(r => r.json())""", body)
    ok = atr_api["trades"] and all(t["atr"] > 0 and abs(abs(t["entry"] - t["sl"]) - 1.5 * t["atr"]) < 1e-6 * t["entry"] for t in atr_api["trades"])
    check("сделки в ответе: стоп отстоит от входа на 1.5 ATR(1h, 10)", bool(ok), f"{len(atr_api['trades'])} сделок")
    pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(1500)
    check("после перезагрузки сохранились единицы, таймфрейм и период ATR", on("sl-unit-atr") and on("tp-unit-atr") and pg.locator("[data-testid=atr-tf]").input_value() == "1h" and num(pg, "ATR: период").input_value() == "10")
    pg.locator("[data-testid=sl-unit-pct]").click(); pg.locator("[data-testid=tp-unit-pct]").click()
    num(pg, "Стоп-лосс").fill("2")
    check("обратно в %: настройки ATR скрыты", pg.locator("[data-testid=atr-tf]").count() == 0 and on("sl-unit-pct"))

    # --- момент входа: по уровню / при пересечении порога вверх или вниз
    check("по умолчанию вход «по уровню»: выбора метрики нет", pg.locator("[data-testid=long-cross]").input_value() == "level" and pg.locator("[data-testid=short-cross]").input_value() == "level"
          and pg.locator("[data-testid=long-cross-metric]").count() == 0 and pg.locator("[data-testid=short-cross-metric]").count() == 0)
    check("у «Момент входа» есть подсказки «?» в секциях лонга и шорта", pg.locator("aside.params label.field", has_text="Момент входа").locator(".help").count() == 2)
    lvl = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({confirm: 1})}).then(r => r.json())""")
    pg.locator("[data-testid=long-cross]").select_option("up")
    check("после выбора пересечения появился выбор метрики (по умолчанию Scalp)", pg.locator("[data-testid=long-cross-metric]").input_value() == "scalp" and pg.locator("[data-testid=short-cross-metric]").count() == 0)
    pg.locator("[data-testid=long-cross-metric]").select_option("global")
    check("у метрики без порога (Global не задан) видно предупреждение", pg.locator("[data-testid=long-cross-issue]").count() == 1 and "Global" in pg.locator("[data-testid=long-cross-issue]").inner_text())
    pg.locator("[data-testid=long-cross-metric]").select_option("scalp"); pg.locator("[data-testid=long-cross]").select_option("down")
    pg.locator("[data-testid=short-cross]").select_option("up"); pg.locator("[data-testid=short-cross-metric]").select_option("local")
    check("предупреждения нет, когда у метрики есть порог", pg.locator("[data-testid=long-cross-issue]").count() == 0 and pg.locator("[data-testid=short-cross-issue]").count() == 0)
    with pg.expect_request(lambda r: r.url.endswith("/api/backtest") and r.method == "POST") as req:
        run_btn.click()
    body = req.value.post_data_json
    check("в запрос уходят момент входа и метрика для лонга и шорта", body.get("long_cross") == "down" and body.get("long_cross_metric") == "scalp" and body.get("short_cross") == "up" and body.get("short_cross_metric") == "local",
          str({k: body.get(k) for k in ("long_cross", "long_cross_metric", "short_cross", "short_cross_metric")}))
    pg.wait_for_selector("table.trades tbody tr, .empty, .banner", timeout=30000); pg.wait_for_timeout(1500)
    api = lambda b: pg.evaluate("""(b) => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify(b)}).then(r => r.json())""", b)
    up = api({"confirm": 1, "long_cross": "up", "long_cross_metric": "scalp"})
    n_long = lambda r: sum(1 for s in r["signals"] if s["side"] == "long")
    check("API: при пересечении вверх лонг-сигналов не больше, чем «по уровню», и они есть", 0 < n_long(up) <= n_long(lvl), f"{n_long(up)} из {n_long(lvl)}")
    pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(1500)
    check("после перезагрузки сохранились момент входа и метрика", pg.locator("[data-testid=long-cross]").input_value() == "down" and pg.locator("[data-testid=short-cross]").input_value() == "up"
          and pg.locator("[data-testid=short-cross-metric]").input_value() == "local")
    pg.locator("[data-testid=long-cross]").select_option("level"); pg.locator("[data-testid=short-cross]").select_option("level")
    check("обратно «по уровню»: выбор метрики скрыт", pg.locator("[data-testid=long-cross-metric]").count() == 0 and pg.locator("[data-testid=short-cross-metric]").count() == 0)

    # --- топ-коины
    check("пока торговля топ-коинами выключена, вкладок нет", pg.locator(".tabs-row").count() == 0)
    pg.get_by_role("button", name="Топ-коины", exact=False).first.click() if "▸" in pg.locator("aside.params .group-head", has_text="Топ-коины").inner_text() else None
    field(pg, "торговать топ-коином").locator("input").check()
    check("у параметров топ-коинов есть «?»", all(field(pg, l).locator(".help").count() >= 1 for l in ("Размер", "Держать / качать", "Значение в отчёте")))
    check("у топ-коинов свой редактор тейков (второй на панели)", pg.locator(".tp-editor").count() == 2)
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    tabs = pg.locator(".tabs-row .seg button")
    check("после включения появились вкладки, у «Топ-коины» отмечена докачка", tabs.count() == 2 and "Топ-коины · 0" in tabs.nth(1).inner_text() and "⏬" in tabs.nth(1).inner_text(), tabs.all_inner_texts().__str__())
    tabs.nth(1).click(); pg.wait_for_timeout(800)
    check("на вкладке видно, что свечей нет, и кнопка «Скачать свечи»", pg.locator(".top-pending").count() == 1 and pg.locator(".top-pending button", has_text="Скачать свечи").count() == 1, pg.locator(".top-pending").inner_text()[:120])
    reasons = pg.locator(".reasons").inner_text()
    check("пропущенные сигналы объяснены причинами", "нет бессрочного USDT-контракта" in reasons and "нужно скачать свечи" in reasons, reasons[:200])
    n_pending = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({top_enabled: true})}).then(r => r.json())""")["top"]["pending"]
    check("API: ждут только TIA и ARB, не WBETH", sorted({i["symbol"] for i in n_pending["items"]}) == ["ARB/USDT:USDT", "TIA/USDT:USDT"], str(n_pending["symbols"]))
    pg.locator(".top-pending button", has_text="Скачать свечи").click(); pg.wait_for_selector(".toast:has-text('скачиваются в фоне')", timeout=8000); pg.wait_for_timeout(300)
    check("после нажатия: сообщение о фоновой загрузке и ход в шапке", any("скачиваются в фоне" in x for x in pg.locator(".toast").all_inner_texts()) and pg.locator(".chip-job", has_text="Топ-коины").count() == 1,
          f"{pg.locator('.toast').all_inner_texts()} chips={pg.locator('.chip-job').all_inner_texts()}")
    pg.wait_for_selector(".toast-success", timeout=40000)
    check("по завершении уведомление, свечи монет в кеше", "Свечи топ-коинов загружены" in pg.locator(".toast-success").first.inner_text())
    pg.wait_for_timeout(3500)
    check("сделки пересчитались автоматически, докачка не нужна", pg.locator(".top-pending").count() == 0 and rows.count() > 0 and "Топ-коины · 0" not in tabs.nth(1).inner_text(), tabs.nth(1).inner_text())
    heads = pg.locator("table.trades thead th").all_inner_texts()
    check("таблица топ-коинов: колонки монета и значение в отчёте", "монета" in heads and "в отчёте" in heads, str(heads))
    coins = {c.strip(" ⏳") for c in pg.locator("table.trades tbody tr td:nth-child(12)").all_inner_texts()}
    check("в таблице только торгуемые монеты", coins <= {"TIA", "ARB"} and coins, str(coins))
    top_tr = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({top_enabled: true})}).then(r => r.json())""")["top"]["trades"]
    check("у сделок по монетам размер 100$ и свои цены", all(t["symbol"] in ("TIA/USDT:USDT", "ARB/USDT:USDT") and t["entry"] < 200 for t in top_tr) and len(top_tr) == rows.count(), f"{len(top_tr)} сделок")
    n_req = len(reqs)
    rows.nth(0).click(); pg.wait_for_timeout(2500)
    first = top_tr[0]
    sym_q = first["symbol"].replace("/", "%2F").replace(":", "%3A")
    check("клик по сделке открывает график монеты", any("symbol=" + sym_q in r for r in reqs[n_req:]) and first["symbol"].split("/")[0] in pg.locator(".sel-info").inner_text(), pg.locator(".sel-info").inner_text()[:80])
    ea2, eb2 = first["entry_ts"] // 1000, first["exit_ts"] // 1000
    v = vr()
    check("график монеты приближен к сделке", bool(v) and v[0] <= ea2 and v[1] >= eb2 and v[1] - v[0] < 10 * 86400, f"{fmt(v[0])} .. {fmt(v[1])}")
    other = next(c for c in ("TIA/USDT:USDT", "ARB/USDT:USDT") if c != first["symbol"])
    pg.locator("table.mini.clickable tbody tr", has_text=other.split("/")[0]).click(); pg.wait_for_timeout(2500)
    check("клик по монете в разрезе открывает её первую сделку", other.split("/")[0] in pg.locator(".sel-info").inner_text(), pg.locator(".sel-info").inner_text()[:60])
    check("в сводке видно монету из отчёта и значение", "в отчёте" in pg.locator(".sel-info").inner_text())
    tabs.nth(0).click(); pg.wait_for_timeout(2500)
    heads = pg.locator("table.trades thead th").all_inner_texts()
    check("возврат на основную вкладку: снова Local/Scalp и график основного актива", "Local" in heads and pg.locator(".top-panel, [data-testid=top-panel]").count() == 0 and any("symbol=BTC" in r for r in reqs[n_req:]))
    # параметры топ-коинов сохраняются и меняют результат
    top_size = pg.locator("aside.params label.field", has_text="Размер").first.locator("input")
    top_size.fill("250")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    tabs.nth(1).click(); pg.wait_for_timeout(800)
    check("размер 250$ отражён в карточке итога", "по 250 $" in pg.locator("[data-testid=top-panel] .card-sub").first.inner_text())
    pg.wait_for_timeout(900)
    pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(1500)
    check("после перезагрузки настройки топ-коинов сохранены, вкладки на месте",
          pg.locator(".tabs-row .seg button").count() == 2 and pg.locator("aside.params label.field", has_text="Размер").first.locator("input").input_value() == "250")

    # --- фильтр тренда
    check("фильтр тренда выключен по умолчанию, чипа нет", pg.locator(".chip", has_text="тренд:").count() == 0)
    pg.get_by_role("button", name="Фильтр: тренд (EMA)").click() if "▸" in pg.get_by_role("button", name="Фильтр: тренд (EMA)").inner_text() else None
    field(pg, "торговать только по тренду").locator("input").check()
    emas = pg.locator(".ema-row input")
    check("предложены EMA 5/10/20/50/100/200, по умолчанию 50 и 200", pg.locator(".ema-row label").all_inner_texts() == ["5", "10", "20", "50", "100", "200"] and [emas.nth(i).is_checked() for i in range(6)] == [False, False, False, True, False, True])
    emas.nth(5).uncheck(); emas.nth(2).check()                       # 200 выкл, 20 вкл
    n_before = rows.count()
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    chip = pg.locator(".chip", has_text="тренд:")
    check("после запуска виден чип с числом отсечённых сигналов", chip.count() == 1 and "отсечено" in chip.inner_text(), chip.all_inner_texts().__str__())
    api_t = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({trend_enabled: true, trend_emas: [20, 50], trend_tf: '1h'})}).then(r => r.json())""")
    base_t = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({trend_enabled: false})}).then(r => r.json())""")
    check("API: с трендом сделок не больше, отсечённые сигналы помечены", len(api_t["trades"]) <= len(base_t["trades"]) and api_t["trend"]["blocked"] > 0 and not any(s["taken"] and s["trend_blocked"] for s in api_t["signals"]), str(api_t["trend"]))
    # короткие EMA 5 и 10: выбираются в интерфейсе, расчёт идёт, быстрый фильтр режет не меньше, чем медленный (цена должна быть выше/ниже ВСЕХ выбранных)
    emas.nth(2).uncheck(); emas.nth(3).uncheck(); emas.nth(0).check(); emas.nth(1).check()
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    chip5 = pg.locator(".chip", has_text="тренд:")
    api_f = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({trend_enabled: true, trend_emas: [5, 10], trend_tf: '1h'})}).then(r => r.json()).then(j => ({trades: j.trades.length, trend: j.trend, ok: j.trades.length >= 0}))""")
    api_bad = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({trend_enabled: true, trend_emas: [7]})}).then(r => r.status)""")
    check("EMA 5 и 10: расчёт идёт, чип «тренд» виден, API принимает 5 и 10 и отвергает прочие периоды", chip5.count() == 1 and api_f["trend"]["enabled"] and api_f["trades"] <= len(base_t["trades"]) and api_bad == 422, str(api_f["trend"]))
    emas.nth(0).uncheck(); emas.nth(1).uncheck()
    check("без выбранных EMA запуск заблокирован", pg.get_by_role("button", name="Исправьте тейки").is_disabled() or pg.locator("button.run").is_disabled())
    emas.nth(3).check(); pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(2500)

    # --- депозит, доля на сделку, плечо, Шарп
    check("в статистике есть коэффициент Шарпа", pg.locator(".card-label", has_text="Коэф. Шарпа").count() == 1 and pg.locator(".card-label", has_text="Коэф. Шарпа").locator("xpath=following-sibling::div[1]").inner_text() != "")
    check("у депозита, доли и плеча есть «?»", all(field(pg, l).first.locator(".help").count() == 1 for l in ("Депозит", "Доля депозита на сделку", "Плечо")))
    base_t = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({deposit: 10000, trade_pct: 10, leverage: 1})}).then(r => r.json())""")
    lev_t = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({deposit: 10000, trade_pct: 10, leverage: 3})}).then(r => r.json())""")
    check("API: плечо ×3 утраивает объём и результат первой сделки", abs(lev_t["trades"][0]["notional"] / base_t["trades"][0]["notional"] - 3) < 1e-9 and abs(lev_t["trades"][0]["pnl_usd"] / base_t["trades"][0]["pnl_usd"] - 3) < 1e-9)
    num(pg, "Плечо").fill("4"); num(pg, "Депозит").fill("5000"); num(pg, "Доля депозита на сделку").fill("20")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    pg.locator("table.trades tbody tr").first.click(); pg.wait_for_timeout(1000)
    check("объём сделки в сводке = депозит × доля × плечо", "объём 4 000 $" in pg.locator(".sel-info").inner_text().replace("\xa0", " "), pg.locator(".sel-info").inner_text()[-120:])
    check("в карточке итога указан депозит", "5 000 $" in pg.locator(".card-sub").first.inner_text().replace("\xa0", " "), pg.locator(".card-sub").first.inner_text())
    pg.wait_for_timeout(900); pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(1200)
    check("депозит, доля и плечо сохраняются", [num(pg, l).input_value() for l in ("Депозит", "Доля депозита на сделку", "Плечо")] == ["5000", "20", "4"])
    num(pg, "Плечо").fill("1"); num(pg, "Депозит").fill("10000"); num(pg, "Доля депозита на сделку").fill("10")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(2500)

    # --- экспорт и импорт полного конфига
    import json as _json
    with pg.expect_download() as dl:
        pg.get_by_role("button", name="Скачать конфиг").click()
    path = dl.value.path()
    cfg = _json.loads(Path(path).read_text(encoding="utf-8"))
    check("скачан JSON с форматом и полными параметрами", cfg["format"] == "maverick-config" and cfg["params"]["symbol"] == "BTC/USDT:USDT"
          and {"tps", "top_tps", "deposit", "leverage", "compound", "trend_emas", "cool_metric", "liq_frac", "date_from"} <= set(cfg["params"]) and dl.value.suggested_filename.endswith(".json"), dl.value.suggested_filename)
    check("в файле текущие значения (депозит 10000, плечо 1)", cfg["params"]["deposit"] == 10000 and cfg["params"]["leverage"] == 1)
    cfg["params"].update(sl_pct=9, leverage=3, trend_enabled=True, trend_emas=[20, 100], top_days=2, tps=[{"pct": 2, "share": 30}, {"pct": 4, "share": 70}], be_after_tp1=True, bogus_field=1)
    cfg["params"]["symbol"] = "NOPE/USDT:USDT"
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill("{не json")
    pg.get_by_role("button", name="Применить и запустить").click()
    check("кривой JSON: понятная ошибка, ничего не изменилось", "Не удалось разобрать JSON" in pg.locator(".cfg-import .bad-text").inner_text() and num(pg, "Плечо").input_value() == "1")
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(cfg))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    toast_txt = " ".join(pg.locator(".toast").all_inner_texts())
    check("конфиг применён: поля обновились", num(pg, "Плечо").input_value() == "3" and num(pg, "Стоп-лосс").first.input_value() == "9"
          and pg.locator(".tp-row").count() >= 2 and [pg.locator(".ema-row input").nth(i).is_checked() for i in range(6)] == [False, False, True, False, True, False])
    check("уведомление: актив не найден, неизвестное поле пропущено", "NOPE/USDT:USDT" in toast_txt and "bogus_field" in toast_txt, toast_txt[:200])
    check("актив остался текущим, бэктест пересчитан", field(pg, "Актив").locator("select").input_value() == "BTC/USDT:USDT" and pg.locator("table.trades tbody tr").count() > 0)
    # вернуть исходные значения этого теста
    cfg["params"].update(sl_pct=2, leverage=1, trend_enabled=False, top_days=3, be_after_tp1=False, tps=[{"pct": 6, "share": 100}], symbol="BTC/USDT:USDT")
    del cfg["params"]["bogus_field"]
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(cfg))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3000)
    check("конфиг без ошибок возвращает значения", num(pg, "Плечо").input_value() == "1" and num(pg, "Стоп-лосс").first.input_value() == "2")

    # --- текущие метрики и автоподгрузка истории
    bar = pg.locator("[data-testid=metrics-bar]")
    check("видны текущие DG/DL/DS обоих ботов", bar.locator(".mb-src").count() == 2 and all(t in bar.inner_text() for t in ("DG", "DL", "DS", "Coinbase Maverick", "Binance Maverick")), bar.inner_text()[:160])
    api_l = pg.evaluate("() => fetch('/api/latest').then(r => r.json())")["sources"]
    bn = next(x for x in api_l if x["id"] == "binance")["report"]
    check("значения в панели совпадают с последним отчётом", f"{bn['dl']:.2f}" in bar.locator("[data-source=binance]").inner_text() and f"{bn['ds']:.2f}" in bar.locator("[data-source=binance]").inner_text())
    check("статус автообновления: при запуске уже обновлено, указан период", "история обновлена" in bar.inner_text() and "каждые 600 мин" in bar.inner_text(), bar.inner_text()[-120:])
    check("у блока есть «?»", bar.locator(".help").count() == 2)
    pg.locator(".toast-close").all()
    bar.get_by_role("button", name="Обновить сейчас").click()
    pg.wait_for_function("() => document.querySelector('[data-testid=metrics-bar] [data-source=binance]').innerText.includes('1.90')", timeout=15000)
    check("после «Обновить сейчас» подтянут новый отчёт: DL 1.90, DS 1.30, топ-коин", all(t in bar.locator("[data-source=binance]").inner_text() for t in ("1.90", "1.30", "TIA-USD")), bar.locator("[data-source=binance]").inner_text())
    pg.wait_for_selector(".toast-info:has-text('Подгружены новые сообщения'), .toast:has-text('Подгружены новые сообщения')", timeout=15000)
    check("уведомление о новых сообщениях с кнопкой «Пересчитать»", pg.get_by_role("button", name="Пересчитать").count() >= 1)
    pg.get_by_role("button", name="Пересчитать").first.click(); pg.wait_for_timeout(3000)
    check("после «Пересчитать» бэктест на месте", pg.locator("table.trades tbody tr").count() > 0)

    # --- индикация расчёта: запрос удерживаем, чтобы увидеть состояние «идёт расчёт»
    held = []
    pg.route("**/api/backtest", lambda r: held.append(r))
    pg.get_by_role("button", name="Запустить").click()
    pg.wait_for_timeout(1700)
    btn_txt = pg.locator("button.run").inner_text()
    check("во время расчёта: полоса сверху, плашка и спиннер на кнопке", pg.locator(".progress-bar.on").count() == 1 and pg.locator(".calc-badge").is_visible()
          and "Считаю" in btn_txt and pg.locator("button.run").is_disabled() and pg.locator(".app").get_attribute("aria-busy") == "true", btn_txt)
    check("видно, сколько секунд идёт расчёт", " с" in pg.locator(".calc-badge").inner_text(), pg.locator(".calc-badge").inner_text())
    check("результат приглушён, но на месте", pg.locator("table.trades tbody tr").count() > 0 and pg.evaluate("getComputedStyle(document.querySelector('main .center')).opacity") != "1")
    held[0].continue_()
    pg.wait_for_function("() => !document.querySelector('.calc-badge')", timeout=15000)
    pg.wait_for_timeout(500)
    check("после расчёта анимация исчезла, кнопка снова активна", pg.locator(".progress-bar.on").count() == 0 and not pg.locator("button.run").is_disabled()
          and pg.locator(".app").get_attribute("aria-busy") == "false" and pg.locator("button.run").inner_text() == "Запустить")
    pg.unroute("**/api/backtest")

    # --- пирамидинг, паузы, «стоп не ставить, пока метрики сильны»
    sec = pg.get_by_role("button", name="Пирамидинг и паузы")
    if "▸" in sec.inner_text():
        sec.click()
    check("секция «Пирамидинг и паузы» есть, пауза между сигналами с «?»", field(pg, "Пауза между сигналами").locator(".help").count() == 1)
    check("по умолчанию пирамидинг выключен, доборов нет", not field(pg, "пирамидинг (доборы в позицию)").locator("input").is_checked() and pg.locator(".tag-add").count() == 0
          and pg.locator(".card-label", has_text="Позиций / доборов").count() == 0)
    field(pg, "пирамидинг (доборы в позицию)").locator("input").check()
    check("у новых параметров есть «?»", all(field(pg, l).locator(".help").count() == 1 for l in ("Максимум доборов", "Размер добора", "Пауза между доборами"))
          and field(pg, "не ставить SL").locator(".help").count() == 1)
    num(pg, "Максимум доборов").fill("2"); num(pg, "Размер добора").fill("5")
    field(pg, "не ставить SL").locator("input").check()
    check("при «SL после остывания» показано предупреждение о неограниченном убытке", "не ограничен" in pg.locator("aside.params").inner_text())
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    check("в статистике появились позиции/доборы и причины пропусков", pg.locator(".card-label", has_text="Позиций / доборов").count() == 1
          and pg.locator("[data-testid=skipped-reasons] li").count() >= 1, pg.locator("[data-testid=skipped-reasons]").inner_text()[:120] if pg.locator("[data-testid=skipped-reasons]").count() else "нет блока")
    check("в таблице сделок доборы помечены", pg.locator(".tag-add").count() > 0)
    n_legs = pg.locator("table.trades tbody tr").count()
    check("«пирамидинг усредняет позу» выключена по умолчанию и имеет «?»", not field(pg, "пирамидинг усредняет позу").locator("input").is_checked()
          and field(pg, "пирамидинг усредняет позу").locator(".help").count() == 1)
    field(pg, "пирамидинг усредняет позу").locator("input").check()
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    n_pos = pg.locator("table.trades tbody tr").count()
    tags = pg.locator(".tag-add").all_inner_texts()
    check("с усреднением доборы живут внутри одной сделки: строк меньше, в таблице метки ×N", n_pos < n_legs and tags and all("×" in t for t in tags), f"ног {n_legs} -> позиций {n_pos}, метки {tags[:3]}")
    pg.locator("table.trades tbody tr", has=pg.locator(".tag-add")).first.click(); pg.wait_for_timeout(1500)
    check("в сводке усреднённой сделки видна средняя цена входа", "средняя из" in pg.locator(".sel-info").inner_text(), pg.locator(".sel-info").inner_text()[:140])
    api_avg = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({pyramid_enabled: true, pyramid_avg: true, pyramid_max: 2, pyramid_pct: 5, trade_pct: 10, compound: false, deposit: 10000, leverage: 1})}).then(r => r.json())""")
    ta = next(t for t in api_avg["trades"] if t["adds_n"] > 0)
    check("API: у усреднённой сделки одна запись, средняя между входами, размер = вход + доборы", ta["avg"] and len(ta["adds"]) == ta["adds_n"] + 1
          and min(a["price"] for a in ta["adds"]) <= ta["entry"] <= max(a["price"] for a in ta["adds"]) and abs(ta["notional"] - 10000 * (10 + 5 * ta["adds_n"]) / 100) < 1e-6)
    field(pg, "пирамидинг усредняет позу").locator("input").uncheck()
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    check("выключили усреднение — снова отдельные ноги", pg.locator("table.trades tbody tr").count() == n_legs)
    check("поле «Движение от последнего входа» есть, с «?», по умолчанию 0; выбор направления появляется при значении > 0", field(pg, "Движение от последнего входа").locator(".help").count() == 1
          and num(pg, "Движение от последнего входа").input_value() == "0" and field(pg, "Куда должна уйти цена").count() == 0)
    num(pg, "Движение от последнего входа").fill("50")
    check("при ненулевом движении видно направление с «?»", field(pg, "Куда должна уйти цена").locator(".help").count() == 1)
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    check("недостижимое движение: доборов нет, причина пропуска названа", pg.locator(".tag-add").count() == 0 and "мало движения от последнего входа" in pg.locator("[data-testid=skipped-reasons]").inner_text())
    num(pg, "Движение от последнего входа").fill("0")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    check("движение 0 — доборы снова есть", pg.locator("table.trades tbody tr").count() == n_legs)
    api_p = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({pyramid_enabled: true, pyramid_max: 2, pyramid_pct: 5, trade_pct: 10, compound: false, deposit: 10000, leverage: 1})}).then(r => r.json())""")
    legs = api_p["trades"]
    first_leg = next(t for t in legs if t["leg"] == 1)
    one_add = next(t for t in legs if t["leg"] == 2 and t["group"] == first_leg["group"]) if any(t["leg"] == 2 and t["group"] == first_leg["group"] for t in legs) else next(t for t in legs if t["leg"] == 2)
    check("API: добор берёт 5% депозита, вход — 10%; число доборов ограничено", abs(first_leg["notional"] - 1000) < 1e-6 and abs(one_add["notional"] - 500) < 1e-6
          and max(t["leg"] for t in legs) <= 3 and api_p["stats"]["total"]["adds"] > 0)
    gap = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({signal_gap_h: 24, pyramid_gap_h: 24, pyramid_enabled: true})}).then(r => r.json())""")
    check("API: паузы дают причины пропуска", "пауза между сигналами" in gap["skipped_reasons"] or "пауза между доборами" in gap["skipped_reasons"], str(gap["skipped_reasons"]))
    hold_api = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({sl_hold_strong: true})}).then(r => r.json())""")
    sl_fills = [f for t in hold_api["trades"] for f in t["fills"] if f["label"] == "SL"]
    check("API: при «не ставить SL…» исполнения по SL происходят только вне зоны входа (флаг strong = false)", sl_fills and all(f["metrics"]["strong"] is False for f in sl_fills), f"SL {len(sl_fills)}, strong: {sum(1 for f in sl_fills if f['metrics']['strong'])}")
    mk_api = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({sl_market: true})}).then(r => r.json())""")
    mk_sl = [f for t in mk_api["trades"] for f in t["fills"] if f["label"] == "SL"]
    check("API: «стоп-лосс по маркету»: выходы по SL только на отчёте с метриками ниже порогов, у сделок отметка sl_market, для бота есть hold_now",
          all(f["metrics"]["strong"] is False for f in mk_sl) and mk_api["hold_now"] is not None and all(t.get("sl_market") for t in mk_api["trades"]) and len(mk_api["trades"]) > 0, f"SL {len(mk_sl)}, сильных среди них {sum(1 for f in mk_sl if f['metrics']['strong'] is not False)}, без sl_market {sum(1 for t in mk_api['trades'] if not t.get('sl_market'))}, из {len(mk_api['trades'])}")
    sm_box = pg.get_by_test_id("sl-market")
    check("в параметрах есть «стоп-лосс по маркету» с подсказкой «?», по умолчанию выключен", sm_box.count() == 1 and sm_box.locator(".help").count() == 1 and not sm_box.locator("input").is_checked())
    sm_box.locator("input").click(); pg.wait_for_timeout(300)
    check("при включении появляется предупреждение про убыток между отчётами", "между отчётами" in pg.locator(".src-info.warn-text").last.inner_text())
    sm_box.locator("input").click(); pg.wait_for_timeout(300)
    # конфиг: новые поля уходят в файл; старый файл без них ВЫКЛЮЧАЕТ возможности
    with pg.expect_download() as dl2:
        pg.get_by_role("button", name="Скачать конфиг").click()
    cfg2 = _json.loads(Path(dl2.value.path()).read_text(encoding="utf-8"))
    check("в скачанном конфиге есть новые поля", cfg2["params"]["pyramid_enabled"] is True and cfg2["params"]["pyramid_max"] == 2 and cfg2["params"]["sl_hold_strong"] is True and cfg2["params"]["sl_market"] is False)
    for k in ("pyramid_enabled", "pyramid_avg", "pyramid_max", "pyramid_pct", "pyramid_gap_h", "signal_gap_h", "sl_hold_strong", "sl_market"):
        cfg2["params"].pop(k)
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(cfg2))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    sec = pg.get_by_role("button", name="Пирамидинг и паузы")
    if "▸" in sec.inner_text():
        sec.click()
    check("старый конфиг без новых полей: пирамидинг и SL-режим выключены, пауза 0", not field(pg, "пирамидинг (доборы в позицию)").locator("input").is_checked()
          and not field(pg, "не ставить SL").locator("input").is_checked() and num(pg, "Пауза между сигналами").input_value() == "0" and pg.locator(".tag-add").count() == 0)

    # --- Deep Global: пороги входа (по умолчанию выключены), «?», влияние на результат, конфиг и обратная совместимость
    check("Deep Global: поля порогов лонга/шорта есть, пустые по умолчанию, с «?»", all(field(pg, l).locator(".help").count() == 1 and field(pg, l).locator("input").input_value() == "" for l in ("Global ≥", "Global ≤")))
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    n_dg0 = pg.locator("table.trades tbody tr").count()
    num(pg, "Global ≥").fill("5"); num(pg, "Global ≤").fill("-5")                      # в демо-отчётах DG = 1.0: ни лонг, ни шорт не пройдут
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    check("жёсткие пороги Global отсекают все входы", pg.locator("table.trades tbody tr").count() == 0 and n_dg0 > 0, f"было {n_dg0}")
    num(pg, "Global ≥").fill("0.5"); num(pg, "Global ≤").fill("1.5")                    # DG = 1.0 проходит оба условия — результат как без порогов
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    check("мягкие пороги Global не меняют результат", pg.locator("table.trades tbody tr").count() == n_dg0)
    with pg.expect_download() as dl3:
        pg.get_by_role("button", name="Скачать конфиг").click()
    cfg3 = _json.loads(Path(dl3.value.path()).read_text(encoding="utf-8"))
    check("в скачанном конфиге есть пороги Global", cfg3["params"]["global_min"] == 0.5 and cfg3["params"]["short_global_max"] == 1.5)
    cfg3["params"].pop("global_min"); cfg3["params"].pop("short_global_max")
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(cfg3))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    check("старый конфиг без Global: пороги выключены, результат прежний", num(pg, "Global ≥").input_value() == "" and num(pg, "Global ≤").input_value() == "" and pg.locator("table.trades tbody tr").count() == n_dg0)
    api_dg = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({only: 'global'})}).then(r => r.status)""")
    check("API: режим «только Global» без порогов — ошибка валидации", api_dg == 422, str(api_dg))

    # --- экспорт сделок в CSV
    n_rows = pg.locator("table.trades tbody tr").count()
    check("у экспорта CSV есть «?»", pg.locator(".table-bar .help").count() == 1)
    with pg.expect_download() as dl_csv:
        pg.get_by_test_id("export-csv").click()
    csv_dl = dl_csv.value
    raw = Path(csv_dl.path()).read_bytes().decode("utf-8")
    lines = [l for l in raw.split("\r\n") if l]
    check("CSV: UTF-8 с BOM, шапка и строка на каждую сделку таблицы", raw.startswith("\ufeff") and lines[0].lstrip("\ufeff").startswith("n,side,leg,group,signal_utc") and len(lines) - 1 == n_rows and csv_dl.suggested_filename.endswith(".csv"), f"{len(lines) - 1} строк, таблица {n_rows}")
    cols = next(csv.reader([lines[1]]))
    check("CSV: сторона, цена, причина и метрики заполнены", cols[1] in ("long", "short") and float(cols[7]) > 0 and cols[9] in ("TP", "SL", "BE", "REV", "OPEN") and cols[17] != "" and cols[18] != "" and "@" in cols[20], lines[1][:140])

    # --- фандинг
    tot_before = pg.locator(".card", has_text="Итого").first.inner_text()
    check("фандинг по умолчанию выключен: карточки нет, период и режим скрыты", pg.locator(".card", has_text="Фандинг").count() == 0 and pg.get_by_test_id("funding-period").count() == 0 and field(pg, "Фандинг, % годовых").locator(".help").count() == 1)
    num(pg, "Фандинг, % годовых").fill("60")
    check("при ненулевой ставке появляются период списания и режим (с «?»)", pg.get_by_test_id("funding-period").is_visible() and pg.get_by_test_id("funding-mode").is_visible() and field(pg, "Период списания").locator(".help").count() == 1)
    pg.get_by_test_id("funding-period").select_option("1")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    check("с фандингом: карточка «Фандинг» в итогах, в таблице сделок колонка «фандинг $», итог изменился", pg.locator(".card", has_text="Фандинг").count() == 1 and any("фандинг" in h for h in pg.locator("table.trades thead th").all_inner_texts()) and pg.locator(".card", has_text="Итого").first.inner_text() != tot_before, pg.locator(".card", has_text="Фандинг").first.inner_text().replace("\n", " | ") if pg.locator(".card", has_text="Фандинг").count() else "")
    num(pg, "Фандинг, % годовых").fill("0")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    check("ставка 0: фандинг не учитывается, итог вернулся к прежнему", pg.locator(".card", has_text="Фандинг").count() == 0 and pg.locator(".card", has_text="Итого").first.inner_text() == tot_before)

    # --- вход лимиткой
    check("вход лимиткой по умолчанию выключен: направление и срок скрыты, у поля есть «?»", pg.get_by_test_id("limit-dir").count() == 0 and field(pg, "Вход лимиткой").locator(".help").count() == 1)
    num(pg, "Вход лимиткой").fill("0.3")
    check("при ненулевом проценте появляются «куда ставить» и срок жизни ордера (с «?»)", pg.get_by_test_id("limit-dir").is_visible() and field(pg, "Ордер живёт").locator(".help").count() == 1 and field(pg, "Куда ставить").locator(".help").count() == 1)
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    limit_marks = pg.locator("table.trades td", has_text="⏱").count()
    check("с лимиткой: у части сделок цена входа помечена ⏱ (лимитка исполнена позже сигнала), итог изменился", limit_marks >= 1 and pg.locator(".card", has_text="Итого").first.inner_text() != tot_before, f"помеченных входов: {limit_marks}")
    pg.get_by_test_id("limit-dir").select_option("breakout")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    check("режим «по ходу» тоже считается (сделки на месте)", pg.locator("table.trades tbody tr").count() >= 1)
    la = pg.get_by_test_id("limit-adds")
    check("«доборы пирамидинга тоже лимиткой»: есть при включённом входе лимиткой, выключено по умолчанию, с «?»", la.count() == 1 and not la.is_checked() and field(pg, "доборы пирамидинга тоже лимиткой").locator(".help").count() == 1)
    adds_api = pg.evaluate("""() => { const body = (adds) => JSON.stringify({pyramid_enabled: true, pyramid_max: 3, pyramid_pct: 5, trade_pct: 10, entry_limit_pct: 0.3, entry_limit_dir: 'breakout', entry_limit_ttl_h: 2, entry_limit_adds: adds});
        const go = (adds) => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: body(adds)}).then(r => r.json());
        return Promise.all([go(false), go(true)]).then(([m, l]) => ({
            market_limit_adds: m.trades.filter(t => t.pyramid && t.limit).length, market_adds: m.trades.filter(t => t.pyramid).length,
            limit_adds: l.trades.filter(t => t.pyramid), warn: l.warnings.filter(w => w.includes('Доборы лимиткой')).length})); }""")
    check("API: доборы по рынку — без лимитки; с entry_limit_adds доборы — ноги с limit.add, исполненные не раньше сигнала (и без предупреждения о бесполезной опции)",
          adds_api["market_adds"] > 0 and adds_api["market_limit_adds"] == 0 and len(adds_api["limit_adds"]) > 0 and all(t["limit"]["add"] is True and t["entry_ts"] >= t["signal_ts"] for t in adds_api["limit_adds"]) and adds_api["warn"] == 0, str(len(adds_api["limit_adds"])))
    la.check()
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    check("с включённой опцией расчёт идёт, сделки на месте", pg.locator("table.trades tbody tr").count() >= 1)
    la.uncheck()
    num(pg, "Вход лимиткой").fill("0")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    check("процент 0: вход по рынку, итог вернулся к прежнему", pg.locator("table.trades td", has_text="⏱").count() == 0 and pg.locator(".card", has_text="Итого").first.inner_text() == tot_before)

    # --- Монте-Карло
    while pg.locator(".toast-close").count():           # уведомления перекрывают правую колонку — закрываем, как это сделал бы пользователь
        pg.locator(".toast-close").first.click(); pg.wait_for_timeout(150)
    mcp = pg.get_by_test_id("mc-panel")
    check("Монте-Карло: у раздела и параметров есть «?»", mcp.locator(".help").count() == 3 and mcp.get_by_test_id("mc-table").count() == 0)
    mcp.get_by_role("button", name="Рассчитать").click(); mcp.get_by_test_id("mc-table").wait_for(timeout=30000)
    check("Монте-Карло: веер, таблица итога/просадки и вероятности", mcp.get_by_test_id("mc-fan").count() == 1 and mcp.locator("tbody tr").count() == 3 and "Вероятность убытка" in mcp.inner_text() and "Это не прогноз" in mcp.inner_text(), mcp.inner_text()[:200])
    mcp.locator("select").nth(1).select_option("bootstrap")
    mcp.get_by_role("button", name="Рассчитать").click(); pg.wait_for_timeout(2500)
    check("Монте-Карло: режим «выборка с возвращением»", "выборка с возвращением" in mcp.get_by_test_id("mc-panel").inner_text() if False else "выборка с возвращением" in mcp.inner_text().split("Вероятность убытка")[-1])
    pg.get_by_role("button", name="Запустить").first.click(); pg.wait_for_timeout(3000)
    check("после пересчёта бэктеста результат Монте-Карло сброшен", pg.get_by_test_id("mc-panel").get_by_test_id("mc-table").count() == 0)
    wfp = pg.get_by_test_id("wf-panel")
    check("walk-forward: у раздела и параметров есть «?»", wfp.locator(".help").count() >= 4)
    wfp.get_by_label("Значения параметра 1").fill("1.0, 1.4, 1.8")
    wfp.get_by_role("button", name="Проверить").click(); pg.wait_for_timeout(1500)
    wfp.locator("[data-testid=wf-verdict], .bad-text").first.wait_for(timeout=60000)
    check("walk-forward отвечает: либо вердикт с таблицей окон, либо понятная причина (мало истории)", wfp.get_by_test_id("wf-folds").count() == 1 or "не хватает" in wfp.inner_text() or wfp.locator(".bad-text").count() == 1)

    # --- сохранённые прогоны
    rp = pg.get_by_test_id("runs-panel")
    check("прогоны: пусто, у раздела есть «?»", "Пока ничего не сохранено" in rp.inner_text() and rp.locator(".help").count() == 1 and rp.get_by_role("button", name="Сохранить").is_disabled())
    sl_saved = num(pg, "Стоп-лосс").first.input_value()
    rp.get_by_label("Название прогона").fill("Тест Ж"); rp.get_by_role("button", name="Сохранить").click()
    rp.locator("li[data-run='Тест Ж']").wait_for(timeout=10000)
    check("прогон сохранён: имя, сделки, Шарп, просадка", all(w in rp.locator("li").first.inner_text() for w in ("Тест Ж", "сделок", "Шарп", "просадка")), rp.locator("li").first.inner_text())
    num(pg, "Стоп-лосс").first.fill("9")
    pg.get_by_role("button", name="Запустить").first.click(); pg.wait_for_timeout(3000)
    rp.get_by_role("button", name="Загрузить").click(); pg.wait_for_timeout(3500)
    check("загрузка прогона вернула параметры и пересчитала результат", num(pg, "Стоп-лосс").first.input_value() == sl_saved and pg.locator("table.trades tbody tr").count() == n_rows, f"SL {sl_saved}")
    rp = pg.get_by_test_id("runs-panel")
    rp.get_by_label("Название прогона").fill("тест ж"); rp.get_by_role("button", name="Сохранить").click(); pg.wait_for_timeout(1500)
    check("то же имя без учёта регистра перезаписывает прогон", pg.get_by_test_id("runs-panel").locator("li").count() == 1 and pg.get_by_test_id("runs-panel").locator("li b").inner_text() == "тест ж")
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_test_id("runs-panel").get_by_role("button", name="Удалить тест ж").click(); pg.wait_for_timeout(1500)
    check("прогон удалён", "Пока ничего не сохранено" in pg.get_by_test_id("runs-panel").inner_text())
    rp.get_by_label("Название прогона").fill("Для второго пользователя"); rp.get_by_role("button", name="Сохранить").click(); pg.wait_for_timeout(1500)

    # --- плечо доборов, моделирование ликвидации и реальная просадка
    check("карточка «Реальная просадка» есть, с «?», и не меньше обычной", pg.locator(".card-label", has_text="Реальная просадка").locator(".help").count() == 1)
    dd_closed = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({leverage: 5, trade_pct: 25})}).then(r => r.json()).then(j => [j.stats.total.max_dd_usd, j.stats.total.max_dd_real_usd, j.stats.total.max_dd_real_pct])""")
    check("API: реальная просадка (по рынку) не меньше просадки по закрытым и в пределах 0–100%", dd_closed[1] >= dd_closed[0] - 1e-6 and 0 < dd_closed[2] <= 100, str(dd_closed))
    field(pg, "пирамидинг (доборы в позицию)").locator("input").check()
    check("поля «Моделировать ликвидацию» и «Плечо доборов» есть, с «?», по умолчанию выключены/пусты", field(pg, "моделировать ликвидацию").locator(".help").count() == 1
          and not field(pg, "моделировать ликвидацию").locator("input").is_checked() and field(pg, "Плечо доборов").locator(".help").count() == 1 and num(pg, "Плечо доборов").input_value() == "")
    check("поддерживающая маржа появляется только при включённой ликвидации", field(pg, "Поддерживающая маржа").count() == 0)
    num(pg, "Плечо").first.fill("30"); num(pg, "Стоп-лосс").first.fill("20")
    field(pg, "моделировать ликвидацию").locator("input").check()
    check("у поддерживающей маржи есть «?»", field(pg, "Поддерживающая маржа").locator(".help").count() == 1)
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    liq_n = pg.locator("table.trades tbody tr .tag-LIQ").count()
    check("плечо 30× со стопом 20% и ликвидацией: в таблице сделки с причиной LIQ", liq_n > 0, f"LIQ: {liq_n}")
    check("в карточке сделок видно число ликвидаций", "ликвид." in pg.locator(".card", has_text="Сделок").first.inner_text())
    liq_api = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({leverage: 30, sl_pct: 20, liquidation_sim: true})}).then(r => r.json()).then(j => j.trades.filter(t => t.reason === 'LIQ').map(t => [t.pnl_pct, t.pnl_usd, t.margin]))""")
    check("API: ликвидация съедает всю маржу ноги (−100%/плечо от объёма) плюс комиссия 2 × 0.05% объёма", liq_api and all(abs(p + 100 / 30 + 0.1) < 1e-6 and abs(u + m * 1.03) < 1e-6 * m for p, u, m in liq_api), str(liq_api[:2]))
    field(pg, "моделировать ликвидацию").locator("input").uncheck()
    num(pg, "Плечо").first.fill("1"); num(pg, "Стоп-лосс").first.fill("2")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    check("выключили ликвидацию — LIQ пропали", pg.locator("table.trades tbody tr .tag-LIQ").count() == 0)
    # старый конфиг без этих полей: ликвидация выключена, плечо доборов пусто
    with pg.expect_download() as dl4:
        pg.get_by_role("button", name="Скачать конфиг").click()
    cfg4 = _json.loads(Path(dl4.value.path()).read_text(encoding="utf-8"))
    check("в скачанном конфиге есть новые поля", cfg4["params"]["liquidation_sim"] is False and cfg4["params"]["pyramid_leverage"] is None and "maint_margin_pct" in cfg4["params"])
    cfg4["params"]["liquidation_sim"] = True
    for k in ("liquidation_sim", "pyramid_leverage", "maint_margin_pct"):
        cfg4["params"].pop(k)
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(cfg4))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    check("старый конфиг без ликвидации и плеча доборов: всё выключено", not field(pg, "моделировать ликвидацию").locator("input").is_checked() and pg.locator("table.trades tbody tr .tag-LIQ").count() == 0)
    with pg.expect_download() as dl5:
        pg.get_by_role("button", name="Скачать конфиг").click()
    cfg5 = _json.loads(Path(dl5.value.path()).read_text(encoding="utf-8"))
    check("после загрузки старого конфига в экспорте: ликвидация выключена, плечо доборов не задано", cfg5["params"]["liquidation_sim"] is False and cfg5["params"]["pyramid_leverage"] is None)

    # --- «ждёт подтверждения»: серия подтверждена, а вход держит фильтр
    api_pend = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({cool_drop: 5, cool_metric: 'scalp'})}).then(r => r.json()).then(j => ({pending: j.pending.length, now: j.ready_now, trades: j.trades.length, first: j.pending[0]}))""")
    check("API: при недостижимом откате серии висят в ожидании, строки объясняют чего не хватает", api_pend["pending"] > 0 and api_pend["trades"] < 5 and "откат" in api_pend["first"]["lines"][0] and api_pend["first"]["waiting"] == ["cool"], str(api_pend["first"])[:160])
    cfg5["params"]["cool_drop"] = 5.0
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(cfg5))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    check("переключатель «ждут подтверждения» есть, с «?», включён по умолчанию", pg.locator(".chart-bar label", has_text="ждут подтверждения").locator(".help").count() == 1
          and pg.locator(".chart-bar label", has_text="ждут подтверждения").locator("input").is_checked())
    banner = pg.get_by_test_id("ready-now").count()
    check("баннер «ждёт подтверждения» показан ровно тогда, когда по последнему отчёту что-то ждёт", banner == (1 if api_pend["now"] else 0), f"баннер {banner}, ready_now {len(api_pend['now'])}")
    if api_pend["now"]:
        check("в баннере перечислены условия", "откат" in pg.get_by_test_id("ready-now").inner_text() and "ждёт подтверждения" in pg.get_by_test_id("ready-now").inner_text())
    cfg5["params"]["cool_drop"] = None
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(cfg5))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    check("без фильтров баннера нет", pg.get_by_test_id("ready-now").count() == 0)

    # --- «торговать только в будни» и разбивка исходов по будням/выходным
    split_tbl = pg.get_by_test_id("weekday-split")
    check("таблица «Будни и выходные» есть, с «?», строка тейков/стопов/открыто", split_tbl.count() == 1 and pg.locator("h3", has_text="Будни и выходные").locator(".help").count() == 1
          and all(w in split_tbl.inner_text() for w in ("Тейки", "Стопы", "Winrate", "Входов")), split_tbl.inner_text()[:120] if split_tbl.count() else "нет")
    ts_box = pg.get_by_test_id("time-stats")
    n_trades_tbl = pg.locator("table.trades tbody tr").count()
    days_n = [int(x) for x in ts_box.get_by_test_id("stats-days").locator("tbody tr td:nth-child(2)").all_inner_texts()]
    sess_n = [int(x) for x in ts_box.get_by_test_id("stats-sessions").locator("tbody tr td:nth-child(2)").all_inner_texts()]
    check("статистика по дням: 7 строк, сумма = число сделок; по сессиям: 4 строки, сумма = число сделок; у раздела есть «?»",
          len(days_n) == 7 and len(sess_n) == 4 and sum(days_n) == n_trades_tbl == sum(sess_n) and ts_box.locator("h3 .help").count() == 1, f"{days_n} {sess_n} таблица {n_trades_tbl}")
    first_day_in = ts_box.get_by_test_id("stats-days").locator("tbody").inner_text()
    ts_box.get_by_role("button", name="по выходу").click()
    days_out = [int(x) for x in ts_box.get_by_test_id("stats-days").locator("tbody tr td:nth-child(2)").all_inner_texts()]
    check("переключатель «по выходу» пересчитывает таблицы (сумма та же, распределение другое или то же)", sum(days_out) == n_trades_tbl and "Пн" in first_day_in and "Азия" in ts_box.get_by_test_id("stats-sessions").inner_text())
    ts_box.get_by_role("button", name="по входу").click()
    hs_box = pg.get_by_test_id("hold-stats")
    hold_n = [int(x) for x in hs_box.get_by_test_id("hold-buckets").locator("tbody tr td:nth-child(3)").all_inner_texts()]
    check("срок удержания: 7 групп, сумма = число закрытых сделок, есть медиана/p90, корреляция и «?»", len(hold_n) == 7 and sum(hold_n) > 0 and sum(hold_n) <= n_trades_tbl
          and hs_box.locator("h3 .help").count() == 1 and "p90" in hs_box.inner_text() and "Корреляция срока и результата" in hs_box.inner_text() and "Плюсовые" in hs_box.inner_text(), f"{hold_n} из {n_trades_tbl}")
    hold_api = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({})}).then(r => r.json()).then(j => ({sum: j.hold_stats.buckets.reduce((a, b) => a + b.trades, 0), open: j.hold_stats.open, total: j.stats.total.trades, med: j.hold_stats.summary.all.median, corr: j.hold_stats.summary.corr}))""")
    check("API: закрытые + открытые = все сделки, медиана срока положительна", hold_api["sum"] + hold_api["open"] == hold_api["total"] and hold_api["med"] > 0, str(hold_api))
    base_split = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({})}).then(r => r.json()).then(j => [j.stats.total.trades, j.weekday_split.weekday.trades, j.weekday_split.weekend.trades, j.weekday_split.entered.weekend])""")
    check("API: сделки делятся на будни и выходные без потерь, выходные в демо-данных есть", base_split[0] == base_split[1] + base_split[2] and base_split[2] > 0 and base_split[3] > 0, str(base_split))
    no_entry_f, close_f = field(pg, "не открывать позиции по сигналам в выходные"), field(pg, "закрывать позиции перед выходными")
    check("две опции выходных выключены по умолчанию, у каждой «?», поле сдвига закрытия скрыто, прежней галочки «только будни» нет",
          not no_entry_f.locator("input").is_checked() and not close_f.locator("input").is_checked() and no_entry_f.locator(".help").count() == 1 and close_f.locator(".help").count() == 1
          and field(pg, "Закрытие недели раньше на").count() == 0 and field(pg, "торговать только в будни").count() == 0)
    no_entry_f.locator("input").check()
    check("при включении одной из опций появляется «Закрытие недели раньше на» с «?», вторая опция остаётся выключенной", field(pg, "Закрытие недели раньше на").locator(".help").count() == 1 and not close_f.locator("input").is_checked())
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    only_entry = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({weekend_no_entry: true, weekend_close: false})}).then(r => r.json()).then(j => ({
        bad_entries: j.trades.filter(t => { const d = new Date(t.entry_ts); const dow = d.getUTCDay(); const h = d.getUTCHours(); return dow === 0 || dow === 6 || (dow === 5 && h >= 22); }).length,
        wknd: j.stats.total.wknd, skipped: j.skipped_reasons, total: j.stats.total.trades, params: [j.params.weekend_no_entry, j.params.weekend_close]}))""")
    check("API: только «не открывать по выходным» — входов в выходные нет, но пятничных закрытий (WKND) тоже нет", only_entry["bad_entries"] == 0 and only_entry["total"] > 0 and only_entry["wknd"] == 0 and only_entry["skipped"].get("выходные: вне торгового окна", 0) > 0 and only_entry["params"] == [True, False], str(only_entry))
    only_close = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({weekend_no_entry: false, weekend_close: true})}).then(r => r.json()).then(j => ({
        wknd: j.trades.filter(t => t.reason === 'WKND').map(t => { const d = new Date(t.exit_ts); return [d.getUTCDay(), d.getUTCHours(), d.getUTCMinutes()]; }),
        skipped: j.skipped_reasons, stat: j.stats.total.wknd}))""")
    check("API: только «закрывать перед выходными» — закрытия WKND по пятницам в 21:00/22:00 UTC, сигналы выходных не пропускаются",
          only_close["wknd"] and all(d == 5 and h in (21, 22) and m == 0 for d, h, m in only_close["wknd"]) and only_close["stat"] == len(only_close["wknd"]) and only_close["skipped"].get("выходные: вне торгового окна", 0) == 0, str(only_close["wknd"][:3]))
    close_f.locator("input").check()
    check("обе опции включены (как прежняя галочка «только будни»)", no_entry_f.locator("input").is_checked() and close_f.locator("input").is_checked())
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    wk_api = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({weekdays_only: true})}).then(r => r.json()).then(j => ({
        bad_entries: j.trades.filter(t => { const d = new Date(t.entry_ts); const dow = d.getUTCDay(); const h = d.getUTCHours(); return dow === 0 || dow === 6 || (dow === 5 && h >= 22); }).length,
        wknd: j.trades.filter(t => t.reason === 'WKND').map(t => { const d = new Date(t.exit_ts); return [d.getUTCDay(), d.getUTCHours(), d.getUTCMinutes()]; }),
        reasons: j.skipped_reasons, weekend_exits: j.weekday_split.weekend.trades, total: j.stats.total.trades, wknd_stat: j.stats.total.wknd,
        open_weekend: j.trades.filter(t => { const d = new Date(t.exit_ts); return d.getUTCDay() === 6 || d.getUTCDay() === 0; }).length}))""")
    check("API: ни одного входа в субботу/воскресенье/пятницу после закрытия", wk_api["bad_entries"] == 0 and wk_api["total"] > 0, str(wk_api["bad_entries"]))
    check("API: закрытия WKND — по пятницам ровно в 21:00 или 22:00 UTC", wk_api["wknd"] and all(d == 5 and h in (21, 22) and m == 0 for d, h, m in wk_api["wknd"]) and wk_api["wknd_stat"] == len(wk_api["wknd"]), str(wk_api["wknd"][:3]))
    check("API: выходных выходов нет, пропуски по выходным названы", wk_api["weekend_exits"] == 0 and wk_api["open_weekend"] == 0 and wk_api["reasons"].get("выходные: вне торгового окна", 0) > 0, str(wk_api["reasons"]))
    check("в таблице сделок есть закрытия WKND, в карточке «пятница N»", pg.locator("table.trades tbody tr .tag-WKND").count() > 0 and "пятница" in pg.locator(".card", has_text="Сделок").first.inner_text())
    with pg.expect_download() as dl6:
        pg.get_by_role("button", name="Скачать конфиг").click()
    cfg6 = _json.loads(Path(dl6.value.path()).read_text(encoding="utf-8"))
    check("в скачанном конфиге обе опции выходных и поля выхода по DS (по умолчанию пусты)", cfg6["params"]["weekend_no_entry"] is True and cfg6["params"]["weekend_close"] is True and "friday_close_before_min" in cfg6["params"]
          and cfg6["params"]["exit_long_ds"] is None and cfg6["params"]["exit_short_ds"] is None)
    old_cfg = _json.loads(_json.dumps(cfg6))
    for k in ("weekdays_only", "weekend_no_entry", "weekend_close", "friday_close_before_min", "exit_long_ds", "exit_short_ds"):
        old_cfg["params"].pop(k)
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(old_cfg))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    check("старый конфиг без этих полей: обе опции выходных выключены", not field(pg, "не открывать позиции по сигналам в выходные").locator("input").is_checked() and not field(pg, "закрывать позиции перед выходными").locator("input").is_checked() and pg.locator("table.trades tbody tr .tag-WKND").count() == 0)
    legacy_cfg = _json.loads(_json.dumps(old_cfg))
    legacy_cfg["params"]["weekdays_only"] = True                                                           # конфиг со старой общей галочкой
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(legacy_cfg))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    check("конфиг со старой галочкой «только будни»: включаются обе опции, закрытия WKND на месте", field(pg, "не открывать позиции по сигналам в выходные").locator("input").is_checked() and field(pg, "закрывать позиции перед выходными").locator("input").is_checked() and pg.locator("table.trades tbody tr .tag-WKND").count() > 0)
    # закрытие по DS: пороги выхода отдельно для лонга и шорта (пусто = выключено)
    ds_l, ds_s = field(pg, "Закрыть лонг при Scalp ≤"), field(pg, "Закрыть шорт при Scalp ≥")
    check("поля выхода по DS пусты (выкл), у каждого «?»; сделок с меткой DS нет", ds_l.locator("input").input_value() == "" and ds_s.locator("input").input_value() == "" and ds_l.locator(".help").count() == 1 and ds_s.locator(".help").count() == 1
          and pg.locator("table.trades tbody tr .tag-DS").count() == 0)
    ds_l.locator("input").fill("10"); ds_s.locator("input").fill("0")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    ds_api = pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({exit_long_ds: 10, exit_short_ds: 0})}).then(r => r.json()).then(j => ({
        n: j.stats.total.ds, labelled: j.trades.filter(t => t.reason === 'DS').length, last: j.trades.filter(t => t.reason === 'DS').map(t => t.fills[t.fills.length - 1].label), warn: j.warnings}))""")
    check("закрытие по DS: в таблице сделок метка DS, в API счётчик совпадает, есть предупреждение о пересечении порогов", pg.locator("table.trades tbody tr .tag-DS").count() > 0 and ds_api["n"] > 0 and ds_api["n"] == ds_api["labelled"]
          and all(x == "DS" for x in ds_api["last"]) and any("Выход лонга по DS" in w for w in ds_api["warn"]), str(ds_api["n"]))
    ds_l.locator("input").fill(""); ds_s.locator("input").fill("")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    check("очистка полей выключает закрытие по DS", pg.locator("table.trades tbody tr .tag-DS").count() == 0)
    # диапазон DS для входа и «экстремум» для выхода (зеркальные поля: верхняя граница лонга, нижняя граница шорта, закрытие при экстремуме)
    cap_l, floor_s = field(pg, "Scalp ≤ (верхняя граница)"), field(pg, "Scalp ≥ (нижняя граница)")
    ex_hi, ex_lo = field(pg, "Закрыть лонг при Scalp ≥"), field(pg, "Закрыть шорт при Scalp ≤")
    check("диапазон DS и экстремум: четыре поля пусты (выкл), у каждого «?»", all(f.locator("input").input_value() == "" and f.locator(".help").count() == 1 for f in (cap_l, floor_s, ex_hi, ex_lo)))
    smin = cfg6["params"]["scalp_min"]
    rng = lambda body: pg.evaluate("""(b) => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify(b)}).then(async r => ({status: r.status, j: await r.json()})).then(({status, j}) => ({status, detail: j.detail ?? null,
        n: (j.trades || []).length, longs: (j.trades || []).filter(t => t.side === 'long').length, ds: (j.trades || []).filter(t => t.reason === 'DS').length, warn: j.warnings || [], params: j.params || null}))""", body)
    r_base, r_cap = rng({}), rng({"long_scalp_max": smin})
    check("API: верхняя граница входа лонга сужает диапазон до одной точки — лонговых входов меньше, остальное считается", r_base["status"] == r_cap["status"] == 200 and r_base["longs"] > 0 and r_cap["longs"] < r_base["longs"] and r_cap["params"]["long_scalp_max"] == smin, f"{r_base['longs']} -> {r_cap['longs']}")
    r_ex = rng({"exit_long_ds_max": smin})
    check("API: закрытие лонга при экстремуме (DS ≥ порога) даёт сделки с меткой DS и предупреждение о входе выше порога", r_ex["status"] == 200 and r_ex["ds"] > 0 and any("Выход лонга по DS ≥" in w for w in r_ex["warn"]), str(r_ex["ds"]))
    check("API: согласованные граница входа и порог выхода — без предупреждения; пустой диапазон — отказ с понятным текстом",
          not any("Выход лонга по DS ≥" in w for w in rng({"long_scalp_max": smin + 0.5, "exit_long_ds_max": smin + 0.5})["warn"]) and rng({"long_scalp_max": smin - 1})["status"] == 422 and "пустой" in rng({"long_scalp_max": smin - 1})["detail"])
    ex_hi.locator("input").fill(str(smin)); pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    check("поле «Закрыть лонг при Scalp ≥» из интерфейса: в таблице сделок появились закрытия DS", pg.locator("table.trades tbody tr .tag-DS").count() > 0)
    cap_l.locator("input").fill(str(smin)); pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3500)
    with pg.expect_download() as dl7:
        pg.get_by_role("button", name="Скачать конфиг").click()
    cfg7 = _json.loads(Path(dl7.value.path()).read_text(encoding="utf-8"))
    check("в скачанном конфиге новые поля с введёнными значениями", cfg7["params"]["long_scalp_max"] == smin and cfg7["params"]["exit_long_ds_max"] == smin and cfg7["params"]["short_scalp_min"] is None and cfg7["params"]["exit_short_ds_min"] is None)
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(old_cfg))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    check("старый конфиг без этих полей: диапазон и экстремум выключены (поля пусты)", all(f.locator("input").input_value() == "" for f in (cap_l, floor_s, ex_hi, ex_lo)) and pg.locator("table.trades tbody tr .tag-DS").count() == 0)
    # --- режим входа «Coin Index монеты»: лонг по выбранной монете в отчётах, где она есть в блоке Top Coin (только бэктест)
    cx = lambda body: pg.evaluate("""(b) => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify(b)}).then(async r => ({status: r.status, j: await r.json()})).then(({status, j}) => ({status, detail: j.detail ?? null,
        n: (j.trades || []).length, shorts: (j.trades || []).filter(t => t.side === 'short').length, warn: j.warnings || [], ci: j.coin_index ?? null, top: j.top ? j.top.enabled : null}))""", body)
    mode = pg.get_by_test_id("entry-mode")
    tid_ = E2E_DB.check_login("tester", USER_PASS)["id"]
    dbg = lambda: f"mode={mode.input_value()} help={field(pg, 'Вход по').locator('.help').count()} side={field(pg, 'Сторона').count()} local={field(pg, 'Local ≥').count()} short={pg.get_by_role('button', name='Шорт: Deep ≤').count()} note={pg.get_by_test_id('coin-mode-note').count()}"
    check("режим входа: по умолчанию «Deep», видны сторона, метрика, пороги лонга и шорта; у выбора «?»", mode.input_value() == "deep" and field(pg, "Вход по").locator(".help").count() == 1 and field(pg, "Сторона").count() >= 1
          and field(pg, "Local ≥").count() >= 1 and pg.get_by_role("button", name="Шорт: Deep ≤").count() == 1 and pg.get_by_test_id("coin-mode-note").count() == 0, dbg())
    deep_n = cx({"source": "binance"})
    c_all = cx({"source": "binance", "entry_mode": "coin_index", "coin_index_min": 1, "confirm": 1, "side": "short", "top_enabled": True})
    c_none = cx({"source": "binance", "entry_mode": "coin_index", "coin_index_min": 1.5, "confirm": 1})
    check("API: монета BTC (вторая строка блока, 1.02) проходит порог 1 в каждом отчёте — только лонги, пороги Deep и сторона не используются, топ-коины отключены",
          c_all["status"] == 200 and c_all["n"] > 0 and c_all["shorts"] == 0 and c_all["ci"]["coin"] == "BTC" and c_all["ci"]["with_coin"] == c_all["ci"]["passing"] >= c_all["ci"]["reports"] - 1 and c_all["top"] is False and any("«Топ-коины» отключены" in w for w in c_all["warn"]), str(c_all["ci"]))
    check("API: порог выше максимума (1.02) — входов нет, предупреждение называет максимум; обычный режим не изменился", c_none["status"] == 200 and c_none["n"] == 0 and any("ни разу не достигает" in w and "1.02" in w for w in c_none["warn"]) and c_none["ci"]["passing"] == 0 and deep_n["ci"] is None and deep_n["n"] > 0, str(c_none["warn"]))
    check("API: без порога — понятный отказ", cx({"source": "binance", "entry_mode": "coin_index"})["status"] == 422 and "Coin Index" in cx({"source": "binance", "entry_mode": "coin_index"})["detail"])
    side_n, metric_n = field(pg, "Сторона").count(), field(pg, "Метрика").count()               # такие же подписи есть и у других полей (топ-коины, остывание) — сравниваем «было / стало»
    mode.select_option("coin_index")
    check("режим Coin Index: поле «Coin Index ≥» с «?» и пояснение; сторона, метрика, пороги Deep и шорт скрыты, выход по DS остался",
          field(pg, "Coin Index ≥").locator(".help").count() == 1 and pg.get_by_test_id("coin-mode-note").is_visible() and "BTC" in pg.get_by_test_id("coin-mode-note").inner_text()
          and field(pg, "Сторона").count() == side_n - 1 and field(pg, "Метрика").count() == metric_n - 1 and field(pg, "Local ≥").count() == 0 and pg.get_by_role("button", name="Шорт: Deep ≤").count() == 0
          and field(pg, "Закрыть лонг при Scalp ≤").count() == 1 and field(pg, "Закрыть лонг при Scalp ≥").count() == 1, dbg())
    num(pg, "Coin Index ≥").fill("1"); num(pg, "Подтверждение, отчётов").fill("1")
    pg.get_by_role("button", name="Запустить").click(); pg.get_by_test_id("coin-index-chip").wait_for(timeout=30000); pg.wait_for_timeout(1500)
    chip_txt = pg.get_by_test_id("coin-index-chip").inner_text()
    check("запуск в режиме Coin Index: над графиком сводка (монета, порог, отчётов с монетой), в таблице есть сделки",
          "BTC" in chip_txt and "≥ 1" in chip_txt and "проходят порог" in chip_txt and pg.locator("table.trades tbody tr").count() > 0, chip_txt)
    pg.wait_for_timeout(1500)
    pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(800)
    check("режим и порог запомнились на сервере (после перезагрузки)", pg.get_by_test_id("entry-mode").input_value() == "coin_index" and num(pg, "Coin Index ≥").input_value() == "1")
    with pg.expect_download() as dl8:
        pg.get_by_role("button", name="Скачать конфиг").click()
    cfg8 = _json.loads(Path(dl8.value.path()).read_text(encoding="utf-8"))
    check("в скачанном конфиге режим и порог", cfg8["params"]["entry_mode"] == "coin_index" and cfg8["params"]["coin_index_min"] == 1)
    n_cfg = len(E2E_DB.list_configs(tid_))
    pg.get_by_test_id("cfg-to-monitor").click(); pg.locator(".src-info", has_text="только в бэктесте").wait_for(timeout=10000)
    check("«В мониторинг» в этом режиме: понятный отказ, конфиг не создан", len(E2E_DB.list_configs(tid_)) == n_cfg)
    imp = pg.evaluate("""(t) => fetch('/api/monitor/configs/import', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({text: t})}).then(async r => ({status: r.status, detail: (await r.json()).detail}))""", _json.dumps(cfg8))
    check("импорт такого конфига в мониторинг через API отклоняется (лайв пока не поддерживается)", imp["status"] == 422 and "только в бэктесте" in imp["detail"] and len(E2E_DB.list_configs(tid_)) == n_cfg, str(imp))
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(old_cfg))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    check("старый конфиг без поля режима: «Deep», все пороги на месте, сводки Coin Index нет", pg.get_by_test_id("entry-mode").input_value() == "deep" and field(pg, "Local ≥").count() == 1 and pg.get_by_test_id("coin-index-chip").count() == 0)
    # --- третий режим: «Deep + Coin Index монеты» — обычные пороги Deep (обе стороны) И монета из блока Top Coin этого же отчёта
    dc_all = cx({"source": "binance", "entry_mode": "deep_coin", "coin_index_min": 1})
    dc_none = cx({"source": "binance", "entry_mode": "deep_coin", "coin_index_min": 1.5})
    check("API: Deep + Coin Index при пороге, который BTC (1.02) проходит в каждом отчёте, даёт сделки обычного Deep (обе стороны остаются); сводка называет режим",
          dc_all["status"] == 200 and dc_all["n"] > 0 and abs(dc_all["n"] - deep_n["n"]) <= 1 and abs(dc_all["shorts"] - deep_n["shorts"]) <= 1 and dc_all["ci"]["mode"] == "deep_coin"
          and dc_all["ci"]["deep_reports"] > 0 and dc_all["ci"]["deep_with_coin"] >= dc_all["ci"]["deep_reports"] - 1, f"{deep_n['n']} -> {dc_all['n']} {dc_all['ci']}")
    check("API: порог выше максимума монеты (1.5 при 1.02) — входов нет, предупреждение с максимумом", dc_none["status"] == 200 and dc_none["n"] == 0 and any("ни разу не достигает" in w and "1.02" in w for w in dc_none["warn"]), str(dc_none["warn"]))
    mode.select_option("deep_coin")
    check("«Deep + Coin Index»: поле «Coin Index ≥» с «?», пояснение; сторона, метрика и пороги Deep на месте (в отличие от режима «Coin Index монеты»)",
          field(pg, "Coin Index ≥").locator(".help").count() == 1 and pg.get_by_test_id("coin-mode-note").is_visible() and "Deep" in pg.get_by_test_id("coin-mode-note").inner_text()
          and field(pg, "Сторона").count() == side_n and field(pg, "Метрика").count() == metric_n and field(pg, "Local ≥").count() == 1 and pg.get_by_role("button", name="Шорт: Deep ≤").count() == 1, dbg())
    num(pg, "Coin Index ≥").fill("1")
    pg.get_by_role("button", name="Запустить").click(); pg.get_by_test_id("coin-index-chip").wait_for(timeout=30000); pg.wait_for_timeout(1500)
    chip3 = pg.get_by_test_id("coin-index-chip").inner_text()
    check("запуск в режиме Deep + Coin Index: сводка над графиком называет режим и считает отчёты, где Deep подходит, в таблице есть сделки",
          chip3.startswith("Deep + Coin Index BTC ≥ 1") and "Deep подходит в" in chip3 and pg.locator("table.trades tbody tr").count() > 0, chip3)
    pg.get_by_test_id("cfg-to-monitor").click(); pg.locator(".src-info", has_text="только в бэктесте").wait_for(timeout=10000)
    cfg9 = pg.evaluate("""() => ({entry_mode: 'deep_coin', coin_index_min: 1})""")
    imp3 = pg.evaluate("""(t) => fetch('/api/monitor/configs/import', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({text: t})}).then(async r => ({status: r.status, detail: (await r.json()).detail}))""", _json.dumps({"format": "maverick-config", "params": {**cfg8["params"], **cfg9}}))
    check("«В мониторинг» и импорт конфига в режиме Deep + Coin Index отклоняются (только бэктест), конфиг не создан", imp3["status"] == 422 and "только в бэктесте" in imp3["detail"] and len(E2E_DB.list_configs(tid_)) == n_cfg, str(imp3))
    mode.select_option("deep"); pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    check("возврат к «Deep»: поле порога и сводка Coin Index исчезли", field(pg, "Coin Index ≥").count() == 0 and pg.get_by_test_id("coin-index-chip").count() == 0 and pg.get_by_test_id("coin-mode-note").count() == 0)
    # --- четвёртый режим: «Два источника» — пороги Deep Binance И Coinbase одновременно
    dual_base = {"source": "binance", "entry_mode": "dual_source", "source2": "coinbase"}
    d_all = cx({**dual_base, "src2_scalp_min": -10, "src2_short_scalp_max": 10})
    d_long = cx({"source": "binance", "side": "long"})
    d_mid = cx({**dual_base, "src2_scalp_min": 1.2, "side": "long"})
    d_none = cx({**dual_base, "src2_scalp_min": 10, "side": "long"})
    check("API: «Два источника» с порогами второго, которые проходят всегда, даёт сделки обычного Deep (обе стороны); сводка называет оба источника",
          d_all["status"] == 200 and d_all["n"] == deep_n["n"] and d_all["shorts"] == deep_n["shorts"] and d_all["ci"] is None and deep_n["n"] > 0, f"{deep_n['n']} -> {d_all['n']}")
    d_info = pg.evaluate("""(b) => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify(b)}).then(r => r.json()).then(j => ({dual: j.dual, t: j.trades.length ? [j.trades[0].scalp, j.trades[0].scalp2] : null}))""", {**dual_base, "src2_scalp_min": 1.2, "side": "long"})
    check("API: порог DS второго источника 1.2 отсекает часть входов основного (вместе < основной подходит); в сделках есть метрики обоих источников",
          0 < d_mid["n"] <= d_long["n"] and d_info["dual"]["both_ok"] < d_info["dual"]["primary_ok"] and d_info["dual"]["pairs"] > 0 and d_info["t"] and d_info["t"][1] is not None, str(d_info["dual"]))
    check("API: порог второго источника, который не достигается (DS ≥ 10) — входов нет, предупреждение называет оба источника", d_none["n"] == 0 and any("Два источника" in w and "ни в одном из них" in w for w in d_none["warn"]), str(d_none["warn"]))
    check("API: без второго источника — понятный отказ", cx({"source": "binance", "entry_mode": "dual_source", "src2_scalp_min": 1})["status"] == 422)
    mode.select_option("dual_source")
    check("режим «Два источника»: выбор второго источника с «?», окно пары, секция порогов второго источника; пороги основного (Local ≥, шорт) на месте",
          pg.get_by_test_id("source2").is_visible() and field(pg, "Второй источник").first.locator(".help").count() == 1 and field(pg, "Окно пары").locator(".help").count() == 1
          and pg.get_by_role("button", name="Второй источник").count() >= 1 and field(pg, "Лонг: Scalp ≥").count() == 1 and field(pg, "Шорт: Scalp ≤").count() == 1 and field(pg, "Local ≥").count() >= 1
          and "Binance" in pg.get_by_test_id("coin-mode-note").inner_text(), dbg())
    pg.get_by_test_id("source2").select_option("coinbase")
    num(pg, "Лонг: Scalp ≥").fill("1.2"); num(pg, "Шорт: Scalp ≤").fill("10")
    pg.get_by_role("button", name="Запустить").click(); pg.get_by_test_id("dual-chip").wait_for(timeout=30000); pg.wait_for_timeout(1500)
    chip4 = pg.get_by_test_id("dual-chip").inner_text()
    check("запуск в режиме «Два источника»: сводка над графиком с названиями источников, в таблице сделок колонки второго источника",
          "Binance Maverick + Coinbase Maverick" in chip4 and "пар отчётов" in chip4 and pg.locator("table.trades tbody tr").count() > 0 and pg.locator("table.trades th", has_text="Scalp 2").count() == 1, chip4)
    pg.wait_for_timeout(1500)
    pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(800)
    check("режим, второй источник и пороги запомнились на сервере", pg.get_by_test_id("entry-mode").input_value() == "dual_source" and pg.get_by_test_id("source2").input_value() == "coinbase" and num(pg, "Лонг: Scalp ≥").input_value() == "1.2")
    with pg.expect_download() as dl9:
        pg.get_by_role("button", name="Скачать конфиг").click()
    cfg10 = _json.loads(Path(dl9.value.path()).read_text(encoding="utf-8"))
    check("в скачанном конфиге режим, второй источник и пороги", cfg10["params"]["entry_mode"] == "dual_source" and cfg10["params"]["source2"] == "coinbase" and cfg10["params"]["src2_scalp_min"] == 1.2 and cfg10["params"]["src2_pair_min"] == 15)
    pg.get_by_test_id("cfg-to-monitor").click(); pg.locator(".src-info", has_text="только в бэктесте").wait_for(timeout=10000)
    imp4 = pg.evaluate("""(t) => fetch('/api/monitor/configs/import', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({text: t})}).then(async r => ({status: r.status, detail: (await r.json()).detail}))""", _json.dumps(cfg10))
    check("«В мониторинг» и импорт конфига в режиме «Два источника» отклоняются (только бэктест)", imp4["status"] == 422 and "только в бэктесте" in imp4["detail"] and len(E2E_DB.list_configs(tid_)) == n_cfg, str(imp4))
    pg.get_by_role("button", name="Загрузить…").click()
    pg.get_by_label("Конфиг для загрузки").fill(_json.dumps(old_cfg))
    pg.get_by_role("button", name="Применить и запустить").click(); pg.wait_for_timeout(3500)
    check("старый конфиг без этих полей: режим «Deep», второго источника и его порогов нет, сводки нет", pg.get_by_test_id("entry-mode").input_value() == "deep" and pg.get_by_test_id("source2").count() == 0 and pg.get_by_test_id("dual-chip").count() == 0
          and field(pg, "Лонг: Scalp ≥").count() == 0 and pg.locator("table.trades th", has_text="Scalp 2").count() == 0)

    # --- страница мониторинга: все стратегии пользователя, подробности по клику, управление, автомод и тестовая позиция $1
    pg.wait_for_timeout(1500)                                         # состояние интерфейса сохраняется с задержкой 600 мс
    pg.get_by_test_id("nav-monitor").click(); pg.get_by_test_id("monitor-page").wait_for(timeout=15000)
    pg.locator("[data-testid=mon-card]").first.wait_for(timeout=30000)
    check("мониторинг — отдельная страница (свой адрес, своя шапка), бэктест на ней не загружен", pg.url.endswith("/monitor.html") and pg.locator("aside.params").count() == 0 and pg.locator("table.trades").count() == 0
          and "мониторинг" in pg.locator(".mon-header h1").inner_text() and pg.get_by_test_id("nav-backtest").count() == 1 and pg.title() == "Maverick · мониторинг", pg.url)
    check("мониторинг: баннер честно говорит, что это расчёт и симуляция", "расчёт" in pg.get_by_test_id("mon-banner").inner_text() and "симуляция" in pg.get_by_test_id("mon-banner").inner_text())
    names = [c.get_attribute("data-name") for c in pg.locator("[data-testid=mon-card]").all()]
    check("в списке ВСЕ конфиги пользователя из бота, независимо от того, что введено в бэктесте", names == ["Мониторинг-тест", "Скальп-ждёт", "Пауза-тест", "Удалить-меня"], str(names))
    n_open = sum(1 for c in pg.locator("[data-testid=mon-card]").all() if "в лонге" in c.inner_text() or "в шорте" in c.inner_text())
    check("сводка: число стратегий и стратегий с позицией совпадает со списком", "Стратегий: 4" in pg.get_by_test_id("mon-summary").inner_text() and f"с позицией: {n_open}" in pg.get_by_test_id("mon-summary").inner_text() and n_open >= 1, pg.get_by_test_id("mon-summary").inner_text())
    card = lambda n: pg.locator("[data-testid=mon-card]", has=pg.locator(f"b:text-is('{n}')"))
    check("статусы: в лонге / ждёт подтверждения / на паузе", "в лонге" in card("Мониторинг-тест").inner_text() and "ждёт подтверждения" in card("Скальп-ждёт").inner_text() and "на паузе" in card("Пауза-тест").inner_text())
    check("в списке нет подробностей (ноги, история) — они раскрываются по клику", pg.locator("[data-testid=mon-details]").count() == 0 and pg.locator("[data-testid=mon-card] table.trades").count() == 0)
    check("автомод выключен по умолчанию, у переключателей есть «?»", card("Мониторинг-тест").get_by_test_id("mon-auto").locator("input").nth(0).is_checked() is False
          and card("Мониторинг-тест").get_by_test_id("mon-auto").locator("input").nth(1).is_checked() is False and card("Мониторинг-тест").get_by_test_id("mon-auto").locator(".help").count() == 3)
    check("у конфига на паузе автомод заблокирован", card("Пауза-тест").get_by_test_id("mon-auto").locator("input").nth(0).is_disabled())
    # подробности
    card("Мониторинг-тест").get_by_test_id("mon-more").click(); card("Мониторинг-тест").get_by_test_id("mon-details").wait_for(timeout=15000)
    det = card("Мониторинг-тест").get_by_test_id("mon-details")
    check("подробности: вкладки и позиция с уровнями и результатом", all(t in det.inner_text() for t in ("Позиция", "История", "Статистика", "Параметры", "Журнал")) and det.locator("table.trades tbody tr").count() >= 1
          and all(w in det.inner_text() for w in ("TP1", "Средний вход", "Цена сейчас", "Метрики сейчас", "SL 60%")), det.inner_text()[:200])
    det.get_by_role("tab", name="История").click()
    check("вкладка «История»: закрытые сделки или явное «пока нет»", det.get_by_test_id("mon-history").count() == 1 or "Закрытых сделок пока нет" in det.inner_text())
    det.get_by_role("tab", name="Статистика").click()
    check("вкладка «Статистика»: итог, winrate, просадка", det.get_by_test_id("mon-stats").count() == 1 or "пока нет" in det.inner_text())
    det.get_by_role("tab", name="Параметры").click()
    check("вкладка «Параметры» показывает параметры самого конфига, а не бэктеста (плечо 5×, SL 60%)", "плечо 10%".replace("10%", "") != "" and "5×" in det.get_by_test_id("mon-params").inner_text() and "SL 60%" in det.get_by_test_id("mon-params").inner_text(), det.get_by_test_id("mon-params").inner_text()[:160])
    det.get_by_role("tab", name="Журнал").click()
    # автомод
    pg.once("dialog", lambda d: d.accept())
    card("Мониторинг-тест").get_by_test_id("mon-auto").locator("input").nth(0).click(); pg.wait_for_timeout(1500)
    check("включённый автомод сохраняется на сервере и показывает «симуляция»", card("Мониторинг-тест").get_by_test_id("mon-auto").locator("input").nth(0).is_checked() and "симуляция" in card("Мониторинг-тест").get_by_test_id("mon-auto").inner_text())
    check("переключение попало в журнал (вкладка «Журнал» и общий журнал)", "переключение автомода" in pg.get_by_test_id("mon-log").last.inner_text())
    pg.once("dialog", lambda d: d.dismiss())
    card("Мониторинг-тест").get_by_test_id("mon-auto").locator("input").nth(1).click(); pg.wait_for_timeout(800)
    check("если не подтвердить, автомод управления не включается", not card("Мониторинг-тест").get_by_test_id("mon-auto").locator("input").nth(1).is_checked())
    # пауза / возобновление
    pg.once("dialog", lambda d: d.accept())
    card("Мониторинг-тест").get_by_test_id("mon-pause").click(); pg.wait_for_timeout(1500)
    check("пауза: статус «на паузе», автомод выключен и заблокирован", "на паузе" in card("Мониторинг-тест").inner_text() and card("Мониторинг-тест").get_by_test_id("mon-auto").locator("input").nth(0).is_disabled()
          and not card("Мониторинг-тест").get_by_test_id("mon-auto").locator("input").nth(0).is_checked())
    card("Мониторинг-тест").get_by_test_id("mon-pause").click(); pg.wait_for_timeout(1500)
    check("возобновление: конфиг снова активен", "на паузе" not in card("Мониторинг-тест").inner_text() and not card("Мониторинг-тест").get_by_test_id("mon-auto").locator("input").nth(0).is_disabled())
    # переименование, экспорт, удаление
    pg.once("dialog", lambda d: d.accept("Переименован"))
    det = card("Мониторинг-тест").get_by_test_id("mon-details")
    det.get_by_role("button", name="Переименовать").click(); pg.wait_for_timeout(1500)
    check("переименование видно в списке", pg.locator("[data-testid=mon-card] b:text-is('Переименован')").count() == 1 and pg.locator("[data-testid=mon-card] b:text-is('Мониторинг-тест')").count() == 0)
    with pg.expect_download() as dl7:
        card("Переименован").get_by_role("button", name="⬇ Скачать конфиг").click()
    cfg7 = _json.loads(Path(dl7.value.path()).read_text(encoding="utf-8"))
    check("экспорт конфига бота: тот же формат, что у бэктеста", cfg7["format"] == "maverick-config" and cfg7["name"] == "Переименован" and cfg7["params"]["leverage"] == 5)
    card("Удалить-меня").get_by_test_id("mon-more").click(); card("Удалить-меня").get_by_test_id("mon-details").wait_for(timeout=15000)
    pg.once("dialog", lambda d: d.accept())
    card("Удалить-меня").get_by_role("button", name="Удалить").click(); pg.wait_for_timeout(1500)
    check("удаление убирает стратегию из списка", pg.locator("[data-testid=mon-card] b:text-is('Удалить-меня')").count() == 0 and pg.locator("[data-testid=mon-card]").count() == 3)
    # блок «Биржа»: без счёта — подсказка про бота; с подключённым счётом — сведения о подключении (без ключа) и кнопка отключения
    ex_box = pg.get_by_test_id("mon-exchange")
    check("блок «Биржа»: счёт не подключён — инструкция про /hl, ключей и полей ввода на сайте нет", "/hl" in ex_box.inner_text() and "не подключён" in ex_box.inner_text() and ex_box.locator("input").count() == 0)
    tid = E2E_DB.check_login("tester", USER_PASS)["id"]
    E2E_DB.set_exchange_account(tid, "hyperliquid", "0x" + "ab" * 20, "не-шифртекст", True, "0x" + "cd" * 20)
    pg.get_by_role("button", name="Обновить", exact=True).click(); pg.get_by_test_id("exchange-disconnect").wait_for(timeout=15000)
    ex_text = pg.get_by_test_id("mon-exchange").inner_text()
    check("блок «Биржа»: подключённый счёт — сеть, замаскированные адреса, кнопка «Отключить», ключа нет на странице", "тестовая сеть" in ex_text and "0xabab…abab" in ex_text and "0xcdcd…cdcd" in ex_text and "не-шифртекст" not in pg.content() and "Hyperliquid" in pg.get_by_test_id("mon-banner").inner_text()
          and "реальные ордера" not in pg.get_by_test_id("mon-banner").inner_text())
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_test_id("exchange-disconnect").click(); pg.wait_for_timeout(1500)
    check("отключение счёта: блок снова «не подключён», в базе ключа нет", "не подключён" in pg.get_by_test_id("mon-exchange").inner_text() and E2E_DB.get_exchange_account(tid) is None and "симуляция" in pg.get_by_test_id("mon-banner").inner_text())
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_role("button", name="Открыть", exact=True).click(); pg.get_by_test_id("mon-msg").wait_for(timeout=10000)
    pg.get_by_test_id("mon-log").get_by_text("тестовая позиция").last.wait_for(timeout=10000)          # сообщение появляется раньше, чем страница перечитала журнал
    check("тестовая позиция $1: симуляция, запись в журнале", "Симуляция" in pg.get_by_test_id("mon-msg").inner_text() and "тестовая позиция" in pg.get_by_test_id("mon-log").last.inner_text())
    pg.once("dialog", lambda d: d.accept())
    card("Переименован").get_by_test_id("mon-auto").locator("input").nth(0).click(); pg.wait_for_timeout(1200)           # после паузы автомод был выключен — включаем снова, чтобы было что гасить
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_role("button", name="⛔ Выключить автомод везде").click(); pg.wait_for_timeout(1500)
    check("«Выключить автомод везде» выключает всё", all(not c.get_by_test_id("mon-auto").locator("input").nth(0).is_checked() for c in pg.locator("[data-testid=mon-card]").all()))
    check("автомод: у карточки есть выбор базы размера входа (по умолчанию — депозит конфига)", pg.get_by_test_id("mon-base").count() >= 1 and pg.get_by_test_id("mon-base").first.input_value() == "config")
    pg.get_by_test_id("mon-base").first.select_option("account"); pg.wait_for_timeout(1500)
    check("база размера «баланс счёта» сохраняется", pg.get_by_test_id("mon-base").first.input_value() == "account")
    pg.get_by_test_id("mon-base").first.select_option("config"); pg.wait_for_timeout(1000)
    sz = card("Переименован").get_by_test_id("mon-sizing")
    check("у каждого конфига есть редактор размера входа (% депозита и плечо) с подсказкой", sz.get_by_test_id("mon-pct").input_value() == "10" and sz.get_by_test_id("mon-lev").input_value() == "5" and sz.locator(".help").count() == 1 and sz.get_by_test_id("mon-sizing-save").is_disabled())
    sz.get_by_test_id("mon-pct").fill("20"); sz.get_by_test_id("mon-lev").fill("2")
    check("после изменения кнопка «Применить» включается и показан объём", sz.get_by_test_id("mon-sizing-save").is_enabled() and "объём 40% депозита" in sz.inner_text())
    sz.get_by_test_id("mon-sizing-save").click(); pg.wait_for_timeout(2000)
    cid_sz = E2E_DB.find_config(tid, "Переименован")
    check("размер входа сохранён в конфиге (остальные параметры целы) и показан после обновления", cid_sz["params"]["trade_pct"] == 20 and cid_sz["params"]["leverage"] == 2 and cid_sz["params"]["sl_pct"] == 60 and card("Переименован").get_by_test_id("mon-pct").input_value() == "20" and card("Переименован").get_by_test_id("mon-sizing-save").is_disabled())
    card("Переименован").get_by_test_id("mon-pct").fill("200"); card("Переименован").get_by_test_id("mon-sizing-save").click(); pg.wait_for_timeout(1000)
    check("доля больше 100% отклоняется с понятной ошибкой, значение в базе прежнее", E2E_DB.find_config(tid, "Переименован")["params"]["trade_pct"] == 20 and pg.locator(".banner.error").count() >= 1)
    card("Переименован").get_by_test_id("mon-pct").fill("10"); card("Переименован").get_by_test_id("mon-lev").fill("5"); card("Переименован").get_by_test_id("mon-sizing-save").click(); pg.wait_for_timeout(1500)
    cu_ = card("Переименован").get_by_test_id("mon-catchup")
    check("«догнать свежий сигнал»: по умолчанию выключено, есть «?» и параметры (15 мин, 0.1%)", not cu_.get_by_test_id("mon-catchup-on").is_checked() and cu_.locator(".help").count() == 1 and cu_.get_by_test_id("mon-catchup-age").input_value() == "15" and cu_.get_by_test_id("mon-catchup-move").input_value() == "0.1")
    cu_.get_by_test_id("mon-catchup-age").fill("30"); cu_.get_by_test_id("mon-catchup-save").click(); pg.wait_for_timeout(1500)
    card("Переименован").get_by_test_id("mon-catchup-on").click(); pg.wait_for_timeout(1500)
    c_cu = E2E_DB.find_config(tid, "Переименован")["catchup"]
    check("настройки «догнать сигнал» сохраняются в конфиге (включено, 30 мин, 0.1%)", c_cu["on"] and c_cu["age_min"] == 30.0 and c_cu["move_pct"] == 0.1 and card("Переименован").get_by_test_id("mon-catchup-on").is_checked())
    card("Переименован").get_by_test_id("mon-catchup-on").click(); pg.wait_for_timeout(1000)
    # Bybit (только USDT-фьючерсы): отдельный счёт, свои переключатели и свои настройки конфига для биржи
    bb_box = pg.get_by_test_id("mon-exchange-bybit")
    check("блок Bybit: счёт не подключён — инструкция про /bybit, полей ввода ключей на сайте нет; в карточках только Hyperliquid", "/bybit" in bb_box.inner_text() and "USDT-фьючерсы" in bb_box.inner_text() and bb_box.locator("input").count() == 0
          and card("Переименован").get_by_test_id("mon-auto-bybit").count() == 0)
    E2E_DB.set_exchange_account(tid, "bybit", "AbCdEfGh12345", "не-шифртекст", True, None, net="demo")
    pg.get_by_role("button", name="Обновить", exact=True).click(); pg.get_by_test_id("exchange-disconnect-bybit").wait_for(timeout=15000)
    bb_text = pg.get_by_test_id("mon-exchange-bybit").inner_text()
    check("блок Bybit: подключённый счёт — демо-торговля, замаскированный ключ, секрета на странице нет", "демо-торговля" in bb_text and "AbCdEf…2345" in bb_text and "не-шифртекст" not in pg.content() and "Bybit" in pg.get_by_test_id("mon-banner").inner_text())
    cb_ = card("Переименован")
    check("у карточки появились отдельные переключатели Bybit (выключены по умолчанию) с подсказками", cb_.get_by_test_id("mon-auto-bybit").count() == 1 and not cb_.get_by_test_id("mon-auto-bybit").locator("input").nth(0).is_checked()
          and not cb_.get_by_test_id("mon-auto-bybit").locator("input").nth(1).is_checked() and cb_.get_by_test_id("mon-auto-bybit").locator(".help").count() == 4 and cb_.get_by_test_id("mon-base-bybit").input_value() == "config")
    pg.once("dialog", lambda d: d.accept())
    cb_.get_by_test_id("mon-auto-bybit").locator("input").nth(0).click(); pg.wait_for_timeout(1500)
    c_bb = E2E_DB.find_config(tid, "Переименован")
    check("автомод Bybit включается отдельно от Hyperliquid", c_bb["ex"]["bybit"]["open"] and not c_bb["ex"]["hyperliquid"]["open"] and not c_bb["auto"]["open"] and card("Переименован").get_by_test_id("mon-auto-bybit").locator("input").nth(0).is_checked()
          and not card("Переименован").get_by_test_id("mon-auto").locator("input").nth(0).is_checked())
    card("Переименован").get_by_test_id("mon-auto-bybit").locator("input").nth(0).click(); pg.wait_for_timeout(1000)
    card("Переименован").get_by_test_id("mon-exover").locator("summary").click()
    eb = card("Переименован").get_by_test_id("mon-ex-bybit")
    check("свои настройки биржи: пусто = как в конфиге (значения конфига — подсказки в полях), есть «?»", eb.get_by_test_id("mon-ex-bybit-pct").input_value() == "" and eb.get_by_test_id("mon-ex-bybit-pct").get_attribute("placeholder") == "10"
          and eb.get_by_test_id("mon-ex-bybit-lev").get_attribute("placeholder") == "5" and eb.locator(".help").count() == 2 and eb.get_by_test_id("mon-ex-bybit-save").is_disabled() and eb.get_by_test_id("mon-ex-bybit-reset").is_disabled())
    eb.get_by_test_id("mon-ex-bybit-pct").fill("5"); eb.get_by_test_id("mon-ex-bybit-lev").fill("3")
    eb.get_by_test_id("mon-ex-bybit-limit").fill("0.3"); eb.get_by_test_id("mon-ex-bybit-dir").select_option("breakout"); eb.get_by_test_id("mon-ex-bybit-ttl").fill("2")
    eb.get_by_test_id("mon-ex-bybit-save").click(); pg.wait_for_timeout(1800)
    c_bb = E2E_DB.find_config(tid, "Переименован")
    check("настройки для Bybit сохранены только для Bybit: размер и лимитный вход; конфиг и Hyperliquid не изменены",
          c_bb["ex"]["bybit"]["over"] == {"trade_pct": 5.0, "leverage": 3.0, "entry_limit_pct": 0.3, "entry_limit_dir": "breakout", "entry_limit_ttl_h": 2.0} and c_bb["ex"]["hyperliquid"]["over"] == {}
          and c_bb["params"]["trade_pct"] == 10 and c_bb["params"]["leverage"] == 5 and c_bb["params"].get("entry_limit_pct") in (None, 0, 0.0))
    eh = card("Переименован").get_by_test_id("mon-ex-hyperliquid")
    eh.get_by_test_id("mon-ex-hyperliquid-lev").fill("500"); eh.get_by_test_id("mon-ex-hyperliquid-save").click(); pg.locator(".banner.error").first.wait_for(timeout=8000)
    check("недопустимое значение для биржи отклоняется с ошибкой, в базе ничего не появилось", E2E_DB.find_config(tid, "Переименован")["ex"]["hyperliquid"]["over"] == {} and pg.locator(".banner.error").count() >= 1)
    pg.get_by_role("button", name="Обновить", exact=True).click(); pg.wait_for_timeout(1500)
    eb = card("Переименован").get_by_test_id("mon-ex-bybit")
    check("после обновления свои настройки Bybit на месте; «как в конфиге» убирает их все", card("Переименован").get_by_test_id("mon-ex-bybit-pct").input_value() == "5" and card("Переименован").get_by_test_id("mon-ex-bybit-dir").input_value() == "breakout")
    card("Переименован").get_by_test_id("mon-ex-bybit-reset").click(); pg.wait_for_timeout(1500)
    check("сброс настроек биржи", E2E_DB.find_config(tid, "Переименован")["ex"]["bybit"]["over"] == {} and card("Переименован").get_by_test_id("mon-ex-bybit-pct").input_value() == "")
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_test_id("exchange-disconnect-bybit").click(); pg.wait_for_timeout(1500)
    check("отключение Bybit: ключа в базе нет, блок снова «не подключён», карточки без строки Bybit", E2E_DB.get_exchange_account(tid, "bybit") is None and "не подключён" in pg.get_by_test_id("mon-exchange-bybit").inner_text()
          and card("Переименован").get_by_test_id("mon-auto-bybit").count() == 0)
    # Upscale (проп-трейдинг): подключается только через бота; на сайте — блок счёта, свои переключатели и настройки конфига
    up_box = pg.get_by_test_id("mon-exchange-upscale")
    check("блок Upscale: счёт не подключён — инструкция про /upscale и совет начать с демо, полей ввода ключей на сайте нет; в карточках только Hyperliquid",
          "/upscale" in up_box.inner_text() and "демо" in up_box.inner_text() and up_box.locator("input").count() == 0 and card("Переименован").get_by_test_id("mon-auto-upscale").count() == 0)
    E2E_DB.set_exchange_account(tid, "upscale", "11111111-1111-4111-8111-111111111111", "не-шифртекст", True, None, net="demo")
    pg.get_by_role("button", name="Обновить", exact=True).click(); pg.get_by_test_id("exchange-disconnect-upscale").wait_for(timeout=15000)
    up_text = pg.get_by_test_id("mon-exchange-upscale").inner_text()
    check("блок Upscale: подключённый счёт — тип счёта, замаскированный идентификатор, ключа на странице нет, баннер называет Upscale",
          "демо-счёт" in up_text and "111111…1111" in up_text and "не-шифртекст" not in pg.content() and "Upscale" in pg.get_by_test_id("mon-banner").inner_text())
    check("у карточки появились отдельные переключатели Upscale (выключены по умолчанию)", card("Переименован").get_by_test_id("mon-auto-upscale").count() == 1
          and not card("Переименован").get_by_test_id("mon-auto-upscale").locator("input").nth(0).is_checked() and card("Переименован").get_by_test_id("mon-base-upscale").input_value() == "config")
    pg.once("dialog", lambda d: d.accept())
    card("Переименован").get_by_test_id("mon-auto-upscale").locator("input").nth(0).click(); pg.wait_for_timeout(1500)
    c_up = E2E_DB.find_config(tid, "Переименован")
    check("автомод Upscale включается отдельно от остальных бирж", c_up["ex"]["upscale"]["open"] and not c_up["ex"]["hyperliquid"]["open"] and not c_up["ex"]["bybit"]["open"])
    card("Переименован").get_by_test_id("mon-auto-upscale").locator("input").nth(0).click(); pg.wait_for_timeout(1000)
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_test_id("exchange-disconnect-upscale").click(); pg.wait_for_timeout(1500)
    check("отключение Upscale: ключа в базе нет, блок снова «не подключён»", E2E_DB.get_exchange_account(tid, "upscale") is None and "не подключён" in pg.get_by_test_id("mon-exchange-upscale").inner_text()
          and card("Переименован").get_by_test_id("mon-auto-upscale").count() == 0)
    # BloFin (USDT-фьючерсы, режим позиций net / long-short): подключается только через бота; на сайте — блок счёта и свои переключатели
    bf_box = pg.get_by_test_id("mon-exchange-blofin")
    check("блок BloFin: счёт не подключён — инструкция про /blofin, совет начать с демо и про режим позиций, полей ввода ключей на сайте нет; в карточках только Hyperliquid",
          "/blofin" in bf_box.inner_text() and "демо" in bf_box.inner_text() and "long/short" in bf_box.inner_text() and bf_box.locator("input").count() == 0 and card("Переименован").get_by_test_id("mon-auto-blofin").count() == 0)
    E2E_DB.set_exchange_account(tid, "blofin", "bf-api-key-0123456789abcdef", "не-шифртекст", True, None, net="demo")
    pg.get_by_role("button", name="Обновить", exact=True).click(); pg.get_by_test_id("exchange-disconnect-blofin").wait_for(timeout=15000)
    bf_text = pg.get_by_test_id("mon-exchange-blofin").inner_text()
    check("блок BloFin: подключённый счёт — замаскированный API-ключ, секрета на странице нет, баннер называет BloFin",
          "BloFin" in bf_text and "не-шифртекст" not in pg.content() and "BloFin" in pg.get_by_test_id("mon-banner").inner_text())
    check("у карточки появились отдельные переключатели BloFin (выключены по умолчанию)", card("Переименован").get_by_test_id("mon-auto-blofin").count() == 1
          and not card("Переименован").get_by_test_id("mon-auto-blofin").locator("input").nth(0).is_checked() and card("Переименован").get_by_test_id("mon-base-blofin").input_value() == "config")
    pg.once("dialog", lambda d: d.accept())
    card("Переименован").get_by_test_id("mon-auto-blofin").locator("input").nth(0).click(); pg.wait_for_timeout(1500)
    c_bf = E2E_DB.find_config(tid, "Переименован")
    check("автомод BloFin включается отдельно от остальных бирж", c_bf["ex"]["blofin"]["open"] and not c_bf["ex"]["hyperliquid"]["open"] and not c_bf["ex"]["bybit"]["open"] and not c_bf["ex"]["upscale"]["open"])
    card("Переименован").get_by_test_id("mon-auto-blofin").locator("input").nth(0).click(); pg.wait_for_timeout(1000)
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_test_id("exchange-disconnect-blofin").click(); pg.wait_for_timeout(1500)
    check("отключение BloFin: ключа в базе нет, блок снова «не подключён»", E2E_DB.get_exchange_account(tid, "blofin") is None and "не подключён" in pg.get_by_test_id("mon-exchange-blofin").inner_text()
          and card("Переименован").get_by_test_id("mon-auto-blofin").count() == 0)
    # ключ счёта лид-трейдера Copy Trading: флаг лежит внутри зашифрованного ключа, блок помечен и предупреждает про подписчиков (сеть BloFin в e2e недоступна — блок покажет ошибку счёта, но подпись и предупреждение на месте)
    from app.blofin import pack_secret as bf_pack
    from app.secrets_store import encrypt as bf_encrypt
    E2E_DB.set_exchange_account(tid, "blofin", "bf-copy-key-0123456789abcdef", bf_encrypt(bf_pack("S" * 32, "pass-copy", copy=True), E2E_DB.path), False, None, net="live")
    pg.get_by_role("button", name="Обновить", exact=True).click(); pg.get_by_test_id("exchange-disconnect-blofin").wait_for(timeout=30000)
    cp_text = pg.get_by_test_id("mon-exchange-blofin").inner_text()
    check("блок BloFin с ключом лид-трейдера: подпись «Copy Trading (лид-трейдер)», предупреждение про подписчиков, секрета на странице нет",
          "Copy Trading (лид-трейдер)" in cp_text and pg.get_by_test_id("exchange-copy-note").count() == 1 and "подписчики" in pg.get_by_test_id("exchange-copy-note").inner_text() and "S" * 32 not in pg.content() and "pass-copy" not in pg.content())
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_test_id("exchange-disconnect-blofin").click(); pg.wait_for_timeout(1500)
    check("отключение счёта лид-трейдера: ключа в базе нет, блок снова «не подключён» и без пометки Copy Trading",
          E2E_DB.get_exchange_account(tid, "blofin") is None and "не подключён" in pg.get_by_test_id("mon-exchange-blofin").inner_text() and pg.get_by_test_id("exchange-copy-note").count() == 0)
    # несколько аккаунтов Hyperliquid: второй — отдельная «биржа» со своим блоком, переключателями и настройками конфига (появляются, только когда аккаунт подключён через бота)
    check("второй аккаунт Hyperliquid: пока не подключён — блока и переключателей нет, у первого блока подсказка про /hl 2; в тестовой позиции четыре биржи",
          pg.get_by_test_id("mon-exchange-hyperliquid2").count() == 0 and "/hl 2" in pg.get_by_test_id("mon-exchange").inner_text() and card("Переименован").get_by_test_id("mon-auto-hyperliquid2").count() == 0
          and pg.get_by_test_id("test-exchange").locator("option").count() == 4)
    E2E_DB.set_exchange_account(tid, "hyperliquid2", "0x" + "cd" * 20, "не-шифртекст", True, "0x" + "ee" * 20)
    pg.get_by_role("button", name="Обновить", exact=True).click(); pg.get_by_test_id("exchange-disconnect-hyperliquid2").wait_for(timeout=15000)
    h2_text = pg.get_by_test_id("mon-exchange-hyperliquid2").inner_text()
    check("блок «Hyperliquid 2»: подключённый аккаунт — тестовая сеть, замаскированный кошелёк, ключа на странице нет, баннер и тестовая позиция знают о нём",
          "Hyperliquid 2" in h2_text and "тестовая сеть" in h2_text and "0xcdcd…cdcd" in h2_text and "не-шифртекст" not in pg.content() and "Hyperliquid 2" in pg.get_by_test_id("mon-banner").inner_text()
          and pg.get_by_test_id("test-exchange").locator("option").count() == 5)
    check("у карточки появились отдельные переключатели Hyperliquid 2 (выключены), у первого аккаунта всё как было",
          card("Переименован").get_by_test_id("mon-auto-hyperliquid2").count() == 1 and not card("Переименован").get_by_test_id("mon-auto-hyperliquid2").locator("input").nth(0).is_checked()
          and card("Переименован").get_by_test_id("mon-base-hyperliquid2").input_value() == "config" and card("Переименован").get_by_test_id("mon-auto").count() == 1)
    pg.once("dialog", lambda d: d.accept())
    card("Переименован").get_by_test_id("mon-auto-hyperliquid2").locator("input").nth(0).click(); pg.wait_for_timeout(1500)
    c_h2 = E2E_DB.find_config(tid, "Переименован")
    check("автомод второго аккаунта Hyperliquid включается отдельно от первого", c_h2["ex"]["hyperliquid2"]["open"] and not c_h2["ex"]["hyperliquid"]["open"] and not c_h2["auto"]["open"])
    card("Переименован").get_by_test_id("mon-auto-hyperliquid2").locator("input").nth(0).click(); pg.wait_for_timeout(1000)
    if not card("Переименован").get_by_test_id("mon-exover").evaluate("d => d.open"):
        card("Переименован").get_by_test_id("mon-exover").locator("summary").click()
    eh = card("Переименован").get_by_test_id("mon-ex-hyperliquid2")
    eh.get_by_test_id("mon-ex-hyperliquid2-pct").fill("4"); eh.get_by_test_id("mon-ex-hyperliquid2-lev").fill("2"); eh.get_by_test_id("mon-ex-hyperliquid2-save").click(); pg.wait_for_timeout(1800)
    c_h2 = E2E_DB.find_config(tid, "Переименован")
    check("свои настройки размера у второго аккаунта сохранены только для него", c_h2["ex"]["hyperliquid2"]["over"] == {"trade_pct": 4.0, "leverage": 2.0} and c_h2["ex"]["hyperliquid"]["over"] == {} and c_h2["params"]["trade_pct"] != 4)
    card("Переименован").get_by_test_id("mon-ex-hyperliquid2-reset").click(); pg.wait_for_timeout(1500)
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_test_id("exchange-disconnect-hyperliquid2").click(); pg.wait_for_timeout(1500)
    check("отключение второго аккаунта: ключа в базе нет, блок и переключатели исчезли, первый аккаунт не тронут",
          E2E_DB.get_exchange_account(tid, "hyperliquid2") is None and pg.get_by_test_id("mon-exchange-hyperliquid2").count() == 0 and card("Переименован").get_by_test_id("mon-auto-hyperliquid2").count() == 0
          and card("Переименован").get_by_test_id("mon-auto").count() == 1 and pg.get_by_test_id("test-exchange").locator("option").count() == 4)
    # ручное закрытие любой позиции на бирже (поддельный счёт в e2e/server.py): доля и «Закрыть» в таблице позиций
    E2E_DB.set_exchange_account(tid, "hyperliquid3", "0x" + "ee" * 20, "не-шифртекст", True, "0x" + "ff" * 20)
    pg.get_by_role("button", name="Обновить", exact=True).click(); pg.get_by_test_id("exchange-account-hyperliquid3").wait_for(timeout=15000)
    h3 = pg.get_by_test_id("mon-exchange-hyperliquid3")
    check("в блоке счёта у каждой позиции есть выбор доли и «Закрыть» (с «?» в заголовке)", h3.get_by_test_id("pos-close-hyperliquid3-0").count() == 1 and h3.get_by_test_id("pos-close-hyperliquid3-1").count() == 1
          and h3.get_by_test_id("pos-close-hyperliquid3-0-share").input_value() == "100" and h3.locator("th", has_text="закрыть по рынку").locator(".help").count() == 1 and "kPEPE" in h3.inner_text())
    pg.once("dialog", lambda d: d.dismiss())
    h3.get_by_test_id("pos-close-hyperliquid3-0").click(); pg.wait_for_timeout(800)
    n_pos = pg.evaluate("""() => fetch('/api/exchange/account?exchange=hyperliquid3', {headers: {'x-maverick': '1'}}).then(r => r.json()).then(j => j.positions.length)""")
    check("отказ в подтверждении ничего не закрывает", n_pos == 2, str(n_pos))
    h3.get_by_test_id("pos-close-hyperliquid3-0-share").select_option("50")
    pg.once("dialog", lambda d: d.accept())
    h3.get_by_test_id("pos-close-hyperliquid3-0").click(); pg.get_by_test_id("mon-msg").filter(has_text="закрыто 50%").wait_for(timeout=10000)
    h3.get_by_text("0.2", exact=True).first.wait_for(timeout=10000)          # таблица счёта перечитана после закрытия
    manual = [x for x in E2E_DB.list_auto_log(tid, 20) if x["kind"] == "manual_close"]
    check("закрытие половины позиции: сообщение, размер уменьшился вдвое, запись в журнале", "BTC" in pg.get_by_test_id("mon-msg").inner_text() and len(manual) == 1 and manual[0]["details"]["share"] == 0.5 and manual[0]["status"] == "sent")
    pg.once("dialog", lambda d: d.accept())
    h3.get_by_test_id("pos-close-hyperliquid3-1").click(); pg.get_by_test_id("mon-msg").filter(has_text="закрыто 100%").wait_for(timeout=10000); pg.wait_for_timeout(500)
    check("закрытие позиции целиком: в таблице осталась одна позиция", h3.get_by_test_id("pos-close-hyperliquid3-1").count() == 0 and h3.get_by_test_id("pos-close-hyperliquid3-0").count() == 1)
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_test_id("exchange-disconnect-hyperliquid3").click(); pg.wait_for_timeout(1500)
    check("служебный счёт отключён", E2E_DB.get_exchange_account(tid, "hyperliquid3") is None)
    check("кнопка «СТОП ВСЁ» с подсказкой", pg.get_by_test_id("panic").is_visible())
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_test_id("panic").click(); pg.get_by_test_id("mon-msg").filter(has_text="СТОП ВСЁ").wait_for(timeout=10000)
    check("СТОП ВСЁ: автомод выключен, отчёт на странице", "СТОП ВСЁ" in pg.get_by_test_id("mon-msg").inner_text() and "закрыто позиций 0" in pg.get_by_test_id("mon-msg").inner_text())
    check("плашки «бот не отвечает» нет, пока автомод выключен и бот ни разу не запускался", pg.get_by_test_id("bot-status").count() == 0)
    E2E_DB.add_config(tid, "Сделки-для-графика", {"source": "binance", "symbol": "BTC/USDT:USDT", "side": "both", "confirm": 1, "tps": [{"pct": 0.3, "share": 100}], "sl_pct": 0.3})   # много закрытых сделок — есть что рисовать
    pg.get_by_test_id("tab-portfolio").click(); pg.get_by_test_id("portfolio-page").wait_for(timeout=15000); pg.get_by_test_id("portfolio-page").get_by_text("Стратегий в портфеле").wait_for(timeout=60000); pg.wait_for_timeout(500)
    ptxt = pg.get_by_test_id("portfolio-page").inner_text().lower()
    check("портфель: итоги, таблица стратегий, риск и корреляция", "стратегий в портфеле" in ptxt and "риск: открытые позиции вместе" in ptxt and "корреляция дневных результатов" in ptxt and pg.get_by_test_id("portfolio-page").locator("tbody tr").count() >= 1)
    check("портфель: у разделов есть «?», ссылки на выгрузки CSV и выбор сводки", pg.get_by_test_id("portfolio-page").locator(".help").count() >= 4 and pg.locator("a[href='/api/export/trades.csv']").count() == 1 and pg.get_by_label("Сводка в Telegram").count() == 1)
    check("портфель: просадка с учётом открытых позиций (с подсказкой), а не только по закрытым", "%" in pg.get_by_test_id("pf-dd").inner_text() and "с позициями" in pg.get_by_test_id("pf-dd").inner_text())
    has_chart = pg.get_by_test_id("pf-chart").count() == 1
    check("портфель: график кривых показан (в e2e-данных есть закрытые сделки)", has_chart, pg.get_by_test_id("portfolio-page").inner_text()[:300].replace("\n", " | "))
    if has_chart:
        box = pg.get_by_test_id("pf-chart").bounding_box()
        pg.mouse.move(box["x"] + box["width"] * 0.8, box["y"] + box["height"] / 2); pg.wait_for_timeout(500)
        pg.screenshot(path=os.environ.get("PF_SHOT", "/tmp/pf_hover.png"))
        check("портфель: при наведении на график над кривыми подписано состояние в $", pg.get_by_test_id("pf-tip").count() >= 1 and "$" in pg.get_by_test_id("pf-tip").first.inner_text(), pg.get_by_test_id("pf-tip").first.inner_text() if pg.get_by_test_id("pf-tip").count() else "нет подписей")
        pg.mouse.move(box["x"] + box["width"] * 0.8, box["y"] + 5); pg.mouse.wheel(0, -300); pg.wait_for_timeout(300)
        check("портфель: график масштабируется колесом (страница не упала)", pg.get_by_test_id("pf-chart").count() == 1)
    tog = pg.get_by_test_id("pf-open-toggle")
    legend = lambda: pg.locator(".pf-legend").inner_text() if pg.locator(".pf-legend").count() else ""
    check("портфель: переключатель «с учётом открытых позиций» есть, с «?», по умолчанию выключен и линии нет", tog.count() == 1 and not tog.is_checked() and pg.get_by_test_id("pf-open-row").locator(".help").count() == 1 and "с открытыми позициями" not in legend())
    if tog.is_enabled():
        tog.check(); pg.wait_for_timeout(600)
        note = pg.get_by_test_id("pf-open-note").inner_text() if pg.get_by_test_id("pf-open-note").count() else ""
        check("портфель: «с учётом открытых позиций» добавляет линию на график (белая — по закрытым — остаётся) и показывает открытый результат", "Портфель с открытыми позициями" in legend() and "Портфель (всего)" in legend() and "итог с ними" in note and "$" in note, f"legend={legend()!r} note={note!r}")
        check("портфель: выбор переключателя запоминается в браузере", pg.evaluate("localStorage.getItem('pf_show_open_pnl')") == "1")
        if has_chart:
            box = pg.get_by_test_id("pf-chart").bounding_box()
            pg.mouse.move(box["x"] + box["width"] * 0.6, box["y"] + box["height"] / 2); pg.wait_for_timeout(500)
            tips = pg.get_by_test_id("pf-tip").all_inner_texts()
            check("портфель: при наведении есть и подпись линии с открытыми позициями", any("Портфель с открытыми позициями" in t_ and "$" in t_ for t_ in tips), str(tips))
        tog.uncheck(); pg.wait_for_timeout(400)
        check("портфель: выключили — линия убрана, значение в браузере сброшено", "с открытыми позициями" not in legend() and pg.evaluate("localStorage.getItem('pf_show_open_pnl')") == "0")
    else:
        check("портфель: без свечей/сделок переключатель отключён с пояснением", pg.get_by_test_id("pf-open-note").count() == 1, pg.get_by_test_id("pf-open-row").inner_text())
    n_before = int(pg.get_by_test_id("portfolio-page").locator(".card-value").first.inner_text())
    first = pg.get_by_test_id("pf-include").first
    if first.is_enabled():
        first.click(); pg.wait_for_timeout(1500)
        check("портфель: стратегию можно отключить — она выпадает из расчётов и подписана", int(pg.get_by_test_id("portfolio-page").locator(".card-value").first.inner_text()) == n_before - 1 and "не учитывается" in pg.get_by_test_id("pf-row").first.inner_text())
        pg.get_by_test_id("pf-include").first.click(); pg.wait_for_timeout(1500)
        check("портфель: и вернуть обратно", int(pg.get_by_test_id("portfolio-page").locator(".card-value").first.inner_text()) == n_before)
    row1 = pg.get_by_test_id("pf-row").first
    cfg_pct0 = E2E_DB.find_config(tid, "Переименован")["params"]["trade_pct"]
    check("портфель: у каждой стратегии свои поля «% депозита» и «плечо»", pg.get_by_test_id("pf-pct").count() >= 3 and pg.get_by_test_id("pf-lev").count() >= 3 and row1.get_by_test_id("pf-pct").input_value() == f"{cfg_pct0:g}" and row1.get_by_test_id("pf-size-reset").count() == 0)
    row1.get_by_test_id("pf-pct").fill("25"); row1.get_by_test_id("pf-pct").press("Enter"); pg.wait_for_timeout(2000)
    row1 = pg.get_by_test_id("pf-row").first
    check("портфель: размер «что если» подсвечен, есть сброс и «в конфиг», сам конфиг не тронут", "changed" in (row1.get_by_test_id("pf-pct").get_attribute("class") or "") and row1.get_by_test_id("pf-size-reset").count() == 1 and row1.get_by_test_id("pf-size-save").count() == 1
          and E2E_DB.find_config(tid, "Переименован")["params"]["trade_pct"] == cfg_pct0)
    row1.get_by_test_id("pf-size-reset").click(); pg.wait_for_timeout(1800)
    check("портфель: ↺ возвращает размер из конфига", pg.get_by_test_id("pf-row").first.get_by_test_id("pf-size-reset").count() == 0 and "changed" not in (pg.get_by_test_id("pf-row").first.get_by_test_id("pf-pct").get_attribute("class") or ""))
    pg.get_by_test_id("pf-row").first.get_by_test_id("pf-pct").fill("25"); pg.get_by_test_id("pf-row").first.get_by_test_id("pf-pct").press("Enter"); pg.wait_for_timeout(1800)
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_test_id("pf-row").first.get_by_test_id("pf-size-save").click(); pg.wait_for_timeout(2500)
    check("портфель: «в конфиг» записывает размер в конфиг и снимает сценарий", E2E_DB.find_config(tid, "Переименован")["params"]["trade_pct"] == 25 and pg.get_by_test_id("pf-row").first.get_by_test_id("pf-size-save").count() == 0)
    c_ = E2E_DB.find_config(tid, "Переименован")
    E2E_DB.update_params(c_["id"], {**c_["params"], "trade_pct": cfg_pct0})                       # вернуть как было для следующих проверок
    pg.locator("#pf-total-deposit").fill("1000"); pg.get_by_test_id("pf-deposit").get_by_role("button", name="Применить").click(); pg.wait_for_timeout(2000)
    check("портфель: общий депозит — все стратегии торгуют с одного счёта", "с одного счёта" in pg.get_by_test_id("pf-deposit").inner_text() and "1 000" in pg.get_by_test_id("portfolio-page").inner_text().replace("\u00a0", " ").replace(",", " "), pg.get_by_test_id("pf-deposit").inner_text()[-120:])
    pg.reload(); pg.get_by_test_id("tab-portfolio").click(); pg.get_by_test_id("portfolio-page").get_by_text("Стратегий в портфеле").wait_for(timeout=60000); pg.wait_for_timeout(800)
    check("общий депозит запомнился на сервере", pg.locator("#pf-total-deposit").input_value() == "1000")
    pg.get_by_test_id("pf-deposit").get_by_role("button", name="У каждой свой").click(); pg.wait_for_timeout(1500)
    check("сброс: снова у каждой свой депозит", pg.locator("#pf-total-deposit").input_value() == "" and "депозит из её конфига" in pg.get_by_test_id("pf-deposit").inner_text())
    res_txt = lambda: pg.get_by_test_id("portfolio-page").locator(".card").nth(1).inner_text()
    r_cfg = res_txt()
    pg.get_by_test_id("pf-compound").select_option("off"); pg.wait_for_timeout(2500)
    r_off = res_txt()
    check("портфель: сложный процент выключается сразу для всех — результат пересчитан, выбор виден", r_off != r_cfg and pg.get_by_test_id("pf-compound").input_value() == "off", f"{r_cfg!r} -> {r_off!r}")
    pg.reload(); pg.get_by_test_id("tab-portfolio").click(); pg.get_by_test_id("portfolio-page").get_by_text("Стратегий в портфеле").wait_for(timeout=60000)
    check("выбор сложного процента запомнился на сервере, конфиги не тронуты", pg.get_by_test_id("pf-compound").input_value() == "off" and E2E_DB.find_config(tid, "Переименован")["params"].get("compound", True) is True)
    pg.get_by_test_id("pf-compound").select_option("cfg"); pg.wait_for_timeout(2500)
    check("«как в конфигах» возвращает прежний результат", res_txt() == r_cfg)
    # --- защита портфеля, период, исправленные карточки маржи / просадки
    pt = lambda: pg.get_by_test_id("portfolio-page").inner_text().replace("\u00a0", " ")
    util_card = pg.get_by_test_id("pf-util").inner_text().replace("\u00a0", " ")
    check("портфель: пик занятой маржи — доля БАЛАНСА («% баланса», маржа при балансе), у карточки «?»; депозит и баланс без знака «+»",
          "% баланса" in util_card and "при балансе" in util_card and pg.get_by_test_id("pf-util").locator(".help").count() == 1 and not any(pg.get_by_test_id("portfolio-page").locator(".card").nth(i).locator(".card-value").inner_text().strip().startswith("+") for i in (4, 5)) and "от пика" in pg.get_by_test_id("pf-dd").inner_text(),
          f"util={util_card!r} help={pg.get_by_test_id('pf-util').locator('.help').count()} balance={pg.get_by_test_id('pf-balance').inner_text()!r} dd={pg.get_by_test_id('pf-dd').inner_text()!r}")
    check("портфель: есть строки «Период» и «Защита портфеля» с «?», защита выключена, период — вся история",
          pg.get_by_test_id("pf-period").locator(".help").count() == 1 and pg.get_by_test_id("pf-guards").locator(".help").count() >= 3 and pg.get_by_test_id("pf-cap").input_value() == "" and not pg.get_by_test_id("pf-pause-on").is_checked()
          and "вся история" in pg.get_by_test_id("pf-period-note").inner_text() and pg.get_by_test_id("pf-skipped").count() == 0)
    pf_json = lambda: pg.evaluate("""() => fetch('/api/portfolio', {method: 'POST', headers: {'x-maverick': '1'}}).then(r => r.json()).then(j => ({trades: j.portfolio.trades, total: j.portfolio.total_usd, curve: j.portfolio.curve.map(p => p[0]), period: j.portfolio.period, guards: j.portfolio.guards}))""")
    base_pf = pf_json()
    # лимит маржи: очень маленький — часть входов пропускается, видно в карточке; настройка хранится на сервере
    pg.get_by_test_id("pf-cap").fill("1"); pg.get_by_test_id("pf-guards-apply").click(); pg.get_by_test_id("pf-skipped").wait_for(timeout=15000)
    capped = pf_json()
    check("лимит занятой маржи: часть входов пропущена (карточка «Пропущено защитой»), результат пересчитан", capped["trades"] < base_pf["trades"] and capped["guards"]["margin_cap_pct"] == 1.0 and capped["guards"]["skipped"]["margin"] > 0
          and str(capped["guards"]["skipped_total"]) in pg.get_by_test_id("pf-skipped").inner_text(), f"{base_pf['trades']} -> {capped['trades']}")
    pg.reload(); pg.get_by_test_id("tab-portfolio").click(); pg.get_by_test_id("portfolio-page").get_by_text("Стратегий в портфеле").wait_for(timeout=60000); pg.wait_for_timeout(800)
    check("лимит запомнился на сервере (поле заполнено после перезагрузки)", pg.get_by_test_id("pf-cap").input_value() == "1")
    pg.get_by_test_id("pf-cap").fill(""); pg.get_by_test_id("pf-pause-on").check()
    check("при включении паузы стороны появляются поля (по умолчанию 6 убытков за 24 ч, пауза 24 ч)", pg.get_by_test_id("pf-pause-n").input_value() == "6" and pg.get_by_test_id("pf-pause-w").input_value() == "24" and pg.get_by_test_id("pf-pause-h").input_value() == "24")
    pg.get_by_test_id("pf-pause-n").fill("2"); pg.get_by_test_id("pf-pause-w").fill("48"); pg.get_by_test_id("pf-pause-h").fill("48"); pg.get_by_test_id("pf-guards-apply").click(); pg.get_by_test_id("pf-pauses").wait_for(timeout=15000)
    paused = pf_json()
    check("пауза стороны: сработала в расчёте (карточка «Пауз сторон»), лимит маржи выключен", paused["guards"]["side_pause"] == {"losses": 2, "window_h": 48.0, "pause_h": 48.0} and paused["guards"]["margin_cap_pct"] is None and paused["guards"]["skipped"]["side_pause"] > 0
          and "48" in pg.get_by_test_id("pf-pauses").inner_text(), str(paused["guards"]["skipped"]))
    pg.get_by_test_id("pf-pause-n").fill("0"); pg.get_by_test_id("pf-guards-apply").click(); pg.wait_for_timeout(800)
    check("неверное значение паузы отклоняется с понятной ошибкой, настройка не меняется", pg.locator(".banner.error").count() >= 1 and pf_json()["guards"]["side_pause"]["losses"] == 2)
    pg.get_by_test_id("pf-pause-on").uncheck(); pg.get_by_test_id("pf-guards-apply").click(); pg.wait_for_timeout(2000)
    check("защита выключается: карточек пропусков нет, итог как до включения", pg.get_by_test_id("pf-skipped").count() == 0 and pf_json()["trades"] == base_pf["trades"] and abs(pf_json()["total"] - base_pf["total"]) < 1e-6)
    # период «с даты по дату»
    mid_ms = base_pf["curve"][len(base_pf["curve"]) // 2]
    mid_day = pg.evaluate("(ms) => new Date(ms).toISOString().slice(0, 10)", mid_ms)
    pg.get_by_test_id("pf-date-from").fill(mid_day); pg.wait_for_timeout(2500)
    part = pf_json()
    check("период «с даты»: считаются только позиции с этой даты (сделок меньше, подпись периода, кнопка «Весь период»)", 0 < part["trades"] < base_pf["trades"] and part["period"]["date_from"] == mid_day and mid_day in pg.get_by_test_id("pf-period-note").inner_text()
          and pg.get_by_test_id("pf-period-reset").count() == 1 and min(part["curve"]) >= mid_ms - 86_400_000 * 2, f"{base_pf['trades']} -> {part['trades']}")
    pg.get_by_test_id("pf-date-to").fill(mid_day); pg.wait_for_timeout(2500)
    one_day = pf_json()
    check("период «с даты по дату» (один день): сделок не больше, чем за «с даты»", one_day["trades"] <= part["trades"] and one_day["period"]["date_to"] == mid_day)
    pg.get_by_test_id("pf-date-from").fill("2099-01-01"); pg.wait_for_timeout(1500)
    check("неверный период (начало позже конца) отклоняется с ошибкой, прежний период остался", pg.locator(".banner.error").count() >= 1 and pf_json()["period"]["date_from"] == mid_day)
    pg.get_by_test_id("pf-period-reset").click(); pg.wait_for_timeout(2500)
    back = pf_json()
    check("«Весь период»: итог как до выбора периода", back["period"] is None and back["trades"] == base_pf["trades"] and "вся история" in pg.get_by_test_id("pf-period-note").inner_text() and pg.get_by_test_id("pf-period-reset").count() == 0)
    pg.get_by_test_id("tab-strategies").click(); pg.get_by_test_id("monitor-page").wait_for(timeout=15000)
    # --- добавление конфигов бота через интерфейс (без Telegram)
    pg.locator("[data-testid=mon-card]").first.wait_for(timeout=30000)
    n_cards = lambda: pg.locator("[data-testid=mon-card]").count()
    n0 = n_cards()
    first_id = pg.evaluate("""() => fetch('/api/monitor', {method: 'POST', headers: {'content-type': 'application/json', 'x-maverick': '1'}, body: '{}'}).then(r => r.json()).then(j => j.entries[0].config_id)""")
    exported = pg.evaluate("(id) => fetch('/api/monitor/configs/' + id + '/export', {headers: {'x-maverick': '1'}}).then(r => r.json())", first_id)
    bare = json.dumps({"format": "maverick-config", "version": 1, "tf": exported["tf"], "params": exported["params"]})
    check("добавление конфига: кнопка «➕ Добавить конфиг» со «?», форма свёрнута", pg.get_by_test_id("cfg-add-open").is_visible() and pg.get_by_test_id("cfg-add").locator(".help").count() == 1 and pg.get_by_test_id("cfg-add-text").count() == 0)
    pg.get_by_test_id("cfg-add-open").click()
    check("форма добавления: поле текста, выбор файлов, имя, «заменить»; «Добавить» недоступна без данных", pg.get_by_test_id("cfg-add-text").is_visible() and pg.get_by_test_id("cfg-add-file").count() == 1 and pg.get_by_test_id("cfg-add-name").is_visible()
          and not pg.get_by_test_id("cfg-add-replace").is_checked() and pg.get_by_test_id("cfg-add-submit").is_disabled())
    pg.get_by_test_id("cfg-add-text").fill("это не json"); pg.get_by_test_id("cfg-add-submit").click(); pg.get_by_test_id("cfg-add-result").wait_for(timeout=15000)
    check("неверный текст: понятная ошибка, конфиг не создан, введённое не стёрто", "❌" in pg.get_by_test_id("cfg-add-result").inner_text() and "JSON" in pg.get_by_test_id("cfg-add-result").inner_text() and n_cards() == n0 and pg.get_by_test_id("cfg-add-text").input_value() == "это не json")
    pg.get_by_test_id("cfg-add-text").fill(bare); pg.get_by_test_id("cfg-add-name").fill("Импорт-тест"); pg.get_by_test_id("cfg-add-submit").click()
    pg.locator("[data-testid=mon-card][data-name='Импорт-тест']").wait_for(timeout=30000)
    added = E2E_DB.find_config(tid, "Импорт-тест")
    check("конфиг добавлен через сайт: карточка в списке, запись у пользователя, форма очищена, автомод выключен",
          "➕ добавлен" in pg.get_by_test_id("cfg-add-result").inner_text() and n_cards() == n0 + 1 and added is not None and added["params"]["sl_pct"] == exported["params"]["sl_pct"] and pg.get_by_test_id("cfg-add-text").input_value() == ""
          and not any(c.get_by_test_id("mon-auto").locator("input").nth(0).is_checked() for c in pg.locator("[data-testid=mon-card][data-name='Импорт-тест']").all()))
    pg.get_by_test_id("cfg-add-text").fill(bare); pg.get_by_test_id("cfg-add-name").fill("Импорт-тест"); pg.get_by_test_id("cfg-add-submit").click()
    pg.locator("[data-testid=mon-card][data-name='Импорт-тест 2']").wait_for(timeout=30000)
    check("то же имя без «заменить»: новый конфиг получает номер, старый не тронут", n_cards() == n0 + 2 and E2E_DB.find_config(tid, "Импорт-тест")["id"] == added["id"])
    E2E_DB.update_config(added["id"], baseline=True, last_ts=777)
    pg.get_by_test_id("cfg-add-text").fill(json.dumps({"format": "maverick-config", "tf": exported["tf"], "params": {**exported["params"], "sl_pct": 33}})); pg.get_by_test_id("cfg-add-name").fill("Импорт-тест")
    pg.get_by_test_id("cfg-add-replace").check(); pg.once("dialog", lambda d: d.accept()); pg.get_by_test_id("cfg-add-submit").click()
    pg.get_by_test_id("cfg-add-result").get_by_text("♻️ заменён").wait_for(timeout=30000)
    rep = E2E_DB.find_config(tid, "Импорт-тест")
    check("«заменить»: конфиг с тем же именем перезаписан (параметры новые, состояние расчёта сброшено), новых карточек нет", rep["id"] == added["id"] and rep["params"]["sl_pct"] == 33 and not rep["baseline"] and n_cards() == n0 + 2)
    pg.get_by_test_id("cfg-add-replace").uncheck()
    pg.get_by_test_id("cfg-add-file").set_input_files([{"name": "my-strategy.json", "mimeType": "application/json", "buffer": bare.encode()},
                                                         {"name": "maverick-config_2.json", "mimeType": "application/json", "buffer": json.dumps({"name": "Из второго файла", "params": exported["params"]}).encode()}])
    pg.get_by_test_id("cfg-add-files").wait_for(timeout=5000); pg.get_by_test_id("cfg-add-submit").click()
    pg.locator("[data-testid=mon-card][data-name='Из второго файла']").wait_for(timeout=30000)
    check("несколько файлов за раз: имя берётся из имени файла или из поля name внутри", pg.locator("[data-testid=mon-card][data-name='my-strategy']").count() == 1 and n_cards() == n0 + 4 and pg.get_by_test_id("cfg-add-files").count() == 0)
    pg.get_by_test_id("cfg-add-text").fill(json.dumps({"configs": [{"name": "Пакет-1", "params": exported["params"]}, {"name": "Пакет-плохой", "params": {**exported["params"], "sl_pct": -5}}]})); pg.get_by_test_id("cfg-add-submit").click()
    pg.locator("[data-testid=mon-card][data-name='Пакет-1']").wait_for(timeout=30000)
    check("пакет: хороший конфиг принят, плохой назван с причиной", "Пакет-плохой" in pg.get_by_test_id("cfg-add-result").inner_text() and "❌" in pg.get_by_test_id("cfg-add-result").inner_text() and E2E_DB.find_config(tid, "Пакет-плохой") is None)
    # со страницы бэктеста: «➕ В мониторинг» кладёт текущие параметры как конфиг
    pg.get_by_test_id("nav-backtest").click(); pg.wait_for_selector("table.trades tbody tr", timeout=30000)
    pg.once("dialog", lambda d: d.accept("Из бэктеста")); pg.get_by_test_id("cfg-to-monitor").click()
    pg.locator(".src-info", has_text="Добавлено в мониторинг").wait_for(timeout=30000)
    fb = E2E_DB.find_config(tid, "Из бэктеста")
    check("страница бэктеста: «➕ В мониторинг» добавляет текущие параметры конфигом бота (без периода дат)", fb is not None and fb["params"].get("date_from") is None and fb["params"].get("date_to") is None and fb["params"]["symbol"])
    for nm in ("Импорт-тест", "Импорт-тест 2", "my-strategy", "Из второго файла", "Пакет-1", "Из бэктеста"):
        c_ = E2E_DB.find_config(tid, nm)
        if c_:
            E2E_DB.remove_config(c_["id"])
    pg.get_by_test_id("nav-monitor").click(); pg.get_by_test_id("monitor-page").wait_for(timeout=15000)
    pg.locator("[data-testid=mon-card]").first.wait_for(timeout=30000)
    check("после проверки тестовые конфиги убраны, остальное на месте", n_cards() == n0 and all(E2E_DB.find_config(tid, nm) is None for nm in ("Импорт-тест", "Импорт-тест 2", "my-strategy", "Из второго файла", "Пакет-1", "Из бэктеста")))
    pg.get_by_test_id("nav-backtest").click(); pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(500)
    check("возврат к бэктесту: параметры на месте, мониторинг не загружен", pg.locator("aside.params").is_visible() and pg.get_by_test_id("monitor-page").count() == 0 and not pg.url.endswith("monitor.html"))

    # --- подсказки «?»
    # раскрываем свёрнутые секции и включаем фильтры, чтобы увидеть все поля
    for title in ("Фильтр: остывание метрик", "Фильтр: ликвидации закончились", "Период"):
        btn = pg.get_by_role("button", name=title)
        if "▸" in btn.inner_text():
            btn.click()
    field(pg, "Режим").first.locator("select").select_option("drop")     # режим фильтра остывания: открывает поля метрики и порога
    field(pg, "включить").locator("input").check()                       # фильтр ликвидаций: показывает его поля
    fields = pg.locator("aside.params label.field")
    n_fields = fields.count()
    no_help = [fields.nth(i).inner_text().strip().split("\n")[0] for i in range(n_fields) if fields.nth(i).locator(".help").count() == 0]
    check("у КАЖДОГО параметра в панели есть «?»", n_fields >= 20 and not no_help, f"полей {n_fields}, без подсказки: {no_help}")
    groups = pg.locator("aside.params .group-head")
    no_group_help = [groups.nth(i).inner_text().strip() for i in range(groups.count())
                     if groups.nth(i).locator(".help").count() == 0 and groups.nth(i).inner_text().strip() not in ("▾ Данные", "▾ Режим")]
    check("у групп параметров и фильтров есть «?»", not no_group_help, str(no_group_help))
    for label in ("Подтверждение", "Стоп-лосс", "Источник метрик", "Актив"):
        h = field(pg, label).locator(".help").first
        h.hover()
        pg.wait_for_timeout(200)
        tip = pg.locator(".tooltip")
        box = tip.bounding_box() if tip.count() else None
        vp = pg.viewport_size
        ok = bool(box) and len(tip.inner_text()) > 40 and box["x"] >= 0 and box["y"] >= 0 and box["x"] + box["width"] <= vp["width"] and box["y"] + box["height"] <= vp["height"]
        check(f"подсказка «{label}» показывается целиком", ok, (tip.inner_text()[:50] if tip.count() else "нет"))
        pg.mouse.move(5, 5)
        pg.wait_for_timeout(100)
    check("подсказка скрывается", pg.locator(".tooltip").count() == 0)
    pg.locator(".chart-bar .seg").locator("xpath=following-sibling::*[contains(@class,'help')][1]").hover()
    pg.wait_for_timeout(200)
    check("подсказка у переключателя ТФ", pg.locator(".tooltip").count() == 1 and "Авто" in pg.locator(".tooltip").inner_text())

    # --- несколько пользователей: у каждого свои настройки, данные общие
    pg.mouse.move(5, 5)
    num(pg, "Стоп-лосс").first.fill("5")
    pg.get_by_role("button", name="Запустить").click(); pg.wait_for_timeout(3000)
    pg.wait_for_timeout(1500)                                        # состояние сохраняется с задержкой 600 мс
    rows_before = pg.locator("table.trades tbody tr").count()
    pg.locator("[data-testid=user-button]").click()
    check("в меню пользователя: Telegram не привязан, есть кнопка привязки", "не привязан" in pg.locator("[data-testid=user-pop]").inner_text() and pg.get_by_role("button", name="Привязать Telegram").count() == 1)
    pg.get_by_role("button", name="Привязать Telegram").click(); pg.wait_for_selector(".link-code code", timeout=5000)
    code_txt = pg.locator(".link-code code").inner_text()
    check("показан одноразовый код для команды /link", code_txt.startswith("/link ") and len(code_txt.split()[1]) == 8, code_txt)
    pg.get_by_test_id("logout").click()
    pg.wait_for_selector("form.login-card", timeout=10000)
    check("после выхода снова форма логина, API закрыт", pg.locator("table.trades").count() == 0 and pg.evaluate("fetch('/api/ui-state').then(r => r.status)") == 401)
    pg.get_by_label("Логин").fill("second"); pg.get_by_label("Пароль").fill(USER_PASS)
    pg.get_by_role("button", name="Войти").click()
    pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(1200)
    check("второй пользователь: свои настройки (стоп по умолчанию 2), те же общие данные", num(pg, "Стоп-лосс").first.input_value() == "2" and pg.locator("table.trades tbody tr").count() > 0)
    check("второй пользователь не видит чужих сохранённых прогонов", "Пока ничего не сохранено" in pg.get_by_test_id("runs-panel").inner_text())
    pg.get_by_test_id("user-button").click(); pg.get_by_test_id("logout").click()
    pg.wait_for_selector("form.login-card", timeout=10000)
    pg.get_by_label("Логин").fill("tester"); pg.get_by_label("Пароль").fill(USER_PASS)
    pg.get_by_role("button", name="Войти").click()
    pg.wait_for_selector("table.trades tbody tr", timeout=30000); pg.wait_for_timeout(1200)
    check("первый пользователь после повторного входа: подгружены его последние настройки", num(pg, "Стоп-лосс").first.input_value() == "5" and pg.locator("table.trades tbody tr").count() == rows_before)
    pg.reload(); pg.wait_for_selector("table.trades tbody tr", timeout=30000)
    check("сессия переживает перезагрузку страницы (без повторного ввода пароля)", num(pg, "Стоп-лосс").first.input_value() == "5")


def write_platform(path):
    """Файл индикаторов режима PLATFORM в формате настоящего: 30-минутные Delta Index и Deep Scalp по BTC на 150 дней (время — закрытие свечи)."""
    random.seed(7)
    t0 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    di, ds = 0.0, 1.2
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["exchange", "symbol", "open_price", "low_price", "high_price", "close_price", "timeframe", "indicator", "datetime", "value"])
        for k in range(1, 150 * 48):
            di = 0.9 * di + random.gauss(0, 30)
            ds = 0.8 * ds + 0.24 + random.gauss(0, 0.25)
            when = datetime.fromtimestamp(t0 + k * 1800, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            for name, v in (("deep scalp", ds), ("delta index", di)):
                w.writerow(["binance", "btc", 1, 1, 1, 1, "30m", name, when, round(v, 4)])


def platform_scenario(pg, tmp):
    """Режим входа PLATFORM: файл кладут на сервер, страница его подхватывает; только бэктест."""
    mode = pg.get_by_test_id("entry-mode")
    rows = pg.locator("table.trades tbody tr")
    head = lambda: pg.locator("table.trades thead th").all_inner_texts()
    run = lambda: (pg.get_by_role("button", name="Запустить").click(), pg.wait_for_timeout(3500))
    liq_section = pg.get_by_role("button", name="Фильтр: ликвидации закончились")
    if "▸" in liq_section.inner_text():
        liq_section.click()
    field(pg, "включить").locator("input").check()                       # фильтр по ликвидациям: в файле PLATFORM их нет
    mode.select_option("platform")
    pg.get_by_test_id("platform-empty").wait_for(timeout=15000)
    check("включённый фильтр ликвидаций: их источник перенесён из прежнего режима в «Ликвидации из»", field(pg, "Ликвидации из").locator("select").input_value() == "binance")
    check("PLATFORM без файла: сказано, куда его положить; источника метрик и порогов Local/Global нет",
          "btc_indicators.csv" in pg.get_by_test_id("platform-empty").inner_text() and field(pg, "Источник метрик").count() == 0 and field(pg, "Local ≥").count() == 0 and field(pg, "Global ≥").count() == 0)
    write_platform(tmp / "btc_indicators.csv")
    pg.get_by_role("button", name="проверить снова").click()
    pg.get_by_test_id("platform-tf").wait_for(timeout=15000)
    pg.get_by_test_id("platform-tf").select_option("30m")
    info = pg.get_by_test_id("platform-info").inner_text()
    check("файл, положенный на сервер, подхватился без перезапуска: биржа, таймфрейм, сколько значений", pg.get_by_test_id("platform-exchange").input_value() == "binance" and "значений" in info and pg.get_by_test_id("platform-empty").count() == 0, info)
    check("пороги — Delta Index и Scalp; топ-коинов и сводки DG/DL/DS нет", field(pg, "Delta Index ≥").count() == 1 and field(pg, "Delta Index ≤").count() == 1
          and pg.get_by_role("button", name="Топ-коины").count() == 0 and pg.get_by_test_id("metrics-bar").count() == 0)
    fields = pg.locator("aside.params label.field")
    no_help = [fields.nth(i).inner_text().split("\n")[0] for i in range(fields.count()) if fields.nth(i).locator(".help").count() == 0]
    check("у каждого поля режима PLATFORM есть «?»", not no_help, str(no_help))
    metric = field(pg, "Метрика").first.locator("select")
    check("метрика: обе или одна из двух", metric.locator("option").all_inner_texts() == ["Delta Index и Scalp", "только Delta Index", "только Scalp"])
    num(pg, "Подтверждение").fill("1")
    run()
    both = rows.count()
    check("расчёт по обеим метрикам: сделки есть, в таблице Delta Index и Scalp без Global", both > 0 and "Delta Index" in head() and "Global" not in head() and "Local" not in head(), f"{both} {head()}")
    check("в шапке — чем посчитано", "PLATFORM binance 30m" in pg.get_by_test_id("platform-chip").inner_text())
    with pg.expect_download() as dl:
        pg.get_by_test_id("export-csv").click()
    cols = Path(dl.value.path()).read_text("utf-8-sig").split("\n")[0].strip().split(",")
    check("CSV: на месте Deep Local — колонка delta_index", "delta_index" in cols and "dl" not in cols and "ds" in cols, str(cols))
    wf = pg.get_by_test_id("wf-panel")
    params = wf.locator("select").first.locator("option").all_inner_texts()
    wf.get_by_role("button", name="Проверить").click()
    wf.locator("[data-testid=wf-verdict], .bad-text").first.wait_for(timeout=60000)
    check("walk-forward подбирает пороги Delta Index и Scalp и отвечает вердиктом", "DI для лонга (≥)" in params and not any(x.startswith(("DL", "DG")) for x in params) and wf.get_by_test_id("wf-folds").count() == 1, f"{params} {wf.inner_text()[:200]}")
    rows.nth(0).click()
    pg.wait_for_timeout(2000)
    check("в сведениях о сделке — DI и DS", "DI " in pg.locator(".sel-info").inner_text() and "DL " not in pg.locator(".sel-info").inner_text(), pg.locator(".sel-info").inner_text())
    if os.environ.get("PLATFORM_SHOT"):
        pg.screenshot(path=os.environ["PLATFORM_SHOT"])
    signals = lambda: pg.evaluate("""() => fetch('/api/backtest', {method:'POST', headers:{'content-type':'application/json','x-maverick':'1'}, body: JSON.stringify({entry_mode:'platform', platform_tf:'30m', confirm:1})}).then(r => r.json()).then(j => j.signals.length)""")
    n_both = signals()
    res = {}
    for value in ("local", "scalp"):
        metric.select_option(value)
        run()
        res[value] = (rows.count(), pg.locator(".card-value").first.inner_text())
    check("«только Delta Index» и «только Scalp» считаются и различаются", res["local"][0] > 0 and res["scalp"][0] > 0 and res["local"] != res["scalp"] and n_both > 0, f"{both} {res}")
    metric.select_option("")
    pg.wait_for_timeout(1500)
    pg.reload()
    pg.wait_for_selector("table.trades tbody tr", timeout=30000)
    pg.wait_for_timeout(1500)
    check("режим, таймфрейм и пороги запомнились", mode.input_value() == "platform" and pg.get_by_test_id("platform-tf").input_value() == "30m" and num(pg, "Delta Index ≥").input_value() == "70")
    asset = field(pg, "Актив").locator("select")
    asset.select_option("ETH/USDT:USDT")
    pg.wait_for_timeout(3500)
    check("смена актива оставляет режим PLATFORM и считает на его свечах", mode.input_value() == "platform" and rows.count() > 0 and float(rows.nth(0).locator("td").nth(3).inner_text().replace("\xa0", "").replace(" ", "").replace(",", ".")) < 20000)
    asset.select_option("BTC/USDT:USDT")
    pg.wait_for_timeout(3000)
    mode.select_option("deep")
    run()
    check("обратно в «Deep»: источник метрик, Local и Global на месте", field(pg, "Источник метрик").count() == 1 and field(pg, "Local ≥").count() == 1 and field(pg, "Global ≥").count() == 1 and "Local" in head() and pg.get_by_test_id("platform-chip").count() == 0)


E2E_DB = None


def main():
    global E2E_DB
    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="maverick-e2e-"))
    procs = []
    try:
        make_demo(tmp)
        sys.path.insert(0, str(ROOT / "backend"))
        from app.db import Database
        db = Database(tmp / "e2e.db")
        E2E_DB = db
        tester = db.add_user("tester", USER_PASS)
        db.add_user("second", USER_PASS)
        # конфиг бота с далёкими тейками/стопом: позиция остаётся открытой до конца данных — есть что мониторить
        db.add_config(tester["id"], "Мониторинг-тест", {"source": "binance", "symbol": "BTC/USDT:USDT", "side": "long", "confirm": 2, "tps": [{"pct": 80, "share": 50}, {"pct": 90, "share": 50}],
                                                         "sl_pct": 60, "deposit": 10000, "trade_pct": 10, "leverage": 5})
        db.add_config(tester["id"], "Скальп-ждёт", {"source": "binance", "symbol": "BTC/USDT:USDT", "side": "long", "confirm": 2, "cool_drop": 5.0, "tps": [{"pct": 4, "share": 100}], "sl_pct": 2})
        pz, _ = db.add_config(tester["id"], "Пауза-тест", {"source": "binance", "symbol": "BTC/USDT:USDT", "side": "both", "confirm": 4, "tps": [{"pct": 6, "share": 100}], "sl_pct": 2})
        db.update_config(pz["id"], paused=True, baseline=True)
        db.add_config(tester["id"], "Удалить-меня", {"source": "binance", "symbol": "BTC/USDT:USDT", "side": "short", "confirm": 4, "tps": [{"pct": 6, "share": 100}], "sl_pct": 2})
        if not (ROOT / "frontend" / "dist" / "index.html").exists():
            sys.exit("Сначала соберите фронтенд: (cd frontend && npm ci && npm run build)")
        bp, fp = free_port(), free_port()
        env = dict(os.environ, SOURCES="coinbase,binance", SOURCE_DEFAULT="binance", SOURCE_COINBASE_LABEL="Coinbase Maverick",
                   SOURCE_COINBASE_FILE=str(tmp / "history_cb.csv"), SOURCE_BINANCE_LABEL="Binance Maverick",
                   SOURCE_BINANCE_FILE=str(tmp / "history_bn.csv"), CACHE_DIR=str(tmp / "cache"), LIQ_SOURCE="", HISTORY_FILE="", SYMBOLS="BTC/USDT:USDT,ETH/USDT:USDT", SYMBOL_DEFAULT="BTC/USDT:USDT",
                   STATE_FILE=str(tmp / "ui_state.json"), ASSETS_FILE=str(tmp / "assets.json"), DB_FILE=str(tmp / "e2e.db"), AUTH_ENABLED="true", SIGNALBOT_USERNAME="demo_bot",
                   LOCAL_MIN="1.85", SCALP_MIN="1.25", CONFIRM="4", TP_PCT="6", SL_PCT="2", SIDE="both", ONLY="", COOL_DROP="",
                   COOL_DECLINES="", LIQ_HOURS="", COOLDOWN_H="0", FEE="0.0005", SLIPPAGE="0", ORDER_SIZE="0.1",
                   TOP_ENABLED="false", TOP_SIDES="long", TOP_TP_LEVELS="", TOP_TP_PCT="5", TOP_SL_PCT="3", TOP_SIZE_USD="100", TOP_FEE="0.0005",
                   HISTORY_SYNC="false", HISTORY_SYNC_MIN="600", HISTORY_SYNC_AT="", CANDLES_SYNC="false", TOP_SLIPPAGE="0", TOP_DAYS="3", TOP_MIN_VALUE="0", TOP_BE_AFTER_TP1="",
                   VITE_PROXY_TARGET=f"http://127.0.0.1:{bp}", VITE_PORT=str(fp), BLOFIN_API_URL="http://127.0.0.1:9")
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "server:app", "--app-dir", str(ROOT / "e2e"), "--port", str(bp),
                                       "--log-level", "warning"], cwd=ROOT / "backend", env=env, start_new_session=True))
        procs.append(subprocess.Popen(["npx", "vite", "preview", "--host", "127.0.0.1", "--port", str(fp), "--strictPort"],
                                      cwd=ROOT / "frontend", env=env, stdout=subprocess.DEVNULL, start_new_session=True))
        wait_http(f"http://127.0.0.1:{bp}/api/health")
        wait_http(f"http://127.0.0.1:{fp}/")
        errors = []
        with sync_playwright() as p:
            chrome = os.getenv("CHROME_PATH")
            b = p.chromium.launch(executable_path=chrome, args=["--no-sandbox"]) if chrome else p.chromium.launch(args=["--no-sandbox"])
            pg = b.new_page(viewport={"width": 1700, "height": 1000})
            pg.on("console", lambda m: errors.append(f"после «{STEP[0]}»: {m.type}: {m.text}") if m.type in ("error", "warning") else None)
            pg.on("pageerror", lambda e: errors.append(f"после «{STEP[0]}»: pageerror: {e}\n{(getattr(e, 'stack', '') or '')[:700]}"))
            scenario(pg, f"http://127.0.0.1:{fp}", f"http://127.0.0.1:{fp}/api/ui-state")
            platform_scenario(pg, tmp)
            expected = [e for e in errors if "status of 422" in e]      # браузер логирует отказ API: две намеренно неверные попытки добавить актив, запрос «только Global» без порогов и доля входа больше 100%
            other = [e for e in errors if e not in expected and "status of 401" not in e]      # 401 — проверки доступа без входа и неверный пароль (намеренно)
            check("в консоли браузера нет неожиданных ошибок", not other and len(expected) == 16, f"ожидаемых 422: {len(expected)}\n" + "\n".join(other)[:3000])
            b.close()
    finally:
        for pr in procs:                      # npx запускает node дочерним процессом — гасим всю группу, иначе он остаётся висеть
            try:
                os.killpg(pr.pid, 15)
            except OSError:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nИТОГ:", "все проверки прошли" if not fails else f"упало: {fails}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
