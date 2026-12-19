"""Тексты сообщений в Telegram (разметка HTML) — порт dashboard/messages.py из tradfi_smart, тексты те же (сверены на эталоне). Время — UTC.
Цены — в <code>: в Telegram они копируются нажатием."""
import math
from datetime import datetime, timezone
from html import escape

SIDES = {1: ("🟢", "ЛОНГ", "лонг"), -1: ("🔴", "ШОРТ", "шорт")}
REASONS = {"take": ("✅", "Тейк"), "stop": ("🛑", "Стоп-лосс"), "breakeven": ("⚖️", "Безубыток"),
           "liquidation": ("💥", "Ликвидация"), "reverse": ("🔁", "Разворот"), "weekend": ("🗓", "Выход перед выходными")}
# заголовок сообщения, когда позицию закрыл не уровень, и пояснение под исполнениями
CLOSED_BY = {"reverse": ("ЗАКРЫТО ПО РАЗВОРОТУ", "Пришёл обратный сигнал."),
             "weekend": ("ЗАКРЫТО ПЕРЕД ВЫХОДНЫМИ", "В пятницу кончился after-hours традиционных рынков.")}
DETAILED = 3  # больше позиций с новостями за один проход — одна сводка вместо отдельных сообщений
LISTED = 25  # строк в сводке


def price(value):
    """Пять значащих цифр, как цены на Hyperliquid; целая часть не округляется."""
    digits = max(0, 4 - math.floor(math.log10(abs(value)))) if value else 2
    return f"{value:.{digits}f}"


def number(value, digits=2, signed=False):
    """По-русски: пробел между тысячами, запятая, лишние нули дробной части убраны."""
    text = f"{abs(value):,.{digits}f}".replace(",", " ")
    if "." in text:
        text = text.rstrip("0").rstrip(".").replace(".", ",")
    sign = "−" if value < 0 and text != "0" else "+" if signed and value > 0 and text != "0" else ""
    return sign + text


def money(value, signed=False):
    """Как на дашборде: копейки только у сумм меньше тысячи."""
    if abs(value) >= 1000:
        return f"{number(value, 0, signed)} $"
    text = f"{abs(value):.2f}".replace(".", ",")
    sign = "−" if value < 0 and text != "0,00" else "+" if signed and value > 0 and text != "0,00" else ""
    return f"{sign}{text} $"


def percent(value, signed=False):
    return f"{number(value, 2, signed)} %"


def when(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%d.%m %H:%M") + " UTC"


def lasted(seconds):
    minutes = max(0, int(seconds // 60))
    days, hours, minutes = minutes // 1440, minutes % 1440 // 60, minutes % 60
    if days:
        return f"{days} дн {hours} ч"
    return f"{hours} ч {minutes} мин" if hours else f"{minutes} мин"


def plural(n, one, few, many):
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def title(preset):
    return f"конфиг «{escape(preset)}»"


# ---------- вход ----------
def entry(signal, coin, preset, current=None, example=False):
    """Подпись к картинке сигнала: вход, тейки, стоп и откуда сигнал (укладывается в 1024 знака)."""
    side = 1 if signal["side"] == "long" else -1
    dot, upper, _ = SIDES[side]
    takes, stop = signal["takes"], signal["stop"]
    lines = ["🧪 <b>ПРИМЕР</b>: прошлый сигнал, не открывать", ""] if example else []
    limit = signal.get("limit")
    if limit:
        lines += [f"{dot} <b>{upper} · {escape(coin)}</b> · вход лимиткой", title(preset), "", *limit_lines(signal, limit, side)]
    else:
        lines += [f"{dot} <b>{upper} · {escape(coin)}</b>", title(preset), "", f"📍 <b>Вход:</b> <code>{price(signal['entry'])}</code>  ({when(signal['time'])})"]
    for i, take in enumerate(takes):
        name = "Тейк" if len(takes) == 1 else f"Тейк {i + 1}"
        part = "" if len(takes) == 1 else f" · {percent(take['share'] * 100)} позиции"
        lines.append(f"🎯 <b>{name}:</b> <code>{price(take['price'])}</code>  {percent(take['pct'])}{part} → "
                     f"<b>{money(take['pnl'], True)}</b>")
    if stop["liquidation"]:
        lines.append(f"💥 <b>Ликвидация:</b> <code>{price(stop['price'])}</code>  {percent(stop['pct'])} → "
                     f"<b>{money(stop['pnl'], True)}</b> (стоп {percent(stop['set'])} дальше неё и не успеет)")
    else:
        lines.append(f"🛑 <b>Стоп:</b> <code>{price(stop['price'])}</code>  {percent(stop['pct'])} → "
                     f"<b>{money(stop['pnl'], True)}</b>")
    atr = signal.get("atr")
    if atr:                                    # стоп и/или тейки заданы в ATR: уровни выше уже пересчитаны, здесь — из чего
        parts = ([f"стоп {number(atr['stop'])} ATR"] if atr["stop"] is not None else []) + ([f"тейки {' / '.join(number(x) for x in atr['takes'])} ATR"] if atr["takes"] else [])
        lines.append(f"📐 ATR {atr['tf']}·{atr['period']} = <code>{price(atr['value'])}</code>: {', '.join(parts)}")
    if signal["breakeven"]:
        lines.append(f"↪️ После тейка 1 стоп переносится в безубыток <code>{price(signal['entry'])}</code>")
    if signal["reverse"]:
        lines.append("🔁 Закроется и по обратному сигналу")
    if signal["weekend_close"]:
        lines.append(f"🗓 Перед выходными закроется: {when(signal['closes_at'])}")
    lines += ["", f"💼 Маржа {money(signal['margin'])} · плечо {number(signal['leverage'])}x · объём {money(signal['size'])}"]
    if not stop["liquidation"]:
        lines.append(f"Ликвидация: <code>{price(signal['liquidation']['price'])}</code> ({percent(signal['liquidation']['pct'])})")
    # значения стакана, условия входа и число стрелок подряд в сообщение не попадают: по ним можно разгадать логику входа (в сигнале они остаются — для сайта)
    lines += ["", f"Открыто по расчёту: лонг {signal['open']['long']}, шорт {signal['open']['short']}"]
    if current and abs(current / signal["entry"] - 1) >= 0.0005:
        lines.append(f"Сейчас <code>{price(current)}</code> ({percent((current / signal['entry'] - 1) * 100, True)} от входа)")
    return "\n".join(lines)


LIMIT_MODE = {"pullback": "на откат", "breakout": "по ходу цены"}


def limit_lines(signal, limit, side):
    """Вход лимиткой в сообщении о сигнале: уровень ордера, откуда он отсчитан, срок жизни; уровни тейков и стопа ниже — от цены ордера."""
    above = (side == 1) == (limit["dir"] == "breakout")
    state = limit["state"]
    shown = signal["entry"] if state == "filled" else limit["level"]
    lines = [f"📍 <b>{'Исполнен' if state == 'filled' else 'Лимитка'}:</b> <code>{price(shown)}</code>  ({percent(limit['pct'])} {'выше' if above else 'ниже'} цены сигнала "
             f"<code>{price(limit['ref'])}</code>, {LIMIT_MODE[limit['dir']]})  ({when(signal['time'])})"]
    if state == "filled":
        lines.append(f"✅ Ордер уже исполнился: {when(limit['filled_at'])}")
    elif state == "expired":
        lines.append(f"⏳ Ордер не исполнился за {number(limit['ttl'])} ч — позиции не будет")
    elif state == "cancelled":
        lines.append("🚫 Ордер снят: пришёл обратный сигнал — позиции не будет")
    else:
        lines.append(f"⏳ Ждёт исполнения до {when(limit['until'])} ({number(limit['ttl'])} ч); не исполнится — сигнал пропускается, позиции не будет")
    return lines


def limit_event(item, coin, preset):
    """Что стало с ордером на вход лимиткой: исполнился (позиция открыта по цене исполнения), не исполнился за срок или снят обратным сигналом."""
    position, order = item["position"], item["order"]
    side = position["side"]
    dot, upper, _ = SIDES[side]
    limit = position["limit"]
    if order["state"] == "filled":
        entry = order["price"]
        lines = [f"✅ <b>ЛИМИТКА ИСПОЛНЕНА · {upper} {escape(coin)}</b>", title(preset), "",
                 f"📍 Вход <code>{price(entry)}</code> (ордер {price(limit['level'])})  {when(order['time'])}",
                 f"⏱ Ждали исполнения: {lasted(order['time'] - position['time'])}",
                 f"🛑 Стоп: <code>{price(entry * (1 - side * position['stop_pct'] / 100))}</code>  {percent(position['stop_pct'])}"]
        for i, take in enumerate(position["takes"]):
            name = "Тейк" if len(position["takes"]) == 1 else f"Тейк {i + 1}"
            lines.append(f"🎯 {name}: <code>{price(entry * (1 + side * take['pct'] / 100))}</code>  {percent(take['pct'])}")
        lines.append("Тейки и стоп отсчитываются от цены исполнения.")
        return "\n".join(lines)
    head, text = (("⏳", "ЛИМИТКА НЕ ИСПОЛНИЛАСЬ"), f"Ордер <code>{price(limit['level'])}</code> не исполнился за {number(limit['ttl'])} ч — сигнал пропущен, позиции не было.") \
        if order["state"] == "expired" else (("🚫", "ЛИМИТКА ОТМЕНЕНА"), f"Ордер <code>{price(limit['level'])}</code> снят: пришёл обратный сигнал, позиции не было.")
    return "\n".join([f"{head[0]} <b>{head[1]} · {upper} {escape(coin)}</b>", title(preset), "", text])


# ---------- итоги ----------
def totals(stats):
    n = stats.get("closed", 0)
    if not n:
        return ""
    return (f"📈 По сигналам конфига: {n} {plural(n, 'сделка', 'сделки', 'сделок')}, "
            f"в плюс {stats['wins']}, итого <b>{money(stats['pnl'], True)}</b>")


def fill_name(fill, count):
    name = REASONS[fill["reason"]][1]
    return f"{name} {fill['take']} из {count}" if fill["reason"] == "take" and count > 1 else name


def result(item, coin, preset, stats, example=False):
    """item: position (то, что было в сигнале), fills (новые), all (все), closed, ambiguous."""
    position, fills = item["position"], item["fills"]
    side, entry_price = position["side"], position["entry"]
    count, last = len(position["takes"]), fills[-1]
    lines = ["🧪 <b>ПРИМЕР</b>: итог прошлого сигнала", ""] if example else []
    closed_by = CLOSED_BY.get(last["reason"])
    head = closed_by[0] if closed_by else fill_name(last, count).upper()
    lines += [f"{REASONS[last['reason']][0]} <b>{head} · {SIDES[side][1]} {escape(coin)}</b>", title(preset), ""]
    for fill in fills:
        move = side * (fill["price"] / entry_price - 1) * 100
        share = "" if fill["share"] > 0.999 else f", {percent(fill['share'] * 100)} позиции"
        lines.append(f"{REASONS[fill['reason']][0]} {fill_name(fill, count)}: <code>{price(fill['price'])}</code> "
                     f"({percent(move, True)}{share}) → <b>{money(fill['pnl'], True)}</b>  {when(fill['time'])}")
    if closed_by:
        lines.append(closed_by[1])
    realized = sum(fill["pnl"] for fill in item["all"])
    if item["closed"]:
        lines += ["", f"<b>Итог сделки: {money(realized, True)}</b> "
                      f"({percent(realized / position['margin'] * 100, True)} к марже {money(position['margin'])})"]
    else:
        left = 1 - sum(fill["share"] for fill in item["all"])
        moved = position["breakeven"] and any(fill.get("take") == 1 for fill in item["all"])
        lines += ["", f"Остаток {percent(left * 100)} позиции открыт"
                      + (f", стоп перенесён в безубыток <code>{price(entry_price)}</code>" if moved else "") + ".",
                  f"Уже зафиксировано: <b>{money(realized, True)}</b>"]
    if item["ambiguous"]:
        lines.append("⚠️ В одной минуте задеты и тейк, и стоп: засчитан худший исход, как в бэктесте.")
    opened = position.get("opened") or position["time"]                  # вход лимиткой: позиция открыта не по сигналу, а по исполнению ордера
    lines += ["", f"Вход <code>{price(entry_price)}</code> · {when(opened)} · "
                  f"в позиции {lasted(last['time'] - opened)}"]
    if totals(stats):
        lines.append(totals(stats))
    return "\n".join(lines)


def summary(items, coin, preset, stats):
    """Много позиций с новостями сразу — одним сообщением."""
    closed = [item for item in items if item["closed"]]
    total = sum(sum(f["pnl"] for f in item["all"]) for item in closed)
    wins = sum(sum(f["pnl"] for f in item["all"]) > 0 for item in closed)
    lines = [f"📋 <b>Итоги · {escape(coin)}</b>", title(preset), ""]
    if closed:
        lines.append(f"Закрыто позиций: {len(closed)}, в плюс {wins} · <b>{money(total, True)}</b>")
    if len(items) > len(closed):
        lines.append(f"Частично закрыто (остаток открыт): {len(items) - len(closed)}")
    lines.append("")
    for item in items[:LISTED]:
        position, last = item["position"], item["fills"][-1]
        value = sum(f["pnl"] for f in (item["all"] if item["closed"] else item["fills"]))
        lines.append(f"{REASONS[last['reason']][0]} {SIDES[position['side']][2]} {when(position['time'])} · "
                     f"{fill_name(last, len(position['takes'])).lower()} <code>{price(last['price'])}</code> · "
                     f"{money(value, True)}{'' if item['closed'] else ' (часть)'}")
    if len(items) > LISTED:
        lines.append(f"…и ещё {len(items) - LISTED}")
    if totals(stats):
        lines += ["", totals(stats)]
    return "\n".join(lines)


# ---------- служебные ----------
def welcome(own, coin, preset):
    """Что именно включено: чтобы параметры входа и выхода были видны до первого сигнала."""
    lines = ["🔔 <b>Сигналы включены</b>", f"{escape(coin)} · {title(preset)}"]
    if own.get("problem"):
        return "\n".join([*lines, "", f"⚠️ Сигналов не будет: {escape(own['problem'])}."])
    about = own["summary"]
    # условия входа (правила по стакану, число стрелок подряд, фильтр тренда, источник стакана) не пишем — только выходы и размер
    for side in about["sides"]:
        sign = 1 if side["side"] == "long" else -1
        takes, atr = side["exit"]["takes"], side["exit"].get("atr")
        dist = lambda value, in_atr: f"{number(value)} ATR" if in_atr else percent(value)           # расстояние: число ATR или %
        take = ", ".join(dist(t["pct"], atr and atr["take"]) + (f" ({percent(t['share'] * 100)})" if len(takes) > 1 else "") for t in takes)
        lines += ["", f"{SIDES[sign][0]} <b>{SIDES[sign][1].capitalize()}</b>",
                  *(["⚠️ Настройки входа заполнены неверно, входов не будет"] if side["need"] is None else []),
                  f"🎯 {take}   🛑 {dist(side['exit']['stop'], atr and atr['stop'])}"
                  + ("   ↪️ безубыток после тейка 1" if side["exit"]["breakeven"] else ""),
                  *([f"📐 ATR {atr['tf']}, период {atr['period']}: расстояния в ATR считаются на момент входа по закрытым свечам"] if atr else [])]
        lines.append("Позиций сразу: " + ("без лимита" if side["limit"] is None else f"не больше {side['limit']}"))
    now = about["open"]
    if about.get("limit"):
        lim = about["limit"]
        lines += ["", f"📍 Вход лимитным ордером на {percent(lim['pct'])} от цены сигнала ({LIMIT_MODE[lim['dir']]}), живёт {number(lim['ttl'])} ч; "
                      "не исполнился — сигнал пропускается. Тейки и стоп — от цены исполнения."]
    lines += ["", f"💼 На сделку {percent(about['share'])} от {'текущего' if about['compound'] else 'начального'} депозита "
                  f"{money(about['deposit'])} · плечо {number(about['leverage'])}x",
              f"🔁 Закрытие по обратному сигналу: {'да' if about['reverse'] else 'нет'}"]
    if about["weekend"]["noEntry"]:
        lines.append("🗓 В выходные позиции не открываются")
    if about["weekend"]["close"]:
        lines.append("🗓 Перед выходными (конец after-hours в пятницу) позиции закрываются")
    if now["long"] or now["short"]:
        lines.append(f"Сейчас по расчёту открыто: лонг {now['long']}, шорт {now['short']}. По ним сообщений не будет, "
                     "только по новым входам.")
    lines += ["", "Сообщение приходит, только когда сам бэктест открывает сделку. Расчёт по минутным свечам: "
                  "проскальзывание и funding не учтены."]
    return "\n".join(lines)


def hello():
    return ("✅ <b>Сигналы TradFi подключены</b>\nСюда будут приходить входы по отмеченным конфигам режима TradFi (с картинкой, "
            "тейками и стопом) и итоги по ним.")



# ---------- автоторговля ----------
def auto_head(coin, preset, exchange):
    return f"🤖 <b>Автоторговля · {escape(coin)} · {escape(exchange)}</b>\n{title(preset)}"


def auto_opened(t, rec, coin, preset, exchange, ticker, note=""):
    """Вход выполнен (или, в симуляции, был бы выполнен)."""
    side = 1 if t["side"] == "long" else -1
    dot, upper, _ = SIDES[side]
    sim = rec.get("dry")
    lines = [auto_head(coin, preset, exchange), "",
             f"{dot} <b>{upper}</b> {'(симуляция: ордер не отправлялся)' if sim else 'открыт по рынку'} · <code>{escape(ticker)}</code>",
             f"Вход ≈ <code>{price(rec['entry'])}</code> · объём {money(rec['notional'])} · плечо {number(rec['leverage'])}x · маржа {money(rec['margin'])}"]
    if rec.get("stop"):
        lines.append(f"🛑 Стоп: <code>{price(rec['stop'])}</code>")
    elif t["stop_pct"] >= t["liq_pct"]:
        lines.append("🛑 Стоп не ставится: ликвидация наступает раньше (как в расчёте)")
    for i, (level, share) in enumerate(rec.get("takes") or [], 1):
        lines.append(f"🎯 Тейк{'' if len(rec['takes']) == 1 else f' {i}'}: <code>{price(level)}</code> · {percent(share)} позиции")
    if t["breakeven"]:
        lines.append("↪️ После тейка 1 стоп переедет в безубыток")
    if note:
        lines.append(note)
    return "\n".join(lines)


def auto_limit_placed(t, rec, coin, preset, exchange, ticker, note=""):
    """Лимитный вход поставлен на биржу (или, в симуляции, был бы поставлен): стоп и тейки встанут после исполнения."""
    side = 1 if t["side"] == "long" else -1
    dot, upper, _ = SIDES[side]
    sim = rec.get("dry")
    mode = "по ходу цены" if rec["mode"] == "breakout" else "на откат"
    what = "Жду цену" if rec["mode"] == "breakout" else "Лимитка"
    lines = [auto_head(coin, preset, exchange), "",
             " · ".join([f"{dot} <b>{upper}</b>", f"вход лимиткой {mode}", *(["симуляция: ордер не отправлялся"] if sim else []), f"<code>{escape(ticker)}</code>"]),
             f"⏳ {what}: <code>{price(rec['level'])}</code> · объём {money(rec['notional'])} · плечо {number(rec['leverage'])}x · маржа {money(rec['margin'])}",
             f"Живёт до {when(rec['expires'])}; " + ("войду по рынку, когда цена дойдёт до уровня. " if rec["mode"] == "breakout" else "") + "стоп и тейки встанут после исполнения — от цены исполнения."]
    if note:
        lines.append(note)
    return "\n".join(lines)


def auto_limit_filled(t, rec, coin, preset, exchange, ticker, note=""):
    """Лимитка исполнилась: позиция открыта, стоп и тейки поставлены от цены исполнения."""
    side = 1 if t["side"] == "long" else -1
    dot, upper, _ = SIDES[side]
    lines = [auto_head(coin, preset, exchange), "",
             " · ".join(["✅ <b>ЛИМИТКА ИСПОЛНЕНА</b>", f"{dot} <b>{upper}</b>", *(["симуляция"] if rec.get("dry") else []), f"<code>{escape(ticker)}</code>"]),
             f"Вход <code>{price(rec['entry'])}</code> (уровень {price(rec['level'])}) · объём {money(rec['notional'])} · маржа {money(rec['margin'])}"]
    if rec.get("stop"):
        lines.append(f"🛑 Стоп: <code>{price(rec['stop'])}</code>")
    elif t["stop_pct"] >= t["liq_pct"]:
        lines.append("🛑 Стоп не ставится: ликвидация наступает раньше (как в расчёте)")
    for i, (level, share) in enumerate(rec.get("takes") or [], 1):
        lines.append(f"🎯 Тейк{'' if len(rec['takes']) == 1 else f' {i}'}: <code>{price(level)}</code> · {percent(share)} позиции")
    if t["breakeven"]:
        lines.append("↪️ После тейка 1 стоп переедет в безубыток")
    if note:
        lines.append(note)
    return "\n".join(lines)


def auto_limit_dropped(coin, preset, exchange, reason, level=None, sim=False):
    """Лимитный ордер снят без исполнения (срок, обратный сигнал, выключили автоторговлю): позиции не будет."""
    at = f" <code>{price(level)}</code>" if level else ""
    return f"{auto_head(coin, preset, exchange)}\n\n🚫 Лимитный ордер{at} снят{' (симуляция)' if sim else ''}: {escape(reason)}. Позиции нет."


def auto_skipped(coin, preset, exchange, reason, failed=False):
    return f"{auto_head(coin, preset, exchange)}\n\n{'⚠️ Вход не выполнен' if failed else '⏭ Вход пропущен'}: {escape(reason)}"


def auto_moved(coin, preset, exchange, stop, sim=False):
    return f"{auto_head(coin, preset, exchange)}\n\n↪️ Стоп перенесён в безубыток <code>{price(stop)}</code>{' (симуляция)' if sim else ''}"


def auto_closed(coin, preset, exchange, why, sim=False):
    return f"{auto_head(coin, preset, exchange)}\n\n🔒 Позиция закрыта по рынку{' (симуляция)' if sim else ''}: {escape(why)}"


def auto_alert(coin, preset, exchange, text):
    return f"{auto_head(coin, preset, exchange)}\n\n🚨 {escape(text)}"
