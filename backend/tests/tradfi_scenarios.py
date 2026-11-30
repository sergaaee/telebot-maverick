"""Случайные сценарии для сверки движка TradFi с JS-эталоном: минутные свечи, снимки стакана с флагами, наборы настроек в виде наборов tradfi_smart."""
import random

from app.tradfi.store import Minutes, Snapshot

DEPTHS = ["1.5", "3", "5", "8"]
TREND_META = {"frames": ["1h", "4h", "1d", "1w", "1M"], "periods": [10, 20, 50, 100, 200]}
MAX_LEVERAGE = 25
T0 = 1767571200          # 2026-01-05 00:00 UTC, понедельник


def make_minutes(rnd, start, days, vol, holes):
    """Минутные свечи: случайное блуждание с редкими разрывами цены и пропусками (по ним входы остаются без свечи)."""
    m = Minutes()
    price = 100.0
    i = 0
    total = days * 1440
    skip_until = -1
    while i < total:
        if holes and i > skip_until and rnd.random() < 0.0008:
            skip_until = i + rnd.randint(2, 400)
        if i <= skip_until:
            i += 1
            continue
        open_ = price * (1 + rnd.gauss(0, vol * 3)) if rnd.random() < 0.01 else price
        close = open_ * (1 + rnd.gauss(0, vol))
        high = max(open_, close) * (1 + abs(rnd.gauss(0, vol / 2)))
        low = min(open_, close) * (1 - abs(rnd.gauss(0, vol / 2)))
        t = start + 60 * i
        m.start.append(t)
        m.end.append(t + 60)
        m.o.append(open_)
        m.h.append(high)
        m.l.append(low)
        m.c.append(close)
        price = close
        i += 1
    return m


def make_book(rnd, start, days, drop=0.05):
    """Снимки стакана каждые 30 минут (часть пропущена): отношения по глубинам, признаки надёжности, знаки тренда по 25 сочетаниям."""
    snapshots = []
    flags = [rnd.choice([-1, 0, 1]) for _ in range(25)]
    level = 1.0
    for k in range(1, days * 48 + 1):
        if rnd.random() < drop:
            continue
        level = max(0.3, min(4.0, level * (1 + rnd.gauss(0, 0.25)) + (1 - level) * 0.1))
        ratios = [None if rnd.random() < 0.02 else round(level * (1 + rnd.gauss(0, 0.15)), 3) for _ in DEPTHS]
        ok = [rnd.random() < p for p in (0.95, 0.93, 0.9, 0.5)]
        snapshot = Snapshot(start + 1800 * k, ratios, ok)
        for i in range(25):
            if rnd.random() < 0.05:
                flags[i] = rnd.choice([-1, 0, 1])
        snapshot.trend = list(flags)
        snapshots.append(snapshot)
    return snapshots


def _number(rnd, low, high, comma=False):
    text = f"{rnd.uniform(low, high):.2f}"
    return text.replace(".", ",") if comma and rnd.random() < 0.2 else text


def make_settings(rnd, vol):
    """Случайный набор настроек: сигналы, серии, тренд, выходы по сторонам, лимиты, развороты, выходные, сложный процент."""
    def signal(color):
        count = rnd.choice([1, 1, 2])
        conditions = []
        for _ in range(count):
            depth = rnd.choice(DEPTHS)
            if color == "up":
                op, value = rnd.choice([(">", rnd.uniform(0.9, 1.4)), (">=", rnd.uniform(0.9, 1.4)), ("<=", rnd.uniform(0.7, 1.1))])
            else:
                op, value = rnd.choice([("<", rnd.uniform(0.7, 1.1)), ("<=", rnd.uniform(0.7, 1.1)), (">", rnd.uniform(1.0, 1.6))])
            conditions.append({"depth": depth, "op": op, "value": f"{value:.2f}".replace(".", ",") if rnd.random() < 0.1 else f"{value:.2f}"})
        if rnd.random() < 0.05:
            conditions[0]["value"] = rnd.choice(["abc", "", "1_0", "-1"])
        return {"color": color, "on": rnd.random() > 0.05, "conditions": conditions}

    pct = lambda: round(rnd.uniform(0.05, 0.6) * (vol / 0.001) ** 0.5 + 0.05, 2)

    def exit_():
        count = rnd.choice([1, 2, 3])
        levels = sorted({pct() + 0.01 * i for i in range(count)})
        while len(levels) < 3:
            levels.append(round(levels[-1] + 0.1, 2))
        shares = {1: ["100"], 2: [str(s) for s in rnd.choice([(50, 50), (70, 30), (30, 70)])], 3: ["40", "30", "30"]}
        return {"takeCount": str(count), "take": f"{levels[0]}", "take2": f"{levels[1]}", "take3": f"{levels[2]}", "stop": f"{pct()}",
                "breakeven": rnd.random() < 0.5, "shares": {str(k): v for k, v in shares.items()}}

    def trend(direction):
        on = rnd.random() < 0.4
        return {"direction": direction,
                "periods": sorted(rnd.sample(TREND_META["periods"], rnd.randint(1, 3))) if on else [],
                "frames": rnd.sample(TREND_META["frames"], rnd.randint(1, 3)) if on else []}

    return {
        "signals": [signal("up"), signal("down")] + ([signal("up")] if rnd.random() < 0.3 else []),
        "trade": {
            "fee": rnd.choice(["0", "0.018", "0.1", ""]),
            "maxLong": rnd.choice(["", "1", "2", "3"]), "maxShort": rnd.choice(["", "1", "2"]),
            "reverse": rnd.random() < 0.4, "weekendNoEntry": rnd.random() < 0.3, "weekendClose": rnd.random() < 0.4,
            "deposit": rnd.choice(["1000", "10000"]), "share": rnd.choice(["5", "10", "25", "60"]),
            "leverage": rnd.choice(["1", "3", "10", "25"]), "compound": rnd.random() < 0.5,
            "streakUp": rnd.choice(["1", "1", "2", "3"]), "streakDown": rnd.choice(["1", "2"]), "streakMode": rnd.choice(["each", "once"]),
            "exits": {"long": exit_(), "short": exit_()},
        },
        "trend": {"long": trend("above"), "short": trend("below")},
        "incomplete": rnd.random() < 0.3,
        "source": rnd.choice(["snapshot", "average", "l4"]),
    }


def stress(rnd, settings):
    """Частые сигналы в обе стороны, развороты, закрытие перед выходными и стопы дальше ликвидации: исходы, которые в обычных сценариях редки."""
    trade = settings["trade"]
    trade.update(reverse=True, weekendClose=True, leverage=rnd.choice(["20", "25"]), streakUp="1", streakDown="1", maxLong="", maxShort="")
    for exit_ in trade["exits"].values():
        if rnd.random() < 0.6:
            exit_["stop"] = rnd.choice(["2.5", "4", "8"])
    settings["signals"] = [
        {"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": f"{rnd.uniform(1.0, 1.2):.2f}"}]},
        {"color": "down", "on": True, "conditions": [{"depth": "3", "op": "<", "value": f"{rnd.uniform(0.9, 1.1):.2f}"}]},
    ]
    settings["trend"] = {"long": {"direction": "above", "periods": [], "frames": []}, "short": {"direction": "below", "periods": [], "frames": []}}


def make_scenario(seed, hard=False):
    rnd = random.Random(seed)
    days = rnd.choice([8, 12, 16])
    vol = rnd.choice([0.0004, 0.001, 0.003])
    start = T0 + 86400 * rnd.choice([0, 3, 100, 175, 300])          # окна с переходом на летнее время и обратно
    minutes = make_minutes(rnd, start, days, vol, holes=rnd.random() < 0.7)
    book = make_book(rnd, start, days)
    settings = make_settings(rnd, vol)
    if hard:
        stress(rnd, settings)
    probes = [start + rnd.randrange(0, days * 86400) for _ in range(40)]
    return {"seed": seed, "minutes": minutes, "book": book, "saved": settings, "probes": probes,
            "fee": rnd.choice([None, None, 0.0, 0.2, 0.036])}
