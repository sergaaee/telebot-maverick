"""Библиотека наборов tradfi_smart на сервере: папка presets/<инструмент>/*.json (как в tradfi_smart), которую копируют на сервер вместе с базой.
Сайт показывает наборы текущего инструмента и применяет выбранный; новые файлы подхватываются без перезапуска."""
import json
import re
from pathlib import Path

MAX_SIZE = 2_000_000           # байт: наборы — это сотни байт; большой файл — не набор
NAME = re.compile(r"^[\w\-. ,()%+=]{1,120}$")
INSTRUMENT = re.compile(r"^[a-z0-9_]{1,40}$")


def _read(path):
    """Набор из файла или None, если это не набор (нет settings), файл не читается или слишком велик."""
    try:
        if path.stat().st_size > MAX_SIZE:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("settings"), dict) else None


def _total(results):
    total = (results or {}).get("total") if isinstance(results, dict) else None
    keys = ("totalReturn", "finalEquity", "trades", "winRate", "sharpe", "profitFactor", "maxDrawdown", "liquidations")
    return {k: total.get(k) for k in keys} if isinstance(total, dict) else None


def list_presets(root, instrument):
    """[{file, name, saved_at, description, source, results, from, to}] наборов инструмента, свежие первыми. file — имя файла без .json (по нему набор читается)."""
    folder = Path(root) / instrument
    if not INSTRUMENT.match(instrument) or not folder.is_dir():
        return []
    found = []
    for path in folder.glob("*.json"):
        data = _read(path)
        if data is None:
            continue
        results = data.get("results") if isinstance(data.get("results"), dict) else {}
        found.append({"file": path.stem, "name": path.stem, "saved_at": str(data.get("savedAt") or ""), "source": data["settings"].get("source"),
                      "description": [str(x) for x in data.get("description") or [] if isinstance(x, str)][:20],
                      "results": _total(results), "from": results.get("from"), "to": results.get("to")})
    return sorted(found, key=lambda p: (p["saved_at"], p["file"]), reverse=True)


def read_preset(root, instrument, file):
    """Содержимое набора (как лежит в файле) или None. Имя файла проверяется: выйти из папки инструмента нельзя."""
    if not INSTRUMENT.match(instrument) or not NAME.match(file) or file.startswith(".") or "/" in file or "\\" in file:
        return None
    path = Path(root) / instrument / f"{file}.json"
    if not path.is_file() or path.resolve().parent != (Path(root) / instrument).resolve():
        return None
    data = _read(path)
    if data is not None:
        data["name"] = path.stem                      # файл можно переименовать руками
    return data
