"""Библиотека наборов tradfi_smart на сервере: папка presets/<инструмент>/*.json (как в tradfi_smart), которую копируют на сервер вместе с базой.
Сайт показывает наборы текущего инструмента и применяет выбранный; новые файлы подхватываются без перезапуска.
Наборы, сохранённые с сайта («💾 Сохранить в библиотеку»), лежат там же, в том же формате tradfi_smart (их можно открыть в самом дашборде), с пометкой владельца в поле maverick_owner:
свой набор видит, меняет и удаляет только его владелец; наборы без пометки (скопированные из tradfi_smart) видят все, но с сайта они не меняются и не удаляются."""
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

MAX_SIZE = 2_000_000           # байт: наборы — это сотни байт; большой файл — не набор
NAME = re.compile(r"^[\w\-. ,()%+=]{1,120}$")
INSTRUMENT = re.compile(r"^[a-z0-9_]{1,40}$")
OWNER = "maverick_owner"                # пометка владельца в файле набора, сохранённого с сайта


class PresetError(ValueError):
    """Набор не сохранён / не удалён: понятная причина и код ответа."""

    def __init__(self, text, status=422):
        super().__init__(text)
        self.status = status


def _visible(data, owner):
    """Наборы без пометки (из tradfi_smart) видны всем, с пометкой — только владельцу."""
    mark = data.get(OWNER)
    return mark is None or (owner is not None and mark == owner)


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


def list_presets(root, instrument, owner=None):
    """[{file, name, saved_at, description, source, results, from, to}] наборов инструмента, свежие первыми. file — имя файла без .json (по нему набор читается)."""
    folder = Path(root) / instrument
    if not INSTRUMENT.match(instrument) or not folder.is_dir():
        return []
    found = []
    for path in folder.glob("*.json"):
        data = _read(path)
        if data is None or not _visible(data, owner):
            continue
        results = data.get("results") if isinstance(data.get("results"), dict) else {}
        found.append({"file": path.stem, "name": path.stem, "own": data.get(OWNER) is not None, "saved_at": str(data.get("savedAt") or ""), "source": data["settings"].get("source"),
                      "description": [str(x) for x in data.get("description") or [] if isinstance(x, str)][:20],
                      "results": _total(results), "from": results.get("from"), "to": results.get("to")})
    return sorted(found, key=lambda p: (p["saved_at"], p["file"]), reverse=True)


def read_preset(root, instrument, file, owner=None):
    """Содержимое набора (как лежит в файле) или None. Имя файла проверяется: выйти из папки инструмента нельзя."""
    if not INSTRUMENT.match(instrument) or not NAME.match(file) or file.startswith(".") or "/" in file or "\\" in file:
        return None
    path = Path(root) / instrument / f"{file}.json"
    if not path.is_file() or path.resolve().parent != (Path(root) / instrument).resolve():
        return None
    data = _read(path)
    if data is None or not _visible(data, owner):
        return None
    data["name"] = path.stem                          # файл можно переименовать руками
    data.pop(OWNER, None)
    return data


def _path(root, instrument, file):
    if not INSTRUMENT.match(instrument):
        raise PresetError("Неверный инструмент")
    if not NAME.match(file) or file.startswith(".") or not file.strip() or file != file.strip():
        raise PresetError("Имя набора: до 120 знаков — буквы, цифры, пробел и - _ . , ( ) % + = (без / и \\, без пробела в начале и в конце)")
    return Path(root) / instrument / f"{file}.json"


def save_preset(root, instrument, name, preset, owner, overwrite=False):
    """Сохраняет набор с сайта в presets/<инструмент>/<имя>.json (формат tradfi_smart). Занятое имя: свой набор заменяется только с overwrite, чужой и набор из tradfi_smart — никогда
    (PresetError 409). -> файл (имя без .json). Папка недоступна для записи — PresetError 500 с объяснением."""
    name = (name or "").strip()
    path = _path(root, instrument, name)
    if not isinstance(preset, dict) or not isinstance(preset.get("settings"), dict):
        raise PresetError("Это не набор: нет поля settings")
    if not isinstance(preset["settings"].get("signals"), list) or not isinstance(preset["settings"].get("trade"), dict):
        raise PresetError("В наборе нет правил сигналов (settings.signals) или параметров сделки (settings.trade)")
    data = {k: v for k, v in preset.items() if k in ("settings", "results", "description")}
    data.update(name=name, savedAt=datetime.now(timezone.utc).isoformat(), **{OWNER: owner})
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if len(text.encode("utf-8")) > MAX_SIZE:
        raise PresetError("Набор слишком велик")
    old = _read(path) if path.exists() else None
    if path.exists():
        if old is None or old.get(OWNER) != owner:
            raise PresetError(f"Имя «{name}» занято: так называется набор tradfi_smart или набор другого пользователя — выберите другое имя", 409)
        if not overwrite:
            raise PresetError(f"Набор «{name}» уже есть в библиотеке", 409)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".save-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError as e:
        raise PresetError(f"Не удалось записать набор в {path.parent}: {e.strerror or e}. Папка наборов (TRADFI_PRESETS) должна быть доступна серверу на запись "
                          "(в Docker: chown -R 10001:10001 на папку presets тома data).", 500) from None
    return name


def delete_preset(root, instrument, file, owner):
    """Удаляет свой набор, сохранённый с сайта. Чужие и наборы из tradfi_smart с сайта не удаляются (404 — нет такого, 403 — не ваш)."""
    path = _path(root, instrument, file)
    data = _read(path) if path.is_file() else None
    if data is None:
        raise PresetError("Такого набора нет", 404)
    if data.get(OWNER) is None or data.get(OWNER) != owner:
        raise PresetError("Этот набор лежит в папке из tradfi_smart (или принадлежит другому пользователю): с сайта его удалить нельзя", 403)
    try:
        path.unlink()
    except OSError as e:
        raise PresetError(f"Не удалось удалить файл: {e.strerror or e}", 500) from None
