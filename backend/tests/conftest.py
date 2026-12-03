import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Тесты не трогают настоящую базу; вход выключен (его проверяют отдельные тесты, включая AUTH_ENABLED=true)."""
    monkeypatch.setenv("DB_FILE", str(tmp_path / "test.db"))
    monkeypatch.setenv("AUTH_ENABLED", "false")


@pytest.fixture(autouse=True)
def _fresh_tradfi_caches():
    """Результаты конфигов TradFi кешируются на уровне модуля по настройкам и версии данных: у разных тестов разные базы — кеш не должен переходить из теста в тест."""
    try:
        from app.tradfi import shared, views
    except ImportError:
        return
    views._results.clear()
    views._candles.clear()
    shared.clear()
