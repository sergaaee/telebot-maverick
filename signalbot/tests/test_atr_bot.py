"""Крипто-бот: стоп и тейки в ATR. План входа считается от текущей цены биржи: число × ATR (по закрытой свече выбранного таймфрейма на последней минуте), а не процент.
ATR недоступен — позиция без уровней не открывается (ни по сигналу, ни при повторе), а в сообщении сказано почему. Режим в % не меняется."""
import pytest

from conftest import *  # noqa: F401,F403
from sigbot import formatting as fm
from sigbot.engine import AtrUnavailable, Engine
from test_monitor_ui import _fresh_monitor_cache, _restart, _signal_cycle, add_cfg, cb, fake_verify, tmsg, _real_account  # noqa: F401
from test_bybit_bot import BYKEY, BYSECRET, Book, _patch, fake_bybit  # noqa: F401
from test_signalbot import CHAT, H, T0, append_reports, env  # noqa: F401
from test_sl_hold import StopBook, _hl

ATR = {"value": 2.0, "ts": 1, "tf": "15m", "period": 14}
PCT = {"tps": [{"pct": 1.0, "share": 50.0}, {"pct": 2.0, "share": 50.0}], "sl_pct": 1.5}
ATR_CFG = dict(sl_unit="atr", tp_unit="atr", sl_pct=1.5, tps=[{"pct": 1.0, "share": 50}, {"pct": 2.0, "share": 50}], atr_tf="5m", atr_period=14, be_after_tp1=False)


# ---------- план: чистый расчёт ----------
def engine():
    return Engine.__new__(Engine)                           # план — чистая функция, настройки и хранилище ей не нужны


def test_a_percent_plan_is_exactly_the_old_one():
    e = engine()
    p = {**PCT, "sl_unit": "pct", "tp_unit": "pct"}
    assert e.plan_for(p, "long", 100.0, ATR) == e.plan("long", 100.0, PCT["tps"], 1.5)
    assert e.plan_for(PCT, "short", 100.0) == e.plan("short", 100.0, PCT["tps"], 1.5)                    # старые конфиги без полей единиц
    assert "atr" not in e.plan_for(p, "long", 100.0, ATR)


def test_a_long_in_atr_puts_levels_at_numbers_of_atr_from_the_entry():
    p = {**PCT, "sl_unit": "atr", "tp_unit": "atr", "atr_tf": "15m", "atr_period": 14}
    plan = engine().plan_for(p, "long", 100.0, ATR)
    assert plan["sl"] == pytest.approx(100 - 1.5 * 2) and plan["sl_pct"] == pytest.approx(3.0)
    assert [l["price"] for l in plan["levels"]] == pytest.approx([102.0, 104.0]) and [l["pct"] for l in plan["levels"]] == pytest.approx([2.0, 4.0])
    assert [l["share"] for l in plan["levels"]] == [50.0, 50.0]
    assert plan["atr"] == {"value": 2.0, "tf": "15m", "period": 14, "sl": 1.5, "tps": [1.0, 2.0]}


def test_a_short_mirrors_it():
    p = {**PCT, "sl_unit": "atr", "tp_unit": "atr", "atr_tf": "15m", "atr_period": 14}
    plan = engine().plan_for(p, "short", 100.0, ATR)
    assert plan["sl"] == pytest.approx(103.0) and [l["price"] for l in plan["levels"]] == pytest.approx([98.0, 96.0])


def test_units_of_the_stop_and_the_takes_are_independent():
    stop_atr = engine().plan_for({**PCT, "sl_unit": "atr", "tp_unit": "pct", "atr_tf": "15m", "atr_period": 14}, "long", 100.0, ATR)
    assert stop_atr["sl"] == pytest.approx(97.0) and [l["price"] for l in stop_atr["levels"]] == pytest.approx([101.0, 102.0]) and stop_atr["atr"]["tps"] == []
    take_atr = engine().plan_for({**PCT, "sl_unit": "pct", "tp_unit": "atr", "atr_tf": "15m", "atr_period": 14}, "long", 100.0, ATR)
    assert take_atr["sl"] == pytest.approx(98.5) and [l["price"] for l in take_atr["levels"]] == pytest.approx([102.0, 104.0]) and take_atr["atr"]["sl"] is None


def test_the_distance_does_not_depend_on_the_entry_price_scale():
    p = {**PCT, "sl_unit": "atr", "tp_unit": "atr", "atr_tf": "15m", "atr_period": 14}
    plan = engine().plan_for(p, "long", 250.0, ATR)
    assert 250.0 - plan["sl"] == pytest.approx(3.0) and plan["levels"][0]["price"] - 250.0 == pytest.approx(2.0)     # те же 1,5 и 1 ATR в цене


@pytest.mark.parametrize("atr_now, entry", [(None, 100.0), ({}, 100.0), ({"value": None}, 100.0), ({"value": 0}, 100.0), (ATR, None), (ATR, 0)])
def test_without_atr_or_price_there_is_no_plan(atr_now, entry):
    with pytest.raises(AtrUnavailable):
        engine().plan_for({**PCT, "sl_unit": "atr", "tp_unit": "pct", "atr_tf": "15m", "atr_period": 14}, "long", entry, atr_now)


def test_a_percent_config_does_not_need_atr_even_without_a_value():
    assert engine().plan_for(PCT, "long", 100.0, None)["sl"] == pytest.approx(98.5)


# ---------- сообщения ----------
def test_the_signal_message_shows_the_atr_the_levels_come_from():
    p = {**PCT, "sl_unit": "atr", "tp_unit": "atr", "atr_tf": "15m", "atr_period": 14, "symbol": "BTC/USDT:USDT", "be_after_tp1": False}
    plan = engine().plan_for(p, "long", 100.0, ATR)
    line = fm.atr_line(plan)
    assert "ATR 15m·14" in line and "стоп 1.5 ATR" in line and "тейки 1 / 2 ATR" in line and "<code>2.00</code>" in line or "2" in line
    assert fm.atr_line(engine().plan("long", 100.0, PCT["tps"], 1.5)) is None
    assert fm.dist_unit("atr") == " ATR" and fm.dist_unit("pct") == "%" and fm.dist_unit(None) == "%"


# ---------- автоторговля ----------
def _atr_cfg(env, name="ATR", **extra):
    cid = add_cfg(env, name, **{**ATR_CFG, **extra})
    for a in (f"ay:{cid}:o", f"ay:{cid}:m", f"ab:{cid}"):
        env.handle_update(cb(a))
    return cid


def test_auto_open_sends_stop_and_takes_in_atr_to_the_exchange(env, fake_verify, monkeypatch):
    book = _hl(env, fake_verify, monkeypatch)
    cid = _atr_cfg(env)
    entry = 250.0
    env.engine.price_fn = lambda sym: entry                                            # текущая цена биржи, от неё строится план
    res = env.engine.evaluate(env.db.get_config(cid)["params"])
    atr = res["atr_now"]
    assert atr and atr["value"] > 0 and atr["tf"] == "5m" and atr["period"] == 14
    _signal_cycle(env)
    assert len(book.opened) == 1
    sym, side, notional, lev, stop, takes = book.opened[0]
    assert side == "long" and stop == pytest.approx(entry - 1.5 * atr["value"], rel=1e-9)
    assert [t[0] for t in takes] == pytest.approx([entry + 1.0 * atr["value"], entry + 2.0 * atr["value"]]) and [t[1] for t in takes] == [50.0, 50.0]
    text = next(t for t in env.tg.texts(CHAT) if "План сделки" in t)
    assert "📐 ATR 5m·14" in text and "стоп 1.5 ATR" in text and "тейки 1 / 2 ATR" in text


def test_a_percent_config_still_opens_with_percent_levels(env, fake_verify, monkeypatch):
    book = _hl(env, fake_verify, monkeypatch)
    cid = add_cfg(env, "Проценты", be_after_tp1=False)
    for a in (f"ay:{cid}:o", f"ay:{cid}:m", f"ab:{cid}"):
        env.handle_update(cb(a))
    _signal_cycle(env)
    assert len(book.opened) == 1 and book.opened[0][4] == pytest.approx(100.0 * 0.6)                  # цена биржи теста 100, SL 40 % тестового конфига
    assert not any("📐" in t for t in env.tg.texts(CHAT))


def test_a_cold_atr_means_no_signal_at_all_exactly_as_in_the_backtest(env, fake_verify, monkeypatch):
    book = _hl(env, fake_verify, monkeypatch)
    cid = _atr_cfg(env, atr_tf="1d", atr_period=200)                                   # свечей суток для ATR(200) нет
    _signal_cycle(env)
    res = env.engine.evaluate(env.db.get_config(cid)["params"])
    assert res["atr_now"] is None and all(not s["taken"] and "ATR недоступен" in (s.get("reason") or "") for s in res["last_signals"]) and res["last_signals"]
    assert book.opened == [] and not any("План сделки" in t for t in env.tg.texts(CHAT))      # расчёт сигнал пропустил — бот его не присылает и не торгует


def test_the_signal_without_the_exchange_price_is_not_opened_either(env, fake_verify, monkeypatch):
    book = _hl(env, fake_verify, monkeypatch)
    cid = _atr_cfg(env)
    env.engine.price_fn = lambda sym: None                                             # цены биржи нет, а стоп и тейки в ATR считать не от чего
    _signal_cycle(env)
    assert book.opened == []
    assert any("вход без уровней не выполняется" in t for t in env.tg.texts(CHAT))


# ---------- тексты монитора ----------
def test_the_config_screens_name_the_units(env, fake_verify, monkeypatch):
    cid = add_cfg(env, "ATR", **ATR_CFG)
    env.handle_update(cb(f"v:{cid}:params"))
    text = env.tg.edits[-1][2] if isinstance(env.tg.edits[-1], tuple) else str(env.tg.edits[-1])
    assert "SL 1.5 ATR" in text and "TP 1 ATR×50 / 2 ATR×50" in text and "ATR 5m×14" in text
    env.handle_update(cb(f"c:{cid}"))
    card = str(env.tg.edits[-1])
    assert "План: SL 1.5 ATR · TP 1 ATR×50 / 2 ATR×50 · ATR 5m×14" in card
    other = add_cfg(env, "Проценты")
    env.handle_update(cb(f"c:{other}"))
    assert "План: SL 40% · TP 50%×50 / 80%×50" in str(env.tg.edits[-1])
