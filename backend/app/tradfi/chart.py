"""Картинка сигнала: получасовые свечи, вход, стоп и тейки (PNG, рисуется Pillow — браузер на сервере не нужен). Подписи латиницей и цифрами:
у встроенного шрифта Pillow нет кириллицы, а на сервере системных шрифтов может не быть."""
import io
import math
from datetime import datetime, timezone

from PIL import Image, ImageDraw, ImageFont

from .messages import price

WIDTH, HEIGHT = 1500, 800
LEFT, RIGHT, TOP, BOTTOM = 112, 1010, 70, 735       # поле графика
ZONE = 1010                                         # правее этого — зона сделки с подписями уровней
BACK, PLOT, GRID, AXIS = (13, 20, 33), (14, 23, 38), (28, 39, 58), (52, 65, 92)
TEXT, MUTED, GREEN, RED, WHITE = (232, 237, 246), (127, 139, 163), (47, 209, 132), (255, 77, 109), (238, 242, 248)
STEP = 30                                           # наименьшее расстояние между подписями уровней по высоте


def font(size):
    return ImageFont.load_default(size=size)


def grid_step(span):
    """Круглый шаг сетки, чтобы линий вышло от трёх до шести."""
    raw = span / 4
    base = 10 ** math.floor(math.log10(raw))
    return next(k * base for k in (1, 2, 2.5, 5, 10) if k * base >= raw)


def spread(wanted):
    """Высоты подписей: как можно ближе к своим линиям, но не друг на друге. Первая (вход) остаётся на месте, остальные расходятся от неё вверх и вниз."""
    placed = list(wanted)
    for direction in (-1, 1):
        previous = wanted[0]
        side = [i for i in range(1, len(wanted)) if (wanted[i] - wanted[0]) * direction >= 0]
        for i in sorted(side, key=lambda i: abs(wanted[i] - wanted[0])):
            placed[i] = previous = direction * max(direction * wanted[i], direction * previous + STEP)
    shift = max(TOP + 16 - min(placed), 0) or min(BOTTOM - 16 - max(placed), 0)
    return [at + shift for at in placed]


def render(spec):
    """PNG (байты). spec: coin, side (long|short), entry, takes [{pct, share, price}], stop {pct, price, liquidation}, candles [[время, o, h, l, c]]."""
    side, entry, takes, stop, candles = spec["side"], spec["entry"], spec["takes"], spec["stop"], spec["candles"]
    color = GREEN if side == "long" else RED
    levels = [entry, stop["price"], *(t["price"] for t in takes)]
    low = min([c[3] for c in candles] + levels)
    high = max([c[2] for c in candles] + levels)
    pad = (high - low or high * 0.01) * 0.05
    low, high = low - pad, high + pad

    def y(value):
        return TOP + (high - value) / (high - low) * (BOTTOM - TOP)

    img = Image.new("RGB", (WIDTH, HEIGHT), BACK)
    d = ImageDraw.Draw(img, "RGBA")
    d.rectangle([LEFT, TOP, RIGHT, BOTTOM], fill=PLOT)
    small, mid, big = font(18), font(21), font(30)
    digits = len(price(entry).partition(".")[2])

    # сетка и цены слева
    step = grid_step(high - low)
    value = math.ceil(low / step) * step
    while value <= high:
        d.line([LEFT, y(value), RIGHT, y(value)], fill=GRID, width=1)
        d.text((LEFT - 10, y(value)), f"{value:.{digits}f}", fill=MUTED, font=small, anchor="rm")
        value += step

    # свечи и время снизу
    slot = (ZONE - LEFT - 4) / max(len(candles), 1)
    body = max(slot * 0.66, 2)
    every = max(1, round(len(candles) / 6))
    previous_day = None
    for i, (opened, o, h, l, c) in enumerate(candles):
        x = LEFT + 4 + slot * (i + 0.5)
        paint = GREEN if c >= o else RED
        d.line([x, y(h), x, y(l)], fill=paint, width=2)
        top, bottom = sorted((y(o), y(c)))
        d.rectangle([x - body / 2, top, x + body / 2, max(bottom, top + 2)], fill=paint)
        if i % every == 0:
            moment = datetime.fromtimestamp(opened, timezone.utc)
            d.line([x, BOTTOM, x, BOTTOM + 6], fill=AXIS, width=2)
            d.text((x, BOTTOM + 12), moment.strftime("%d.%m %H:%M" if moment.date() != previous_day else "%H:%M"), fill=MUTED, font=small, anchor="mt")
            previous_day = moment.date()

    # зона сделки: риск до стопа и прибыль до дальнего тейка
    for far, paint in ((stop["price"], RED), (takes[-1]["price"], GREEN)):
        top, bottom = sorted((y(entry), y(far)))
        d.rectangle([ZONE, top, RIGHT + 470, bottom], fill=paint + (50,))
    d.line([ZONE, min(y(stop["price"]), y(takes[-1]["price"])), ZONE, max(y(stop["price"]), y(takes[-1]["price"]))], fill=AXIS, width=2)

    def reward(take):
        ratio = take["pct"] / stop["pct"] if stop["pct"] else 0
        return f"{ratio:.{1 if ratio >= 1 else 2}f}R"
    marks = [(entry, WHITE, False, f"{side.upper()} {price(entry)}"),
             (stop["price"], RED, False, f"{'LIQ' if stop['liquidation'] else 'STOP'} {price(stop['price'])} {stop['pct']:.2f}%")]
    for i, take in enumerate(takes):
        name = "TP" if len(takes) == 1 else f"TP{i + 1}"
        share = "" if len(takes) == 1 else f" {take['share'] * 100:.0f}%"
        marks.append((take["price"], GREEN, i != len(takes) - 1, f"{name} {price(take['price'])} {take['pct']:.2f}% {reward(take)}{share}"))
    for level, paint, dashed, _ in marks:
        if dashed:
            x = ZONE
            while x < RIGHT + 470:
                d.line([x, y(level), min(x + 9, RIGHT + 470), y(level)], fill=paint, width=3)
                x += 16
        else:
            d.line([ZONE, y(level), RIGHT + 470, y(level)], fill=paint, width=3)
    for (_, paint, _, label), at in zip(marks, spread([y(level) - 15 for level, *_ in marks])):
        width = d.textlength(label, font=mid)
        d.rounded_rectangle([ZONE + 8, at - 14, ZONE + 24 + width, at + 14], radius=7, fill=BACK + (235,))
        d.text((ZONE + 16, at), label, fill=paint, font=mid, anchor="lm")

    # оси и метка последней цены
    d.line([LEFT, TOP, LEFT, BOTTOM], fill=AXIS, width=2)
    d.line([LEFT, BOTTOM, RIGHT, BOTTOM], fill=AXIS, width=2)
    last, opened_at = candles[-1][4], candles[-1][1]
    tag = GREEN if last >= opened_at else RED
    text = price(last)
    width = d.textlength(text, font=mid)
    d.rounded_rectangle([ZONE - width - 26, y(last) - 14, ZONE - 6, y(last) + 14], radius=8, fill=tag)
    d.text((ZONE - 16, y(last)), text, fill=(255, 255, 255), font=mid, anchor="rm")

    # заголовок
    risk = abs(stop["price"] - entry)
    sign = "+" if stop["price"] > entry else "-"
    head = (f"{side.upper()} {price(entry)}  {'LIQ' if stop['liquidation'] else 'SL'} {price(stop['price'])} ({sign}{risk:.{digits}f} {stop['pct']:.2f}%)  "
            f"TP{'' if len(takes) == 1 else '1'} {price(takes[0]['price'])} {reward(takes[0])}")
    name = spec["coin"].split(":")[-1]
    d.text((30, 36), f"#{name}", fill=TEXT, font=big, anchor="lm")
    x = 30 + d.textlength(f"#{name}", font=big) + 16
    d.text((x, 36), "M30", fill=MUTED, font=mid, anchor="lm")
    x += d.textlength("M30", font=mid) + 16
    d.text((x, 36), head, fill=color, font=mid, anchor="lm")
    d.text((WIDTH - 30, 36), "UTC", fill=MUTED, font=small, anchor="rm")
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
