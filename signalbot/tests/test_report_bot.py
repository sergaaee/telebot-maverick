"""Команда /report: тейк-профиты и ROI по инструментам за 1 / 7 / 30 дней."""
import pytest

from conftest import *  # noqa: F401,F403
from test_monitor_ui import add_cfg, cb, last_edit, tmsg  # noqa: F401
from test_signalbot import CHAT, H, LONG, T0, append_reports, env  # noqa: F401
from test_tradfi_bot import add_sub


@pytest.fixture(autouse=True)
def _fresh_monitor_cache():
    from app import monitor
    monitor._cache.clear()
    yield
    monitor._cache.clear()


def test_report_counts_takes_and_roi_of_closed_trades(env):
    append_reports(env.hist, LONG(T0 + 10 * H, 3), 11)                       # вход по лонгу; цена растёт на 0,04% в минуту — тейк 3% берётся чуть больше чем за час
    add_cfg(env, "Тейк", tps=[{"pct": 3, "share": 100}], leverage=5)
    env.handle_update(tmsg("/report"))
    text = env.tg.texts(CHAT)[-1]
    assert "Отчёт за 24 часа" in text and "Тейк-профитов: <b>1</b>" in text and "Сделок закрыто: 1 (1 в плюс, 0 в минус)" in text
    assert "ROI: <b>+15.0%</b>" in text and "<b>BTC</b>: тейков 1 · сделок 1 (1+ / 0−) · ROI <b>+15.0%</b>" in text      # 3 % × плечо 5 (комиссии в тесте нулевые)
    kb = env.tg.keyboards[-1][1]
    assert kb == [[("• 1d", "rp:1"), ("7d", "rp:7"), ("30d", "rp:30")]]


def test_report_period_argument_buttons_and_window(env):
    append_reports(env.hist, LONG(T0 + 6 * H, 3), 11)
    add_cfg(env, "Старый", tps=[{"pct": 3, "share": 100}])
    env.now["t"] = (T0 + 36 * H) / 1000                                      # сделка закрылась около T0+8h — больше суток назад, но меньше семи дней
    env.handle_update(tmsg("/report 1d"))
    assert "тейк-профитов за период не было" in env.tg.texts(CHAT)[-1]
    env.handle_update(tmsg("/report 7d"))
    assert "Отчёт за 7 дней" in env.tg.texts(CHAT)[-1] and "Тейк-профитов: <b>1</b>" in env.tg.texts(CHAT)[-1]
    env.handle_update(tmsg("/report 30"))
    assert "Отчёт за 30 дней" in env.tg.texts(CHAT)[-1]
    n = len(env.tg.texts(CHAT))
    env.handle_update(cb("rp:7", mid=900))                                   # кнопка переписывает то же сообщение
    assert len(env.tg.texts(CHAT)) == n and env.tg.edits[-1][1] == 900 and "Отчёт за 7 дней" in last_edit(env)[2] and last_edit(env)[3][0][1][0] == "• 7d"
    env.handle_update(tmsg("/report 3d"))
    assert env.tg.texts(CHAT)[-1].startswith("Период: /report 1d")


def test_report_includes_tradfi_and_hides_paused_strategies(env, monkeypatch):
    from app import report
    until = env.now["t"] * 1000
    gold = {"reason": "TP", "exit_ts": until - H, "pnl_pct": 1.5, "notional": 2000.0, "margin": 200.0, "fills": [{"ts": until - H, "label": "TP1", "share": 1.0}]}
    monkeypatch.setattr(report.tradfi_views, "result_of", lambda store, defaults, sub: {"symbol": "tradfi:gold", "params": {"leverage": 10.0}, "trades": [gold]})
    add_sub(env)
    append_reports(env.hist, LONG(T0 + 10 * H, 3), 11)
    cid = add_cfg(env, "На паузе", tps=[{"pct": 3, "share": 100}])
    env.db.update_config(cid, paused=True)
    env.handle_update(tmsg("/report"))
    text = env.tg.texts(CHAT)[-1]
    assert "<b>GOLD</b>: тейков 1 · сделок 1 (1+ / 0−) · ROI <b>+15.0%</b>" in text and "<b>BTC</b>" not in text and "Тейк-профитов: <b>1</b>" in text


def test_report_is_private_and_listed_in_help(env):
    add_sub(env, owner=env.bob)
    env.handle_update(tmsg("/report"))
    assert "GOLD" not in env.tg.texts(CHAT)[-1] and "не посчитаны" not in env.tg.texts(CHAT)[-1].lower()      # чужой конфиг TradFi не считается
    env.handle_update(tmsg("/help"))
    assert "/report [1d|7d|30d]" in env.tg.texts(CHAT)[-1]
