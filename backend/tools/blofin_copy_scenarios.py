"""Полный прогон сценариев BloFin Copy Trading на НАСТОЯЩЕМ счёте лидера — через тот же адаптер, которым торгует бот: лонг и шорт вместе, две позиции в одну сторону, стоп и тейки,
перенос стопа, снятие тейка, частичное закрытие, защита уже открытой позиции, лимитный вход. После каждого шага данные биржи читаются напрямую (сырые ответы) и сверяются с тем, что должно быть.

Ключи берутся из переменных окружения (не из аргументов — они не попадают в историю команд и в чат):

    export BLOFIN_KEY=...  BLOFIN_SECRET=...  BLOFIN_PASSPHRASE=...
    cd backend
    python -m tools.blofin_copy_scenarios --list            # какие есть сценарии
    python -m tools.blofin_copy_scenarios                   # все сценарии на BTC-USDT (нужно набрать «yes»)
    python -m tools.blofin_copy_scenarios --inst XAU-USDT --only single_long,same_side

ВНИМАНИЕ: сделки РЕАЛЬНЫЕ (минимальный размер, плечо из --leverage) и их копируют подписчики лидера. По контракту не должно быть ни позиций, ни ордеров — иначе скрипт не начнёт
(закрытие по стороне задело бы чужие позиции). Пока он работает, не открывайте позиции по этому контракту вручную. Каждый сценарий в конце убирает за собой: снимает TP/SL, закрывает
позиции и снимает ордера, появившиеся за время прогона; в конце прогона состояние счёта проверяется ещё раз.

Вывод (в нём нет ни ключа, ни секрета, ни passphrase) можно присылать целиком; полный журнал запросов и ответов пишется в файл --log (по умолчанию blofin_copy_scenarios.log).
"""
import argparse
import json
import os
import sys
import time
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlsplit

from app.blofin import _requests_transport, round_step, text_num
from app.blofin_copy import BlofinCopyAdapter
from tools.blofin_copy_probe import CP, Probe, rows_of

SCENARIOS = [
    ("single_long", "Лонг со стопом и двумя тейками", False),
    ("single_short", "Шорт со стопом и двумя тейками", False),
    ("both_sides", "Лонг и шорт одновременно по одному контракту", True),
    ("same_side", "Две позиции в одну сторону: у каждой свой стоп и тейки", False),
    ("cancel_take", "Снятие одного тейка (остальная защита остаётся)", False),
    ("move_stop", "Перенос стопа (set_stop и own_stop), тейки сохраняются", False),
    ("partial", "Частичное закрытие по доле и по объёму", False),
    ("protect", "Защита уже открытой позиции без стопа", False),
    ("limit", "Лимитный вход далеко от рынка: состояние и отмена", False),
]


def dec(x, default=None):
    try:
        return Decimal(str(x)) if x not in (None, "") else default
    except Exception:                                                                     # noqa: BLE001 — нечисловое поле биржи
        return default


def compact(obj, limit=900):
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
    return text if len(text) <= limit else text[:limit] + "…"


class Recorder:
    """Обёртка над транспортом: помнит запросы и ответы. Заголовки не сохраняются — в них ключ и подпись."""

    def __init__(self, inner=None):
        self.inner, self.log = inner or _requests_transport, []

    def __call__(self, method, url, headers, body, timeout):
        parts = urlsplit(url)
        item = {"method": method, "path": parts.path + (f"?{parts.query}" if parts.query else ""), "body": body or "", "status": None, "payload": None}
        self.log.append(item)
        try:
            status, payload, hdrs = self.inner(method, url, headers, body, timeout)
        except Exception as e:                                                            # noqa: BLE001 — сбой сети в журнал и дальше вызывающему
            item["payload"] = f"сбой запроса: {type(e).__name__}: {e}"
            raise
        item["status"], item["payload"] = status, payload
        return status, payload, hdrs


def show_exchange(x, limit=1400):
    text = x["payload"] if isinstance(x["payload"], str) else compact(x["payload"], limit)
    return f"{x['method']} {x['path']}" + (f"   тело: {x['body']}" if x["body"] else "") + f"\n      -> HTTP {x['status']} {text}"


def build(key, secret, passphrase, base_url=None, transport=None, sleep=time.sleep):
    """-> (запись обмена, адаптер бота, «сырой» читатель). Адаптер и читатель ходят через одну запись: в журнале видно всё."""
    rec = Recorder(transport)
    ad = BlofinCopyAdapter(key, secret, "live", passphrase=passphrase, base_url=base_url, transport=rec, sleep=sleep)
    return rec, ad, Probe(key, secret, passphrase, base_url=base_url, transport=rec, out=lambda *_: None)


class Run:
    def __init__(self, ad, probe, rec, inst="BTC-USDT", usd=None, lev=5, out=print, sleep=time.sleep):
        self.ad, self.p, self.rec, self.inst, self.out, self.sleep = ad, probe, rec, inst, out, sleep
        self.sym = f"{inst.split('-')[0]}/USDT:USDT"
        self.usd, self.lev = usd, max(1, int(lev))
        self.results, self.notes, self.cur = [], [], None
        self.base_pos, self.base_ord = set(), set()
        self.hedge = False

    # ---------- проверки и вывод ----------
    def check(self, ok, text, detail=None):
        ok = bool(ok)
        self.cur["checks"].append({"ok": ok, "text": text, "detail": detail})
        self.out(f"   {'✅' if ok else '❌'} {text}" + (f"\n        факт: {detail}" if detail is not None and not ok else ""))
        return ok

    def observe(self, text):
        self.notes.append(f"{self.cur['title'] if self.cur else ''}: {text}")
        self.out(f"   ℹ️  {text}")

    def show(self, title, obj):
        self.out(f"   📋 {title}: {compact(obj)}")

    def wait(self, fn, tries=6, delay=0.5):
        """Биржа отражает операции не мгновенно: повторяем чтение, пока условие не выполнится (но не вечно)."""
        val = fn()
        for _ in range(tries - 1):
            if val:
                break
            self.sleep(delay)
            val = fn()
        return val

    # ---------- сырые данные биржи ----------
    def read(self, title, path, params):
        status, payload = self.p.call(title, "GET", path, params)
        good = status == 200 and isinstance(payload, dict) and str(payload.get("code")) == "0"
        return good, rows_of(payload) if good else []

    def positions_raw(self):
        """Открытые (availablePositions != 0) позиции контракта: строки positions-by-order как есть."""
        good, rows = self.read("позиции", f"{CP}/account/positions-by-order", {"instId": self.inst, "limit": "20"})
        return [r for r in rows if (dec(r.get("availablePositions"), None) or dec(r.get("positions"), Decimal(0))) != 0]

    def orders_raw(self):
        return self.read("ордера", f"{CP}/trade/orders-pending", {"instId": self.inst})[1]

    def pos(self, oid):
        return next((r for r in self.positions_raw() if str(r.get("orderId")) == str(oid)), None)

    @staticmethod
    def contracts_of(row):
        return abs(dec(row.get("availablePositions"), None) or dec(row.get("positions"), Decimal(0)))

    @staticmethod
    def side_of(row):
        ps = str(row.get("positionSide") or "net").lower()
        if ps in ("long", "short"):
            return ps
        return "long" if (dec(row.get("availablePositions"), None) or dec(row.get("positions"), Decimal(0))) > 0 else "short"

    def tpsl(self, oid):
        """TP/SL позиции как (вид, цена, размер): вид sl / tp; размер None — не прочитался. Запись с обоими триггерами даёт две строки."""
        out = []
        for r in self.read("TP/SL позиции", f"{CP}/trade/pending-tpsl-by-order", {"orderId": str(oid)})[1]:
            if str(r.get("state") or "live") not in ("live", "effective"):
                continue
            for kind, k in (("sl", "slTriggerPrice"), ("tp", "tpTriggerPrice")):
                px = dec(r.get(k))
                if px and px > 0:
                    out.append((kind, px, dec(r.get("size"))))
        return sorted(out, key=lambda v: (v[0], v[1]))

    def tpsl_raw(self, oid):
        return self.read("TP/SL позиции", f"{CP}/trade/pending-tpsl-by-order", {"orderId": str(oid)})[1]

    # ---------- уровни и размеры ----------
    def levels(self, side, k=1.0):
        """Стоп и два тейка относительно цены: стоп не дальше половины пути до ликвидации (0,5/плечо), тейки далеко (+5 % и +10 % × k) — за минуты не сработают."""
        d = 1 if side == "long" else -1
        mark, tick = self.mark, self.tick
        stop_dist, k = Decimal(str(min(0.10, 0.5 / self.lev))), Decimal(str(k))
        rnd = lambda x: round_step(x, tick, ROUND_HALF_UP)                                # noqa: E731
        return {"stop": rnd(mark * (1 - d * stop_dist * k)), "takes": [rnd(mark * (1 + d * Decimal("0.05") * k)), rnd(mark * (1 + d * Decimal("0.10") * k))]}

    def near(self, a, b):
        return a is not None and b is not None and abs(Decimal(a) - Decimal(b)) <= self.tick

    def same_prices(self, got, want):
        got, want = sorted(Decimal(x) for x in got), sorted(Decimal(x) for x in want)
        return len(got) == len(want) and all(self.near(g, w) for g, w in zip(got, want))

    def takes_arg(self, lv):
        return [(float(lv["takes"][0]), 50), (float(lv["takes"][1]), 50)]

    def open(self, how, side, lv=None, protected=True):
        """Вход через адаптер. -> (ответ адаптера, id позиции). Без protected позиция открывается без стопа и тейков."""
        fn = {"market": self.ad.open_market, "own": self.ad.open_own}[how]
        res = fn(self.sym, side, self.usd, self.lev, stop=float(lv["stop"]) if (lv and protected) else None, takes=self.takes_arg(lv) if (lv and protected) else None)
        oid = str(res.get("entry_order") or "")
        self.check(res.get("status") == "sent" and oid, f"вход {side} выполнен (id позиции {oid or '—'})", res)
        return res, oid

    def check_protection(self, oid, lv, label):
        """Стоп и тейки позиции на бирже совпадают с lv. -> список (вид, цена, размер)."""
        view = self.wait(lambda: self.tpsl(oid))
        shown = [(k, text_num(px), None if sz is None else text_num(sz)) for k, px, sz in view]
        stops, takes = [v[1] for v in view if v[0] == "sl"], [v[1] for v in view if v[0] == "tp"]
        self.check(len(stops) == 1 and self.near(stops[0], lv["stop"]), f"{label}: на бирже один стоп по {text_num(lv['stop'])}", shown)
        self.check(self.same_prices(takes, lv["takes"]), f"{label}: на бирже тейки по {', '.join(text_num(t) for t in lv['takes'])}", shown)
        return view

    def closed(self, oid, label):
        gone = self.wait(lambda: self.pos(oid) is None)
        self.check(gone, f"{label}: позиции больше нет на бирже", self.pos(oid))
        left = self.wait(lambda: not self.tpsl(oid))
        self.check(left, f"{label}: записей TP/SL у закрытой позиции не осталось", self.tpsl(oid))

    # ---------- подготовка ----------
    def prepare(self, confirm):
        """-> 0 — можно начинать; иначе код выхода."""
        out, ad = self.out, self.ad
        try:
            m = ad._market(self.sym)
            spec = ad._spec(m)
            self.mark = Decimal(str(ad._mark(m)))
            self.hedge = ad.hedge
        except Exception as e:                                                            # noqa: BLE001
            out(f"Не удалось прочитать контракт {self.inst} ({e}) — дальше не иду.")
            return 1
        self.tick, self.cv, self.lot, self.min = spec["tick"], spec["cv"], spec["lot"], spec["min"]
        lot_usd = float(self.lot * self.cv * self.mark)
        floor_usd = float(max(self.min, self.lot) * self.cv * self.mark)
        need = floor_usd * 3.1                                                           # три лота: тейки 50/50 и частичное закрытие
        if self.usd is None:
            self.usd = round(floor_usd * 3.5, 2)
        if self.usd < need:
            out(f"Объём {self.usd} $ слишком мал: сценариям нужно минимум 3 минимальных лота ≈ {need:.2f} $ (один лот ≈ {lot_usd:.2f} $). Увеличьте --usd.")
            return 2
        if self.usd > ad.max_usd:
            out(f"Объём {self.usd} $ больше предохранителя TRADE_MAX_USD={ad.max_usd:g} $.")
            return 2
        before, orders = self.positions_raw(), self.orders_raw()
        if before or orders:
            out(f"По {self.inst} уже есть {len(before)} позиций и {len(orders)} ордеров — скрипт не начнёт: закрытие по стороне задело бы их. Возьмите другой контракт (--inst) или закройте их.")
            return 2
        try:
            free = ad.account().get("free")
        except Exception as e:                                                            # noqa: BLE001
            free = None
            out(f"Баланс не прочитался ({e}) — не проверяю, хватит ли маржи.")
        margin = 3 * self.usd / self.lev
        if free is not None and free < margin:
            out(f"Свободно {free:g} $, а по сценариям понадобится ≈ {margin:.2f} $ маржи (до двух позиций сразу, {self.usd} $ на каждую при плече {self.lev}x). Уменьшите --usd или поднимите --leverage.")
            return 2
        out(f"Режим позиций: {'Long/Short (лонг и шорт независимы)' if self.hedge else 'нетто (одна позиция на контракт, лонг + шорт одновременно невозможны)'}.\n"
            f"Контракт {self.inst}: цена {self.mark}, шаг цены {self.tick}, мин. размер {self.min}, лот {self.lot}; позиция на {self.usd} $ ≈ {float(self.usd / float(self.mark) / float(self.cv)):.2f} контр., плечо {self.lev}x.")
        if not confirm(f"Будут открыты и закрыты РЕАЛЬНЫЕ позиции по {self.inst} (по {self.usd} $, плечо {self.lev}x), подписчики лидера скопируют их. Продолжить?"):
            out("Отменено: ничего не отправлялось.")
            return 3
        return 0

    # ---------- уборка ----------
    def cleanup(self):
        """Независимо от адаптера (прямыми запросами): всё, что появилось на контракте за время прогона — TP/SL снять, позицию закрыть, ордер отменить. -> описание того, что осталось."""
        for attempt in range(2):
            try:
                for row in self.positions_raw():
                    oid = str(row.get("orderId"))
                    self.p.call("уборка: снять TP/SL", "POST", f"{CP}/trade/cancel-tpsl-by-order", body={"orderId": oid})
                    self.p.call("уборка: закрыть позицию", "POST", f"{CP}/trade/close-position-by-order", body={"orderId": oid, "size": text_num(self.contracts_of(row))})
                for o in self.orders_raw():
                    self.p.call("уборка: отменить ордер", "POST", f"{CP}/trade/cancel-order", body={"orderId": str(o.get("orderId"))})
            except Exception as e:                                                        # noqa: BLE001 — уборка не должна падать: сообщаем, что осталось
                self.out(f"   ⚠️ уборка: {type(e).__name__}: {e}")
            if attempt == 0:
                self.sleep(0.5)
        left = [f"позиция {r.get('orderId')} ({self.side_of(r)} {text_num(self.contracts_of(r))} контр.)" for r in self.positions_raw()]
        left += [f"ордер {o.get('orderId')}" for o in self.orders_raw()]
        return left

    def run_one(self, key, title, fn, need_hedge):
        n = len(self.results) + 1
        self.cur = {"key": key, "title": f"{n}. {title}", "checks": [], "error": None, "skipped": None, "from": len(self.rec.log), "to": None}
        self.results.append(self.cur)
        self.out(f"\n━━ {self.cur['title']}")
        if need_hedge and not self.hedge:
            self.cur["skipped"] = "на счёте нетто-режим: лонг и шорт по одному контракту одновременно не бывают"
            self.out(f"   ⏭️  пропущено: {self.cur['skipped']}")
            self.cur["to"] = len(self.rec.log)
            return True
        try:
            fn()
        except Exception as e:                                                            # noqa: BLE001 — сбой сценария = результат, а не авария скрипта
            self.cur["error"] = f"{type(e).__name__}: {e}"
            self.out(f"   ❌ сбой: {self.cur['error']}")
        finally:
            self.cur["work_to"] = len(self.rec.log)                                           # всё после этой точки — уборка, а не сам сценарий
            left = self.cleanup()
            self.cur["to"] = len(self.rec.log)
        self.check(not left, "после сценария на контракте не осталось позиций и ордеров", left)
        ok = not self.cur["error"] and all(c["ok"] for c in self.cur["checks"])
        if not ok:
            self.out("   — запросы сценария, которые что-то меняли или получили отказ (без уборки) —")
            work = [x for x in self.rec.log[self.cur["from"]:self.cur["work_to"]] if x["method"] != "GET" or not self.accepted(x)]
            for x in work[-14:]:
                self.out("   " + show_exchange(x).replace("\n", "\n   "))
        return ok

    @staticmethod
    def accepted(x):
        return x["status"] == 200 and isinstance(x["payload"], dict) and str(x["payload"].get("code")) == "0"

    def run_all(self, keys=None, keep_going=False):
        todo = [s for s in SCENARIOS if not keys or s[0] in keys]
        stopped = None
        for key, title, need_hedge in todo:
            ok = self.run_one(key, title, getattr(self, f"sc_{key}"), need_hedge)
            if not ok and not keep_going:
                stopped = key
                break
        if stopped:
            rest = [t for k, t, _ in todo[[k for k, _, _ in todo].index(stopped) + 1:]]
            if rest:
                self.out(f"\nПрогон остановлен после первого провала (остальные сценарии не запускались, чтобы не плодить сделки при том же сбое): {'; '.join(rest)}. Чтобы прогнать всё — флаг --keep-going.")
        return self.report()

    def report(self):
        self.out("\n━━ ИТОГ")
        bad = 0
        for r in self.results:
            if r["skipped"]:
                self.out(f" ⏭️  {r['title']} — пропущено")
                continue
            fails = [c for c in r["checks"] if not c["ok"]]
            bad += bool(fails or r["error"])
            self.out(f" {'❌' if fails or r['error'] else '✅'} {r['title']} — {len(r['checks']) - len(fails)}/{len(r['checks'])} проверок" + (f", сбой: {r['error']}" if r["error"] else ""))
            for c in fails:
                self.out(f"      ❌ {c['text']}")
        if self.notes:
            self.out("\nНаблюдения (не ошибки, но нужны для сверки с биржей):")
            for n in self.notes:
                self.out(f"  • {n}")
        return 1 if bad else 0

    # ---------- сценарии ----------
    def single(self, side):
        lv = self.levels(side)
        res, oid = self.open("market", side, lv)
        row = self.wait(lambda: self.pos(oid))
        self.check(row is not None, "позиция видна в positions-by-order", row)
        if row is None:
            return
        self.show("строка позиции (сырая)", row)
        self.check(self.side_of(row) == side, f"сторона позиции {side}", self.side_of(row))
        want = Decimal(str(res["amount"])) / self.cv
        self.check(abs(self.contracts_of(row) - want) <= self.lot / 2, f"размер позиции {text_num(want)} контр.", text_num(self.contracts_of(row)))
        view = self.check_protection(oid, lv, "защита")
        self.show("записи TP/SL (сырые)", self.tpsl_raw(oid))
        sizes = [v[2] for v in view if v[0] == "tp"]
        if all(s is not None and s > 0 for s in sizes):
            self.check(sum(sizes) == self.contracts_of(row), "тейки вместе закрывают всю позицию", [text_num(s) for s in sizes])
        stop_sizes = [v[2] for v in view if v[0] == "sl"]
        self.check(stop_sizes and all(sz is not None and (sz < 0 or sz == self.contracts_of(row)) for sz in stop_sizes), "стоп записан на всю позицию (размер = объёму позиции)",
                   [text_num(sz) if sz is not None else None for sz in stop_sizes])
        self.check(self.ad.stop_prices(self.sym, side) and self.near(self.ad.stop_prices(self.sym, side)[0], lv["stop"]), "адаптер видит стоп (stop_prices)", self.ad.stop_prices(self.sym, side))
        ids = {str(o["id"]) for o in res["orders"]}
        self.check(ids and ids <= self.ad.live_order_ids(self.sym), "id стопа и тейков из ответа входа есть среди live_order_ids", [sorted(ids), sorted(self.ad.live_order_ids(self.sym))])
        mine = [p for p in self.ad.positions() if p["symbol"] == self.sym and p["side"] == side]
        self.check(len(mine) == 1 and abs(mine[0]["size"] - res["amount"]) < float(self.lot * self.cv), "positions() адаптера показывает позицию", mine)
        st = self.ad.order_state(oid, self.sym)
        self.check(st.get("status") == "filled", "order_state(вход) = filled", st)
        fills = self.ad.fills(10)
        self.observe(f"fills(): {len(fills)} записей, последняя: {compact(fills[0]) if fills else '—'}")
        res2 = self.ad.close_market(self.sym, side)
        self.check(res2.get("status") == "sent", "close_market закрыл позицию", res2)
        self.closed(oid, "после закрытия")
        self.check(not [p for p in self.ad.positions() if p["symbol"] == self.sym], "positions() адаптера пуст по контракту", self.ad.positions())
        self.check(not self.ad.live_order_ids(self.sym), "live_order_ids пуст", self.ad.live_order_ids(self.sym))

    def sc_single_long(self):
        self.single("long")

    def sc_single_short(self):
        self.single("short")

    def sc_both_sides(self):
        lo, sh = self.levels("long"), self.levels("short")
        res_l, id_l = self.open("market", "long", lo)
        res_s, id_s = self.open("own", "short", sh)
        self.check(id_l and id_s and id_l != id_s, "у лонга и шорта разные id", [id_l, id_s])
        rows = {str(r.get("orderId")): r for r in self.positions_raw()}
        self.check(id_l in rows and id_s in rows, "обе позиции видны на бирже", list(rows))
        if id_l in rows and id_s in rows:
            self.check(self.side_of(rows[id_l]) == "long" and self.side_of(rows[id_s]) == "short", "стороны позиций: лонг и шорт")
        self.check_protection(id_l, lo, "лонг")
        self.check_protection(id_s, sh, "шорт")
        self.check(self.near((self.ad.stop_prices(self.sym, "long") or [None])[0], lo["stop"]) and self.near((self.ad.stop_prices(self.sym, "short") or [None])[0], sh["stop"]),
                   "stop_prices по сторонам: у лонга свой стоп, у шорта свой", [self.ad.stop_prices(self.sym, "long"), self.ad.stop_prices(self.sym, "short")])
        res = self.ad.close_market(self.sym, "long")
        self.check(res.get("status") == "sent" and res.get("order") == id_l, "close_market(long) закрыл только лонг", res)
        self.closed(id_l, "лонг")
        self.check(self.pos(id_s) is not None, "шорт остался открытым")
        self.check_protection(id_s, sh, "шорт после закрытия лонга: его стоп и тейки целы")
        res = self.ad.close_market(self.sym, "short")
        self.check(res.get("status") == "sent", "close_market(short) закрыл шорт", res)
        self.closed(id_s, "шорт")

    def sc_same_side(self):
        a, b = self.levels("long"), self.levels("long", 0.8)
        res1, id1 = self.open("own", "long", a)
        res2, id2 = self.open("own", "long", b)
        self.check(id1 and id2 and id1 != id2, "две позиции в одну сторону с разными id", [id1, id2])
        if not (id1 and id2 and id1 != id2):
            return
        rows = {str(r.get("orderId")): r for r in self.positions_raw()}
        self.check(id1 in rows and id2 in rows, "обе позиции видны на бирже по отдельности", list(rows))
        self.check_protection(id1, a, "первая")
        self.check_protection(id2, b, "вторая")
        stops = self.ad.stop_prices(self.sym, "long")
        self.check(self.same_prices(stops, [a["stop"], b["stop"]]), "stop_prices показывает оба стопа", stops)
        merged = [p for p in self.ad.positions() if p["symbol"] == self.sym and p["side"] == "long"]
        self.check(len(merged) == 1 and abs(merged[0]["size"] - (res1["amount"] + res2["amount"])) < float(self.lot * self.cv), "positions() объединяет две позиции стороны (размер = сумма)", merged)
        new_stop = self.levels("long", 0.5)["stop"]
        r = self.ad.own_stop(self.sym, "long", res1["amount"], float(new_stop), entry=id1)
        self.check(r.get("status") == "sent", "own_stop(entry=первая) переставил стоп первой", r)
        self.check_protection(id1, {"stop": new_stop, "takes": a["takes"]}, "первая после переноса стопа (тейки на месте)")
        self.check_protection(id2, b, "вторая не тронута")
        part = float(self.lot * self.cv)                                                   # один лот
        before1, before2 = self.contracts_of(self.pos(id1)), self.contracts_of(self.pos(id2))
        r = self.ad.close_amount(self.sym, "long", part, entry=id1)
        self.check(r.get("status") == "sent" and r.get("order") == id1, "close_amount(entry=первая) закрыл часть первой", r)
        after1 = self.wait(lambda: (lambda row: row if row is not None and self.contracts_of(row) < before1 else None)(self.pos(id1)))
        self.check(after1 is not None and before1 - self.contracts_of(after1) == self.lot, f"у первой стало на лот меньше ({text_num(before1)} -> {text_num(self.contracts_of(after1)) if after1 else '—'})")
        self.check(self.contracts_of(self.pos(id2)) == before2, "вторая позиция не изменилась")
        view = self.tpsl(id1)
        self.check([v for v in view if v[0] == "sl"], "у частично закрытой первой стоп остался", [(k, text_num(p), s) for k, p, s in view])
        self.observe(f"TP/SL первой после частичного закрытия: {[(k, text_num(p), text_num(s) if s is not None else None) for k, p, s in view]}")
        rest = float(self.contracts_of(self.pos(id1)) * self.cv)
        r = self.ad.close_amount(self.sym, "long", rest, entry=id1)
        self.check(r.get("status") == "sent", "close_amount закрыл остаток первой", r)
        self.closed(id1, "первая")
        self.check(self.pos(id2) is not None, "вторая осталась открытой")
        self.check_protection(id2, b, "вторая после закрытия первой: стоп и тейки целы")
        r = self.ad.close_market(self.sym, "long")
        self.check(r.get("status") == "sent", "close_market закрыл вторую", r)
        self.closed(id2, "вторая")

    def sc_cancel_take(self):
        lv = self.levels("long")
        res, oid = self.open("market", "long", lv)
        take = next((o for o in res["orders"] if o["kind"] == "take" and self.near(o["price"], lv["takes"][0])), None)
        self.check(take is not None, "в ответе входа есть первый тейк", res["orders"])
        if take is None:
            return
        n = self.ad.cancel_ids(self.sym, [take["id"]])
        self.check(n == 1, "cancel_ids снял ровно один тейк", n)
        self.check_protection(oid, {"stop": lv["stop"], "takes": [lv["takes"][1]]}, "остались стоп и второй тейк")
        self.check(take["id"] not in self.ad.live_order_ids(self.sym), "снятого тейка нет среди live_order_ids")
        r = self.ad.close_market(self.sym, "long")
        self.check(r.get("status") == "sent", "close_market закрыл позицию", r)
        self.closed(oid, "после закрытия")

    def sc_move_stop(self):
        lv = self.levels("long")
        res, oid = self.open("market", "long", lv)
        s1 = self.levels("long", 0.7)["stop"]
        r = self.ad.set_stop(self.sym, "long", float(s1))
        self.check(r.get("status") == "sent", "set_stop переставил стоп стороны", r)
        self.check_protection(oid, {"stop": s1, "takes": lv["takes"]}, "после set_stop (тейки на месте)")
        s2 = self.levels("long", 0.4)["stop"]
        r = self.ad.own_stop(self.sym, "long", res["amount"], float(s2), entry=oid)
        self.check(r.get("status") == "sent", "own_stop переставил стоп позиции", r)
        self.check_protection(oid, {"stop": s2, "takes": lv["takes"]}, "после own_stop (тейки на месте)")
        r = self.ad.close_market(self.sym, "long")
        self.check(r.get("status") == "sent", "close_market закрыл позицию", r)
        self.closed(oid, "после закрытия")

    def sc_partial(self):
        lv = self.levels("long")
        res, oid = self.open("market", "long", lv)
        before = self.contracts_of(self.pos(oid))
        r = self.ad.close_market(self.sym, "long", share=0.5)
        self.check(r.get("status") == "sent", "close_market(share=0.5) закрыл половину", r)
        row = self.wait(lambda: (lambda x: x if x is not None and self.contracts_of(x) < before else None)(self.pos(oid)))
        left = self.contracts_of(row) if row else None
        self.check(left is not None and left < before and left > 0, f"осталась часть позиции ({text_num(before)} -> {text_num(left) if left is not None else '—'} контр.)")
        view = self.tpsl(oid)
        self.check([v for v in view if v[0] == "sl"], "после частичного закрытия стоп остался", [(k, text_num(p), s) for k, p, s in view])
        self.observe(f"TP/SL после закрытия половины: {[(k, text_num(p), text_num(s) if s is not None else None) for k, p, s in view]}")
        r = self.ad.close_market(self.sym, "long")
        self.check(r.get("status") == "sent", "close_market закрыл остаток", r)
        self.closed(oid, "после закрытия")

    def sc_protect(self):
        lv = self.levels("long")
        res, oid = self.open("market", "long", lv, protected=False)
        self.check(not self.tpsl(oid), "позиция открыта без TP/SL")
        r = self.ad.protect(self.sym, "long", res["amount"], stop=float(lv["stop"]), takes=self.takes_arg(lv), entry=oid)
        self.check(r.get("status") == "sent", "protect(entry=…) поставил стоп и тейки", r)
        self.check_protection(oid, lv, "защита поставлена")
        r = self.ad.protect(self.sym, "long", res["amount"], stop=float(lv["stop"]), takes=self.takes_arg(lv))
        self.check(r.get("status") == "skipped", "повторный protect без entry пропускается: позиция уже защищена", r)
        self.check_protection(oid, lv, "защита не задвоилась")
        r = self.ad.close_market(self.sym, "long")
        self.check(r.get("status") == "sent", "close_market закрыл позицию", r)
        self.closed(oid, "после закрытия")

    def sc_limit(self):
        lo = self.mark * Decimal("0.5")
        r = self.ad.place_limit_entry(self.sym, "long", self.usd, float(lo), self.lev)
        oid = str(r.get("order_id") or "")
        self.check(r.get("status") == "sent" and oid, f"лимитный лонг по {text_num(lo)} принят (id {oid or '—'})", r)
        if not oid:
            return
        st = self.wait(lambda: (lambda s: s if s.get("status") == "open" else None)(self.ad.order_state(oid, self.sym)))
        self.check(st is not None, "order_state: ордер ждёт исполнения (open)", st)
        rows = self.orders_raw()
        self.show("ордера (сырые)", rows)
        self.check(any(str(o.get("orderId")) == oid for o in rows), "ордер есть в orders-pending")
        self.check(any(o["type"] == "limit" and o["side"] == "buy" for o in self.ad.open_orders()), "open_orders() адаптера показывает лимитку", self.ad.open_orders())
        r = self.ad.cancel_order_id(oid, self.sym)
        self.check(r.get("status") == "sent", "cancel_order_id снял ордер", r)
        gone = self.wait(lambda: not any(str(o.get("orderId")) == oid for o in self.orders_raw()))
        self.check(gone, "ордера больше нет в orders-pending")
        st = self.wait(lambda: (lambda s: s if s.get("status") == "canceled" else None)(self.ad.order_state(oid, self.sym)))
        self.check(st is not None, "order_state: ордер отменён (canceled)", st)
        self.check(self.ad.cancel_order_id(oid, self.sym).get("status") == "skipped", "повторная отмена — «ордера уже нет», не ошибка")
        if self.hedge:                                                                       # лимитка против стороны: в long/short-режиме независимо от позиций
            hi = self.mark * Decimal("1.5")
            r = self.ad.place_limit_entry(self.sym, "short", self.usd, float(hi), self.lev)
            self.check(r.get("status") == "sent" and r.get("order_id"), f"лимитный шорт по {text_num(hi)} принят", r)
            if r.get("order_id"):
                self.check(self.ad.cancel_order_id(r["order_id"], self.sym).get("status") == "sent", "лимитный шорт отменён")


def main(argv=None, transport=None, confirm=None, out=print, sleep=time.sleep):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--inst", default="BTC-USDT", help="контракт из списка Copy Trading вашего счёта (по нему не должно быть позиций и ордеров)")
    ap.add_argument("--usd", type=float, default=None, help="размер каждой позиции в $ (по умолчанию ≈ 3,5 минимальных лота)")
    ap.add_argument("--leverage", type=int, default=5, help="плечо (по умолчанию 5)")
    ap.add_argument("--only", default="", help="только эти сценарии через запятую (ключи — в --list)")
    ap.add_argument("--list", action="store_true", help="показать сценарии и выйти")
    ap.add_argument("--keep-going", action="store_true", help="не останавливаться после первого провала")
    ap.add_argument("--log", default="blofin_copy_scenarios.log", help="файл для полного журнала запросов и ответов")
    a = ap.parse_args(argv)
    if a.list:
        for key, title, hedge in SCENARIOS:
            out(f"  {key:13} {title}" + ("  (только Long/Short-режим)" if hedge else ""))
        return 0
    keys = [k.strip() for k in a.only.split(",") if k.strip()]
    unknown = [k for k in keys if k not in {s[0] for s in SCENARIOS}]
    if unknown:
        out(f"Нет таких сценариев: {', '.join(unknown)} (список: --list).")
        return 2
    key, secret, passphrase = (os.getenv(k, "").strip() for k in ("BLOFIN_KEY", "BLOFIN_SECRET", "BLOFIN_PASSPHRASE"))
    if not (key and secret and passphrase):
        out("Задайте переменные окружения BLOFIN_KEY, BLOFIN_SECRET и BLOFIN_PASSPHRASE (export …) — в аргументах и в чат их не передавайте.")
        return 2
    rec, ad, probe = build(key, secret, passphrase, base_url=os.getenv("BLOFIN_API_URL"), transport=transport, sleep=sleep)
    run = Run(ad, probe, rec, a.inst, a.usd, a.leverage, out=out, sleep=sleep)
    code = run.prepare(confirm or (lambda text: input(f"\n⚠️ {text} [yes/нет]: ").strip().lower() == "yes"))
    if code:
        return code
    try:
        code = run.run_all(keys, a.keep_going)
    finally:
        try:
            with open(a.log, "w", encoding="utf-8") as f:
                for r in run.results:
                    f.write(f"\n===== {r['title']} =====\n")
                    for x in rec.log[r["from"]:r["to"]]:
                        f.write(show_exchange(x, 6000) + "\n")
            out(f"\nПолный журнал запросов и ответов: {a.log}")
        except OSError as e:
            out(f"\nЖурнал не записан: {e}")
    return code


if __name__ == "__main__":
    sys.exit(main())
