"""Сверка режима TradFi с результатами, сохранёнными в наборах tradfi_smart.

Наборы tradfi_smart (presets/<инструмент>/*.json) хранят не только настройки, но и итог, который дашборд показал при сохранении: по строкам «Лонг», «Шорт» и «Всего»
(Шарп, profit factor, итоговый капитал, доходность, просадка, число сделок, winrate, ликвидации). Скрипт прогоняет настройки каждого набора через движок
Maverick (app/tradfi/engine.py) по вашей базе marketdata.db и сравнивает цифры. Данные берутся до момента, когда набор был сохранён (поле results.to), иначе
дописанные позже свечи и стакан изменили бы результат.

    cd backend
    python -m tools.tradfi_parity --presets /путь/к/tradfi_smart/presets              # все наборы всех инструментов
    python -m tools.tradfi_parity --presets .../presets --instrument gold --db ../data/marketdata.db

Код возврата 0 — все наборы совпали. Расхождение — повод разобраться: данные в базе могли измениться после сохранения набора (пересобранные получасовки, пересчитанные
свечи), либо правила разошлись. Комиссия набора (в % за вход и выход вместе) берётся как есть, без пересчёта «за сторону».
"""
import argparse
import json
import math
import sys
from bisect import bisect_right
from datetime import datetime
from pathlib import Path

from app.tradfi import engine as E
from app.tradfi.store import Minutes, TradfiStore

FIELDS = ("sharpe", "profitFactor", "finalEquity", "totalReturn", "maxDrawdown", "trades", "winRate", "liquidations")
EXACT = {"trades", "liquidations"}


def number(value):
    """Число из сохранённого результата: «∞» — бесконечность, None остаётся None."""
    if value in ("∞", "Infinity"):
        return math.inf
    return None if value is None else float(value)


def epoch(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def presets_in(root, instrument=None):
    """[(инструмент, путь, набор)] из папки presets: подпапка = инструмент. Файлы без settings и results (например, наборы одних выходов) пропускаются."""
    root = Path(root)
    found = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        if instrument and folder.name != instrument:
            continue
        for path in sorted(folder.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and isinstance(data.get("settings"), dict) and isinstance(data.get("results"), dict):
                found.append((folder.name, path, data))
    return found


def cut(minutes, snapshots, until):
    """Данные до момента until (секунды): минутные свечи, закрывшиеся не позже него, и снимки стакана не позже него."""
    hi = bisect_right(minutes.end, until)
    short = Minutes(minutes.start[:hi], minutes.end[:hi], minutes.o[:hi], minutes.h[:hi], minutes.l[:hi], minutes.c[:hi])
    return short, [s for s in snapshots if s.time <= until]


def evaluate(store, name, preset, until_saved=True):
    """Строки long / short / total набора на данных базы: ({строка: итог}, расчёт, окно {from, to})."""
    info = store.info(name)
    settings = preset["settings"]
    source = settings.get("source") if settings.get("source") in info["sources"] else store.default_source(name)
    snapshots, meta = store.book(name, source)
    minutes = store.minutes(name)
    saved_to = preset["results"].get("to")
    if until_saved and saved_to:
        minutes, snapshots = cut(minutes, snapshots, epoch(saved_to))
    comp = E.compute(settings, snapshots, info["depths"], meta, minutes, info["max_leverage"], source)
    if comp.params is None or not comp.rows:
        raise ValueError("; ".join(comp.problems) or "по этим данным нет входов")
    return {row: E.summarize(minutes, comp.rows[row], comp.start, comp.params) for row in ("long", "short", "total")}, comp


def compare(saved, got, tolerance):
    """Расхождения: [(строка, поле, сохранено, получено)]."""
    diffs = []
    for row in ("long", "short", "total"):
        for field in FIELDS:
            a, b = number(saved.get(row, {}).get(field)), got[row].get(field)
            if a is None or b is None:
                if a is not b:
                    diffs.append((row, field, a, b))
            elif field in EXACT:
                if int(a) != int(b):
                    diffs.append((row, field, a, b))
            elif not (a == b or math.isclose(a, b, rel_tol=tolerance, abs_tol=1e-9)):
                diffs.append((row, field, a, b))
    return diffs


def main(argv=None):
    parser = argparse.ArgumentParser(description="Сверка режима TradFi с результатами наборов tradfi_smart")
    parser.add_argument("--presets", required=True, help="папка presets из tradfi_smart (в ней папки инструментов)")
    parser.add_argument("--db", default="../data/marketdata.db", help="база marketdata.db (по умолчанию как TRADFI_DB)")
    parser.add_argument("--instrument", help="только этот инструмент (имя папки: gold, sp500, …)")
    parser.add_argument("--tolerance", type=float, default=1e-6, help="относительный допуск для дробных чисел")
    parser.add_argument("--all-data", action="store_true", help="не обрезать данные по времени сохранения набора")
    args = parser.parse_args(argv)
    store = TradfiStore(args.db)
    if not store.available():
        sys.exit(f"Нет базы TradFi: {args.db}")
    found = presets_in(args.presets, args.instrument)
    if not found:
        sys.exit("Нет наборов с сохранёнными результатами в " + args.presets)
    bad = 0
    for name, path, preset in found:
        label = f"{name}/{path.name}"
        try:
            got, comp = evaluate(store, name, preset, not args.all_data)
        except (KeyError, ValueError, FileNotFoundError) as e:
            print(f"ПРОПУЩЕН  {label}: {e.args[0] if e.args else e}")
            continue
        diffs = compare(preset["results"], got, args.tolerance)
        start = comp.first_time
        window = preset["results"].get("from")
        if window and start is not None and abs(epoch(window) - start) > 1:
            diffs.append(("total", "from", window, datetime.fromtimestamp(start).isoformat()))
        trades = "/".join(str(got[r]["trades"]) for r in ("long", "short", "total"))
        if diffs:
            bad += 1
            print(f"РАСХОЖДЕНИЕ {label}: сделок {trades}")
            for row, field, a, b in diffs[:8]:
                print(f"    {row}.{field}: в наборе {a}, посчитано {b}")
        else:
            print(f"OK        {label}: сделок {trades}")
    print(f"\nИтого: наборов {len(found)}, расхождений {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
