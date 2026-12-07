"""Слежение за позицией по сигналу (signals.follow) даёт те же исполнения, что бэктест (engine.compute): на случайных рядах цен и стакана, с разворотом, выходом перед
выходными, безубытком и несколькими тейками. Плюс картинка сигнала и причины, по которым расчёт конфига невозможен."""
import random

import pytest

from app.config import load_settings
from app.db import Database
from app.tradfi import chart, signals
from app.tradfi.notify import TradfiNotifier
from app.tradfi.store import TradfiStore
from test_tradfi_api import exit_, params
from tradfi_fixture import T0, add_book, add_candles, add_instrument, connect

MINUTES = 8 * 1440


def build(tmp_path, seed, sigma=0.0015, ratios=(0.4, 0.8, 1.0, 1.0, 1.4, 2.6, 3.0)):
    rnd = random.Random(seed)
    price, closes = 100.0, []
    for _ in range(MINUTES):
        price *= 1 + rnd.gauss(0, sigma)
        closes.append(price)
    path = tmp_path / f"m{seed}.db"
    con = connect(path)
    add_instrument(con, "gold")
    add_candles(con, "gold", "1m", T0, MINUTES, 60, closes=closes, wiggle=0.0004)
    add_book(con, "gold", "30m_avg", [{"ts": T0 + 1800 * k, "ratios": [rnd.choice(ratios) for _ in range(4)]} for k in range(1, MINUTES // 30)])
    con.commit()
    con.close()
    return TradfiStore(str(path))


def notifier_for(tmp_path, store):
    return TradfiNotifier(Database(tmp_path / "x.db"), store, load_settings().defaults, None)


def variant(i):
    two = exit_(0.6, 1.5, takeCount="2", take2="1.4", breakeven=bool(i % 2))
    return params(weekend_close=bool(i // 2 % 2), weekend_no_entry=False, compound=bool(i % 3), tradfi={
        "reverse": bool(i // 2 % 2 == 0), "maxLong": "3", "maxShort": "3", "exits": {"long": two, "short": exit_(0.7, 1.2)},
        "signals": [{"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": "2"}]},
                    {"color": "down", "on": True, "conditions": [{"depth": "5", "op": "<=", "value": "0.9"}]}]})


def test_follow_reproduces_the_backtest_fills(tmp_path, monkeypatch):
    """Каждая позиция, которую ведёт уведомитель, заканчивается теми же исполнениями (цена, доля, минута, прибыль), что и в бэктесте: на 8 случайных рядах."""
    for key, value in dict(TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="", COOLDOWN_H="0", FEE="0", SLIPPAGE="0").items():
        monkeypatch.setenv(key, value)
    reasons, checked = set(), 0
    for seed in range(8):
        store = build(tmp_path, seed)
        instrument, source, saved, fee = notifier_for(tmp_path, store).setup_of(variant(seed))
        found = signals.evaluate(store, instrument, saved, source, fee, since=0)
        assert found["problem"] is None and len(found["signals"]) > 5
        m = store.minutes(instrument)
        far = m.end[-1] + 10 ** 7
        for signal in found["signals"]:
            followed = signals.follow(m, signals.position_of(signal, instrument, "x", source), found["turns"], far, found["latest"])
            want = signal["fills"]
            assert [(f["reason"], f["take"], f["share"], f["price"], f["time"]) for f in followed["fills"]] == [(f["reason"], f["take"], f["share"], f["price"], f["time"]) for f in want], (seed, signal["time"])
            assert [f["pnl"] for f in followed["fills"]] == pytest.approx([f["pnl"] for f in want], rel=1e-12)
            assert followed["closed"] == signal["closed"]
            reasons |= {f["reason"] for f in want}
            checked += 1
    assert checked > 60 and {"take", "stop", "breakeven", "reverse", "weekend"} <= reasons, reasons


def test_a_reversal_waits_for_the_next_snapshot(tmp_path, monkeypatch):
    """Разворот приходит со следующим снимком стакана: пока он не получен, свечи позже него не считаются (иначе позицию закрыл бы тейк или стоп, которых при
    развороте уже не было бы); если снимка нет слишком долго — считаем по свечам, как есть."""
    for key, value in dict(TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="", COOLDOWN_H="0", FEE="0", SLIPPAGE="0").items():
        monkeypatch.setenv(key, value)
    store = build(tmp_path, 3)
    instrument, source, saved, fee = notifier_for(tmp_path, store).setup_of(variant(1))                  # variant(1): разворот включён
    found = signals.evaluate(store, instrument, saved, source, fee, since=0)
    m = store.minutes(instrument)
    turned = [s for s in found["signals"] if s["fills"] and s["fills"][-1]["reason"] == "reverse"]
    assert turned, "в сценарии нет закрытий по развороту"
    signal = turned[-1]
    when = signal["fills"][-1]["time"]
    position = signals.position_of(signal, instrument, "x", source)
    known = when - signals.HALF                            # учтён предыдущий снимок: момента разворота расчёт ещё не знает
    earlier = {side: [t for t in times if t < when] for side, times in found["turns"].items()}
    early = signals.follow(m, position, earlier, known + signals.HALF + 100, known)
    assert early["fills"] == [] or (early["fills"][-1]["reason"] != "reverse" and all(f["time"] <= known + signals.HALF for f in early["fills"]))
    assert not early["closed"] or early["fills"][-1]["time"] <= known + signals.HALF
    arrived = signals.follow(m, position, found["turns"], when + 100, when)                              # снимок пришёл — разворот учтён
    assert arrived["closed"] and arrived["fills"][-1]["reason"] == "reverse" and arrived["fills"][-1]["time"] == when


def test_missing_entry_candle_is_reported(tmp_path, monkeypatch):
    for key, value in dict(TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="", COOLDOWN_H="0", FEE="0", SLIPPAGE="0").items():
        monkeypatch.setenv(key, value)
    store = build(tmp_path, 1)
    notifier = notifier_for(tmp_path, store)
    instrument, source, saved, fee = notifier.setup_of(variant(0))
    found = signals.evaluate(store, instrument, saved, source, fee, since=0)
    position = signals.position_of(found["signals"][0], instrument, "x", source)
    position["entry_end"] += 7
    assert signals.follow(store.minutes(instrument), position, {}, 0, 0) == {"id": position["id"], "missing": True}


def test_evaluate_explains_why_there_will_be_no_signals(tmp_path, monkeypatch):
    for key, value in dict(TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="", COOLDOWN_H="0", FEE="0", SLIPPAGE="0").items():
        monkeypatch.setenv(key, value)
    store = build(tmp_path, 2)
    notifier = notifier_for(tmp_path, store)
    instrument, source, saved, fee = notifier.setup_of(variant(0))
    empty = {**saved, "signals": []}
    assert signals.evaluate(store, instrument, empty, source, fee)["problem"]
    only = signals.evaluate(store, instrument, saved, source, fee, example=True)
    assert len(only["signals"]) == 1 and only["signals"][0]["candles"] and len(only["signals"][0]["candles"]) <= signals.BARS
    assert only["summary"]["sides"][0]["side"] == "long" and only["now"] == store.minutes(instrument).end[-1]


def test_half_hour_bars_merge_minutes_into_the_bars_of_the_book(tmp_path, monkeypatch):
    for key, value in dict(TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="", COOLDOWN_H="0", FEE="0", SLIPPAGE="0").items():
        monkeypatch.setenv(key, value)
    store = build(tmp_path, 4)
    m = store.minutes("gold")
    half = T0 + 2 * 86400 + 3 * 3600                                                 # свежая получасовка начата на 5 минут раньше момента расчёта
    bars = signals.half_hour_bars(m, half + 5 * 60)
    assert [b[0] for b in bars][-2:] == [half - 1800, half] and len(bars) == signals.BARS
    last = bars[-1]
    inside = [i for i in range(len(m)) if half <= m.start[i] < half + 5 * 60]
    assert last[1] == m.o[inside[0]] and last[4] == m.c[inside[-1]] and last[2] == max(m.h[i] for i in inside) and last[3] == min(m.l[i] for i in inside)
    assert all(bars[i][0] < bars[i + 1][0] for i in range(len(bars) - 1))
    assert len(signals.half_hour_bars(m, T0 + 3 * 3600)) == 6                      # истории меньше, чем свечей на картинке: сколько есть


# ---------- картинка ----------
def spec(side="long", **kw):
    candles = [[1767571200 + i * 1800, 100 + i * 0.1, 100.6 + i * 0.1, 99.8 + i * 0.1, 100.3 + i * 0.1] for i in range(60)]
    entry = candles[-1][4]
    sign = 1 if side == "long" else -1
    base = {"coin": "xyz:GOLD", "side": side, "entry": entry, "candles": candles,
            "takes": [{"pct": 1, "share": 0.5, "price": entry * (1 + sign * 0.01)}, {"pct": 2, "share": 0.5, "price": entry * (1 + sign * 0.02)}],
            "stop": {"pct": 1, "price": entry * (1 - sign * 0.01), "liquidation": False}}
    base.update(kw)
    return base


@pytest.mark.parametrize("make", [
    lambda: spec(), lambda: spec("short"), lambda: spec(takes=[{"pct": 1, "share": 1, "price": 101.0}]),
    lambda: spec(stop={"pct": 9.5, "price": 90.0, "liquidation": True}), lambda: spec(candles=spec()["candles"][:3]),
    lambda: spec(candles=[[1767571200, 5000.0, 5000.0, 5000.0, 5000.0]], entry=5000.0, takes=[{"pct": 1, "share": 1, "price": 5050.0}], stop={"pct": 1, "price": 4950.0, "liquidation": False})])
def test_the_picture_is_a_png_of_a_fixed_size(make):
    from PIL import Image
    import io
    png = chart.render(make())
    image = Image.open(io.BytesIO(png))
    assert png.startswith(b"\x89PNG") and image.size == (chart.WIDTH, chart.HEIGHT) and len(png) < 400_000


def test_numbers_from_settings_are_whole_in_messages(tmp_path, monkeypatch):
    """Число стрелок подряд и лимит позиций разбираются как дробные: в тексте должно быть «2-я стрелка» и «не больше 3», а не «2.0-я» и «3.0»."""
    from app.tradfi import messages
    for key, value in dict(TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="", COOLDOWN_H="0", FEE="0", SLIPPAGE="0").items():
        monkeypatch.setenv(key, value)
    store = build(tmp_path, 5)
    cfg = variant(1)
    cfg["tradfi"].update(streakUp="2", streakDown="1", streakMode="once", maxLong="3", maxShort="")
    instrument, source, saved, fee = notifier_for(tmp_path, store).setup_of(cfg)
    found = signals.evaluate(store, instrument, saved, source, fee, since=0)
    text = messages.welcome({**found, "source": source}, "xyz:GOLD", "x")
    assert "не больше 3" in text and ".0" not in text.replace("1.0", "").replace("0.0", "")
    entry = messages.entry({**next(s for s in found["signals"] if s["side"] == "long"), "source": source}, "xyz:GOLD", "x")
    assert "2.0" not in entry


def test_messages_do_not_reveal_the_entry_logic(tmp_path, monkeypatch):
    """В Telegram не попадают значения стакана, условия входа, число стрелок подряд, фильтр тренда и источник стакана: по ним можно разгадать стратегию."""
    from app.tradfi import messages
    for key, value in dict(TP_LEVELS="", TP_PCT="2", SL_PCT="3", BE_AFTER_TP1="", COOLDOWN_H="0", FEE="0", SLIPPAGE="0").items():
        monkeypatch.setenv(key, value)
    store = build(tmp_path, 5)
    cfg = variant(1)
    cfg["tradfi"].update(streakUp="2", streakDown="1", streakMode="once", maxLong="3", maxShort="")
    instrument, source, saved, fee = notifier_for(tmp_path, store).setup_of(cfg)
    found = signals.evaluate(store, instrument, saved, source, fee, since=0)
    signal = next(s for s in found["signals"] if s["side"] == "long")
    assert signal["rules"] and signal["values"]                                    # данные в сигнале остаются (они нужны сайту), в текст не идут
    texts = [messages.entry({**signal, "source": source}, "xyz:GOLD", "x"), messages.entry({**signal, "source": "l4"}, "xyz:GOLD", "x", example=True),
             messages.welcome({**found, "source": "l4"}, "xyz:GOLD", "x")]
    for text in texts:
        for word in ("Стакан", "bids/asks", "Условие", "стрелк", "Фильтр", "EMA"):
            assert word not in text, (word, text)
        for rule in signal["rules"]:
            assert rule not in text and rule.replace(">", "&gt;") not in text
    assert "Вход:" not in texts[2]                                                  # в приветствии нет строки входа; в подписи сигнала «Вход:» — это цена
    assert "Открыто по расчёту" in texts[0] and "🎯" in texts[2] and "Позиций сразу" in texts[2]
