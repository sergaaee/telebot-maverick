"""Движок режима TradFi: порт dashboard/static/{strategy,backtest}.js из tradfi_smart на Python.

Правила те же, что в дашборде tradfi_smart, чтобы наборы настроек давали те же сделки (сверка с JS-эталоном — tests/test_tradfi_engine.py):
  * «стрелка» — снимок стакана, на котором выполнено хотя бы одно правило сигнала цвета up (лонг) или down (шорт);
    условия внутри правила связаны «и», правила — «или»; фильтр тренда и серия «отчётов подряд» (streakUp / streakDown, режимы each / once)
    решают, даёт ли стрелка вход;
  * вход — по закрытию минутной свечи, которая закрылась в момент снимка (не дальше MAX_ENTRY_LAG секунд до него); либо (необязательно, в tradfi_smart
    этого нет) лимитным ордером на limitPct % от цены сигнала — на откат или по ходу цены, живёт limitTtl часов (см. simulate);
  * выход: до трёх тейков с долями, стоп, перенос стопа в безубыток после первого тейка, ликвидация изолированной маржи,
    закрытие по обратному сигналу и перед выходными. Внутри свечи стоп проверяется раньше тейков, неясный порядок — худший исход;
  * все сделки идут с одного депозита (доля от депозита или от текущего счёта при сложном проценте), лимиты позиций по сторонам.

Комиссия fee — % от объёма сделки за вход и выход вместе (как в tradfi_smart). Сервис Maverick хранит комиссию за сторону:
fee = 200 * комиссия_за_сторону (в долях), см. service.fee_percent.

Ключи настроек (streakUp, streakDown, streakMode, takeCount …) оставлены прежними, чтобы наборы tradfi_smart загружались как есть.
Свечи — колонки секунд Unix: end (закрытие), o, h, l, c (объект Minutes из store.py или любой с такими полями).
"""
import copy
import math
import re
from bisect import bisect_left, bisect_right

from ..core.atr import MAX_PERIOD as ATR_MAX_PERIOD, TFS as ATR_TFS
from .week import is_weekend, next_weekend_start

BOOK_STEP = 1800            # сек между соседними снимками стакана
MAX_ENTRY_LAG = 300         # сек: на столько минутная свеча входа может отстоять от момента сигнала
SIDE_SIGN = {"long": 1, "short": -1}
COLOR_SIDE = {"up": "long", "down": "short"}
SIGN_SIDE = {1: "long", -1: "short"}
TAKE_FIELDS = ["take", "take2", "take3"]
FRAME_NAMES = {"1h": "1h", "4h": "4h", "1d": "1d", "1w": "1w", "1M": "1 мес"}
SOURCES = ("snapshot", "average", "l4")
DAY = 86400
YEAR_DAYS = 365             # контракт торгуется без выходных
INF = math.inf
NAN = math.nan

DEFAULT_EXIT = {
    "takeCount": "1", "take": "1", "take2": "2", "take3": "3", "stop": "1", "breakeven": False, "breakevenMove": "",       # breakevenMove — расширение Maverick (пусто — выключено), в наборах tradfi_smart его нет
    "stopUnit": "pct", "takeUnit": "pct", "atrTf": "15m", "atrPeriod": "14",       # расширение Maverick: стоп и тейки в % от цены входа (pct) или в числах ATR (atr: stop и take читаются как множители), таймфрейм и период ATR
    "shares": {"1": ["100"], "2": ["50", "50"], "3": ["40", "30", "30"]},       # доли позиции для каждого числа тейков
}
DEFAULT_TRADE = {
    "fee": "0", "maxLong": "1", "maxShort": "1", "reverse": False, "weekendNoEntry": False, "weekendClose": False,
    "deposit": "10000", "share": "10", "leverage": "1", "compound": False,
    "streakUp": "1", "streakDown": "1", "streakMode": "each",
    "limitPct": "0", "limitDir": "pullback", "limitTtl": "4",       # вход лимиткой: 0 % — по рынку (как в tradfi_smart)
}
# фильтр тренда: пока не отмечены и период, и таймфрейм, он не действует
DEFAULT_TREND = {
    "long": {"direction": "above", "periods": [], "frames": []},
    "short": {"direction": "below", "periods": [], "frames": []},
}
DEFAULT_SIGNALS = [
    {"color": "up", "on": True, "conditions": [{"depth": "3", "op": ">", "value": "2"}, {"depth": "5", "op": ">", "value": "1.8"}]},
    {"color": "down", "on": True, "conditions": [{"depth": "5", "op": "<=", "value": "0.9"}]},
]
OPERATORS = {
    ">": (">", lambda v, t: v > t),
    ">=": ("≥", lambda v, t: v >= t),
    "<": ("<", lambda v, t: v < t),
    "<=": ("≤", lambda v, t: v <= t),
}
CROSS_MODES = ("level", "up", "down")      # момент срабатывания условия: по уровню (как раньше), при пересечении порога вверх / вниз (расширение Maverick, только бэктест)
CROSS_TEXT = {"level": "", "up": " (пересекает вверх)", "down": " (пересекает вниз)"}
EMPTY_TRADE = {"fee": 0.0, "maxLong": INF, "maxShort": INF}     # что значит пустое поле
LIMIT_DIRS = ("pullback", "breakout")
LIMIT_MAX_PCT = 20.0
LIMIT_MAX_TTL_H = 168.0
LIMIT_REASONS = ("limit", "cancel", "pending")      # причины пропуска, связанные с лимитным входом (см. simulate)


def fmt(value):
    """Число как в правилах сигналов: 3.0 -> «3», 0.9 -> «0.9»."""
    return str(int(value)) if isinstance(value, (int, float)) and math.isfinite(value) and float(value).is_integer() else str(value)


def _is_int(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value == int(value)


def trade_rules(max_leverage):
    """Допустимые значения полей сделки; пустая комиссия означает 0."""
    return {
        "fee": lambda v: v is not None and v >= 0,
        "deposit": lambda v: v is not None and v > 0,
        "share": lambda v: v is not None and 0 < v <= 100,
        "leverage": lambda v: v is not None and 1 <= v <= max_leverage,
        "streakUp": lambda v: _is_int(v) and v >= 1,
        "streakDown": lambda v: _is_int(v) and v >= 1,
        "maxLong": lambda v: v is not None and (v == INF or (_is_int(v) and v >= 1)),
        "maxShort": lambda v: v is not None and (v == INF or (_is_int(v) and v >= 1)),
    }


def maintenance_for(max_leverage):
    """Поддерживающая маржа: половина начальной при максимальном плече инструмента."""
    return 1 / (2 * max_leverage)


# ---------- настройки ----------
def parse_value(text):
    """None — поле пустое, NaN — в нём не число."""
    clean = re.sub(r"\s", "", "" if text is None else str(text)).replace(",", ".", 1)
    if not clean:
        return None
    if "_" in clean:            # float() принимает «1_0», в JS это не число
        return NAN
    try:
        value = float(clean)
    except ValueError:
        return NAN
    return value if math.isfinite(value) and value >= 0 else NAN


def _from_thresholds(saved):
    """Пороги прежней версии панели (по два поля на глубину) превращаются в сигналы."""
    thresholds, mode = saved["thresholds"], saved.get("mode")
    signals = []
    for color, key, op in (("up", "hi", ">="), ("down", "lo", "<=")):
        found = [(depth, t) for depth, t in thresholds.items() if isinstance(t, dict) and str(t.get(key) or "").strip()]

        def number(item):
            try:
                return float(item[0])
            except ValueError:
                return 0.0
        found.sort(key=number)
        conditions = [{"depth": depth, "op": op, "value": t[key]} for depth, t in found]
        groups = [conditions] if mode == "all" else [[c] for c in conditions]
        signals.extend({"color": color, "on": True, "conditions": group} for group in groups if group)
    return signals


def normalize_strategy(saved, default_source):
    """Настройки расчёта (из интерфейса или сохранённого набора, в том числе старого вида) в нынешнем виде. default_source — стакан для старых наборов."""
    saved = saved or {}
    if isinstance(saved.get("signals"), list):
        signals = saved["signals"]
    elif isinstance(saved.get("thresholds"), dict):
        signals = _from_thresholds(saved)
    else:
        signals = copy.deepcopy(DEFAULT_SIGNALS)
    saved_trade = saved.get("trade") if isinstance(saved.get("trade"), dict) else None
    trade = {**DEFAULT_TRADE, **(saved_trade or {})}
    # прежняя галочка «одна позиция в сторону» стала лимитом: стояла — 1, снята — без ограничения
    if saved_trade is not None and "single" in saved_trade and "maxLong" not in saved_trade:
        trade["maxLong"] = trade["maxShort"] = "1" if saved_trade["single"] else ""
    trade.pop("single", None)
    # у каждой стороны свой выход; общие настройки прежней версии достаются обеим
    exits = {}
    for side in SIDE_SIGN:
        stored = ((saved_trade or {}).get("exits") or {}).get(side)
        if stored is None:
            stored = saved_trade or {}
        own = {key: stored[key] for key in DEFAULT_EXIT if key in stored}
        exits[side] = copy.deepcopy({**DEFAULT_EXIT, **own})
    trade["exits"] = exits
    saved_trend = saved.get("trend") if isinstance(saved.get("trend"), dict) else {}
    trend = {side: copy.deepcopy({**value, **(saved_trend.get(side) or {})}) for side, value in DEFAULT_TREND.items()}
    return {
        "signals": signals, "trade": trade, "trend": trend,
        "incomplete": bool(saved.get("incomplete")),
        "source": saved["source"] if saved.get("source") in SOURCES else default_source,
    }


# ---------- стрелки ----------
class Rule:
    """Сигнал: условия по глубинам стакана. state — почему он не работает (None, если работает).
    modes — момент срабатывания каждого условия (level / up / down); kind — у правила с пересечениями: enter (все условия «входят в зону порога») или leave (все «выходят из неё»);
    cs — состояние такого правила между снимками (см. _cross_step)."""
    __slots__ = ("number", "color", "conditions", "state", "matches", "modes", "kind", "cs")

    def __init__(self, number, color, conditions, state, modes=None, kind=None):
        self.number, self.color, self.conditions, self.state, self.matches = number, color, conditions, state, 0
        self.modes, self.kind = modes or ["level"] * len(conditions), kind
        self.cs = {"streak": 0, "cross": False, "fired": False, "prev": None}


def _compile(signal, number, depths):
    conditions, modes = [], []
    bad_mode = False
    for c in signal.get("conditions") or []:
        depth = str(c.get("depth"))
        target = parse_value(c.get("value"))
        op = c.get("op")
        if target is not None and depth in depths and op in OPERATORS:
            conditions.append((depths.index(depth), op, target, depth))
            mode = c.get("cross") or "level"
            bad_mode = bad_mode or mode not in CROSS_MODES
            modes.append(mode)
    # «входит в зону порога»: значение стало «>» (≥) порога — «вверх»; стало «<» (≤) порога — «вниз». «Выходит из зоны» — наоборот
    kinds = {("enter" if (mode == "up") == (cond[1] in (">", ">=")) else "leave") for cond, mode in zip(conditions, modes) if mode in ("up", "down")}
    # с ошибкой в одном из условий сигнал не работает: без этого условия он стал бы шире задуманного
    if not signal.get("on"):
        state = "выключен"
    elif any(math.isnan(c[2]) for c in conditions):
        state = "ошибка в значении"
    elif bad_mode:
        state = "ошибка в моменте срабатывания условия"
    elif not conditions:
        state = "нет значений"
    elif len(kinds) > 1:
        state = "условия с пересечением в одном правиле должны быть одного вида: либо все входят в зону порога, либо все выходят из неё"
    else:
        state = None
    return Rule(number, signal.get("color"), conditions, state, modes, next(iter(kinds)) if len(kinds) == 1 else None)


def _cross_step(rule, snapshot, incomplete, contiguous, need):
    """Шаг правила с условиями «при пересечении» на одном снимке, состояние rule.cs не меняется: (сработало, нельзя решить, новое состояние, длина серии).

    Условия правила: обычные (level) должны выполняться на снимке, условия с пересечением — пересекать порог. Серия — подряд идущие снимки, где выполнены ВСЕ условия правила (в обычном смысле).
    enter (условия входят в зону порога): правило срабатывает один раз за серию на снимке, где серия набрала need стрелок подряд (need — «отчётов подряд» цвета);
      серия должна начаться с пересечения: на прошлом снимке все условия с пересечением были за порогом.
    leave (условия выходят из зоны): правило срабатывает на снимке, где все условия с пересечением вышли за порог при выполненных остальных,
      а до этого серия из не менее чем need снимков подряд была в зоне.
    Прошлый снимок должен быть соседним (без пропусков) и известным — иначе пересечения нет."""
    cs = rule.cs if contiguous else {"streak": 0, "cross": False, "fired": False, "prev": None}
    zs = []
    for index, op, target, _ in rule.conditions:
        value = snapshot.ratios[index]
        zs.append(None if value is None or (not snapshot.ok[index] and not incomplete) else OPERATORS[op][1](value, target))
    crossing = [i for i, mode in enumerate(rule.modes) if mode != "level"]
    others = [i for i in range(len(zs)) if i not in crossing]
    cur = [zs[i] for i in crossing]
    full = all(z is True for z in zs)
    fire = False
    if rule.kind == "enter":
        unknown = any(z is None for z in zs) and not any(z is False for z in zs)
        if full:
            streak = cs["streak"] + 1
            cross = cs["cross"] if cs["streak"] else (cs["prev"] is not None and all(p is False for p in cs["prev"]))
            fire = need is not None and streak >= need and cross and not cs["fired"]
            new = {"streak": streak, "cross": cross, "fired": cs["fired"] or fire, "prev": cur}
        else:
            new = {"streak": 0, "cross": False, "fired": False, "prev": cur}
        return fire, unknown, new, new["streak"]
    unknown = any(z is None for z in zs) and not any(zs[i] is False for i in others)
    fire = (need is not None and cs["streak"] >= need and cs["prev"] is not None and all(p is True for p in cs["prev"])
            and all(zs[i] is True for i in others) and all(z is False for z in cur))
    new = {"streak": cs["streak"] + 1 if full else 0, "cross": False, "fired": False, "prev": cur}
    return fire, unknown, new, cs["streak"]


def _check(rule, snapshot, incomplete):
    """True / False; None — решить нельзя, нужные данные стакана неполные."""
    unknown = False
    for index, op, target, _ in rule.conditions:
        value = snapshot.ratios[index]
        if value is None or (not snapshot.ok[index] and not incomplete):
            unknown = True
        elif not OPERATORS[op][1](value, target):
            return False
    return None if unknown else True


def describe_rule(rule):
    return " и ".join(f"{depth} % {OPERATORS[op][0]} {fmt(target)}{CROSS_TEXT.get(mode, '')}" for (_, op, target, depth), mode in zip(rule.conditions, rule.modes))


def _trend_combos(own, meta):
    """Отмеченные сочетания «таймфрейм × период» стороны: (таймфрейм, период, номер отметки в снимке)."""
    frames, periods = meta["frames"], meta["periods"]
    return [(frame, period, f * len(periods) + p)
            for f, frame in enumerate(frames) for p, period in enumerate(periods)
            if frame in own["frames"] and period in own["periods"]]


def _trend_block(snapshot, direction, combos):
    """None — снимок прошёл фильтр; иначе сочетания, где цена по другую сторону EMA (against) или EMA ещё нет (unknown)."""
    wanted = 1 if direction == "above" else -1
    failed = [c for c in combos if snapshot.trend[c[2]] != wanted]
    if not failed:
        return None

    def name(c):
        return f"EMA {c[1]} ({FRAME_NAMES[c[0]]})"
    return {"against": [name(c) for c in failed if snapshot.trend[c[2]] != 0],
            "unknown": [name(c) for c in failed if snapshot.trend[c[2]] == 0]}


class Scanner:
    """Идёт по снимкам стакана по порядку и решает, какие на них стрелки и дают ли они вход.

    settings — после normalize_strategy, depths (подписи) и trend (frames, periods) — из данных базы, rules — trade_rules.
    """

    def __init__(self, settings, depths, trend, rules):
        self.settings = settings
        self.signals = [_compile(signal, i + 1, depths) for i, signal in enumerate(settings["signals"])]
        self.active = [rule for rule in self.signals if not rule.state]
        self.cross = any(rule.kind for rule in self.active)        # есть правила с условиями «при пересечении» (расширение Maverick)
        self.once = settings["trade"].get("streakMode") == "once"
        self.required = {}      # сколько стрелок подряд нужно для входа; None — поле заполнено неверно
        for color, name in (("up", "streakUp"), ("down", "streakDown")):
            value = parse_value(settings["trade"].get(name))
            self.required[color] = value if rules[name](value) else None
        self.combos = {"up": _trend_combos(settings["trend"]["long"], trend), "down": _trend_combos(settings["trend"]["short"], trend)}
        self.run = {"up": 0, "down": 0}         # стрелок подряд к текущему снимку
        self.previous_time = None

    def _arrow(self, snapshot, color, before):
        """Стрелка цвета color на снимке, до которого подряд было before таких же."""
        combos = self.combos[color]
        blocked = _trend_block(snapshot, self.settings["trend"][COLOR_SIDE[color]]["direction"], combos) if combos else None
        length = 0 if blocked else before + 1      # отфильтрованная стрелка не сигнал: серию она прерывает
        need = self.required[color]
        entry = (not blocked) and need is not None and (length == need if self.once else length >= need)
        return {"trend": blocked, "length": length, "need": need, "entry": entry}

    def _fired(self, snapshot, color, length):
        """Стрелка от правила с пересечением: оно уже само набрало серию, поэтому вход — сразу (режим each / once к нему не относится: правило срабатывает один раз за пересечение)."""
        combos = self.combos[color]
        blocked = _trend_block(snapshot, self.settings["trend"][COLOR_SIDE[color]]["direction"], combos) if combos else None
        need = self.required[color]
        return {"trend": blocked, "length": length, "need": need, "entry": (not blocked) and need is not None}

    def _step_cross(self, snapshot, contiguous, commit):
        """Правила с пересечениями на снимке: ([(правило, длина серии)] сработавшие, есть неизвестные). commit — сохранить их состояние (next), иначе серию не двигаем (peek)."""
        fired, unknown = [], False
        for rule in self.active:
            if not rule.kind:
                continue
            fire, unk, new, length = _cross_step(rule, snapshot, self.settings["incomplete"], contiguous, self.required[rule.color])
            if commit:
                rule.cs = new
            if fire:
                fired.append((rule, length))
            elif unk:
                unknown = True
        return fired, unknown

    def next(self, snapshot):
        """Следующий снимок: {hits, unknown, arrows: {up?, down?: {trend, length, need, entry}}}."""
        hits = []
        unknown = False
        incomplete = self.settings["incomplete"]
        contiguous = self.previous_time is not None and snapshot.time - self.previous_time <= BOOK_STEP
        for rule in self.active:
            if rule.kind:
                continue
            result = _check(rule, snapshot, incomplete)
            if result:
                hits.append(rule)
                rule.matches += 1
            elif result is None:
                unknown = True
        fired, unk = self._step_cross(snapshot, contiguous, True) if self.cross else ([], False)
        unknown = unknown or unk
        if fired:
            for rule, _ in fired:
                rule.matches += 1
            hits = [rule for rule in self.active if rule in hits or any(rule is f for f, _ in fired)]      # правила в порядке настроек
        # пропущенный снимок прерывает серию так же, как снимок без стрелки
        if not contiguous:
            self.run["up"] = self.run["down"] = 0
        self.previous_time = snapshot.time
        arrows = {}
        for color in ("up", "down"):
            own = [n for rule, n in fired if rule.color == color]
            if any(rule.color == color and not rule.kind for rule in hits):
                arrows[color] = self._arrow(snapshot, color, self.run[color])
                self.run[color] = arrows[color]["length"]
                if own:
                    arrows[color]["entry"] = arrows[color]["entry"] or self._fired(snapshot, color, max(own))["entry"]
            else:
                self.run[color] = 0
                if own:
                    arrows[color] = self._fired(snapshot, color, max(own))
        return {"hits": hits, "unknown": unknown, "arrows": arrows}

    def peek(self, snapshot):
        """Чем стали бы стрелки незаконченной получасовки: [{color, rules, trend, length, need, entry}]; серию не двигает."""
        found = []
        contiguous = self.previous_time is not None and snapshot.time - self.previous_time <= BOOK_STEP
        fired = self._step_cross(snapshot, contiguous, False)[0] if self.cross else []
        for color in ("up", "down"):
            level = [rule for rule in self.active if rule.color == color and not rule.kind and _check(rule, snapshot, self.settings["incomplete"])]
            own = [(rule, n) for rule, n in fired if rule.color == color]
            if not level and not own:
                continue
            hits = [rule for rule in self.active if rule in level or any(rule is f for f, _ in own)]
            if level:
                arrow = self._arrow(snapshot, color, self.run[color] if contiguous else 0)
                if own:
                    arrow["entry"] = arrow["entry"] or self._fired(snapshot, color, max(n for _, n in own))["entry"]
            else:
                arrow = self._fired(snapshot, color, max(n for _, n in own))
            found.append({"color": color, "rules": hits, **arrow})
        return found


# ---------- входы ----------
def first_ending_at(end, moment):
    """Номер первой свечи, закрывшейся не раньше moment."""
    return bisect_left(end, moment)


def entry_minute(end, moment):
    """Номер минутной свечи входа: закрывшейся в момент moment или чуть раньше; -1, если такой нет."""
    i = bisect_left(end, moment)
    if i >= len(end) or end[i] != moment:
        i -= 1
    return i if i >= 0 and moment - end[i] <= MAX_ENTRY_LAG else -1


def minute_entries(book, arrows_at, end):
    """Входы по минутным свечам из стрелок, дающих вход. arrows_at(снимок) — arrows этого снимка.

    Возвращает (entries [(index, side)] по возрастанию, time_of {(index, side): время снимка}, missing — входов без минутной свечи).
    """
    entries = []
    time_of = {}
    missing = 0
    for snapshot in book:
        for color in ("up", "down"):
            arrow = arrows_at(snapshot).get(color)
            if not arrow or not arrow["entry"]:
                continue
            side = SIDE_SIGN[COLOR_SIDE[color]]
            index = entry_minute(end, snapshot.time)
            if index < 0:
                missing += 1
            else:
                entries.append((index, side))
                time_of[(index, side)] = snapshot.time
    return entries, time_of, missing


# ---------- параметры сделки ----------
def _total(values):
    """Сумма слева направо, как reduce в JS (sum() в Python 3.12+ складывает дроби иначе — результаты расходились бы в последних разрядах)."""
    total = 0.0
    for value in values:
        total += value
    return total


def _positive(value):
    return value is not None and value > 0


def parse_exit(exit_):
    """Выход одной стороны из полей: {levels, shares, stop, problem, value}; value = {takes, stop, breakeven, move, atr} или None, если поля заполнены неверно.
    move — «в безубыток после движения цены в пользу на move %» (None — выключено; поле breakevenMove пустое или 0).
    atr — None, пока и стоп, и тейки в %; иначе {stop, take: что задано в ATR, tf, period}: тогда takes[].pct и stop — числа ATR, а не % (см. resolve_levels)."""
    count = parse_value(exit_.get("takeCount"))
    n = int(count) if count is not None and _is_int(count) and 1 <= count <= 3 else 0
    if not n:
        return {"levels": [], "shares": [], "stop": None, "problem": "Число тейков — от 1 до 3.", "value": None}
    levels = [parse_value(exit_.get(name)) for name in TAKE_FIELDS[:n]]
    shares = [parse_value(v) for v in (exit_.get("shares") or {}).get(str(n), [])]
    stop = parse_value(exit_.get("stop"))
    move = parse_value(exit_.get("breakevenMove"))
    units = {k: exit_.get(k) or "pct" for k in ("stopUnit", "takeUnit")}
    atr_tf, atr_period = exit_.get("atrTf") or DEFAULT_EXIT["atrTf"], parse_value(exit_.get("atrPeriod"))
    if atr_period is None:
        atr_period = float(DEFAULT_EXIT["atrPeriod"])
    in_atr = "atr" in units.values()
    if len(shares) != n or not all(_positive(v) for v in levels + shares):
        problem = "Уровень и доля каждого тейка должны быть числами больше нуля."
    elif any(level <= levels[i - 1] for i, level in enumerate(levels) if i > 0):
        problem = "Каждый следующий тейк должен быть дальше предыдущего."
    elif abs(_total(shares) - 100) > 0.01:
        problem = f"Доли тейков в сумме {fmt(_total(shares)).replace('.', ',')} %, нужно 100 %."
    elif not _positive(stop):
        problem = "Стоп-лосс должен быть больше нуля."
    elif move is not None and math.isnan(move):
        problem = "«В безубыток после движения» — число больше нуля (или пусто)."
    elif any(u not in ("pct", "atr") for u in units.values()):
        problem = "Стоп и тейки задаются в процентах или в ATR."
    elif in_atr and atr_tf not in ATR_TFS:
        problem = f"ATR: таймфрейм — один из {', '.join(ATR_TFS)}."
    elif in_atr and not (_is_int(atr_period) and 1 <= atr_period <= ATR_MAX_PERIOD):
        problem = f"ATR: период — целое число от 1 до {ATR_MAX_PERIOD}."
    else:
        problem = ""
    value = None if problem else {
        "takes": [{"pct": pct, "share": shares[i] / 100} for i, pct in enumerate(levels)],
        "stop": stop, "breakeven": bool(exit_.get("breakeven")) and n > 1, "move": move or None,
        "atr": {"stop": units["stopUnit"] == "atr", "take": units["takeUnit"] == "atr", "tf": atr_tf, "period": int(atr_period)} if in_atr else None}
    return {"levels": levels, "shares": shares, "stop": stop, "problem": problem, "value": value}


def parse_trade(trade, rules):
    """Числовые поля сделки; None там, где поле не заполнено или заполнено неверно."""
    out = {}
    for name, valid in rules.items():
        value = parse_value(trade.get(name))
        if value is None:
            value = EMPTY_TRADE.get(name)
        out[name] = value if value is not None and valid(value) else None
    return out


def parse_limit(trade):
    """Вход лимиткой из полей сделки: (limit, problem). limit — {pct, dir, ttl} (ttl в часах) или None, если вход по рынку; problem — что заполнено неверно."""
    pct = parse_value(trade.get("limitPct"))
    if pct is None or pct == 0:
        return None, ""
    direction = trade.get("limitDir") or "pullback"
    ttl = parse_value(trade.get("limitTtl"))
    if ttl is None:
        ttl = float(DEFAULT_TRADE["limitTtl"])
    if math.isnan(pct) or not 0 < pct <= LIMIT_MAX_PCT:
        return None, f"Вход лимиткой: движение цены от 0 до {fmt(LIMIT_MAX_PCT)} %."
    if direction not in LIMIT_DIRS:
        return None, "Вход лимиткой: направление — на откат или по ходу цены."
    if math.isnan(ttl) or not 0 < ttl <= LIMIT_MAX_TTL_H:
        return None, f"Вход лимиткой: срок ордера — от 0 до {fmt(LIMIT_MAX_TTL_H)} часов."
    return {"pct": pct, "dir": direction, "ttl": ttl}, ""


def simulation_params(trade, values, exits, max_leverage, limit=None):
    """Параметры для simulate из полей сделки: values — parse_trade, exits {long, short} — value из parse_exit, limit — parse_limit. None, если что-то заполнено неверно."""
    if any(v is None for v in exits.values()) or any(v is None for v in values.values()):
        return None
    return {
        **values, "limit": limit,
        "exits": {SIDE_SIGN[side]: exit_ for side, exit_ in exits.items()},
        "limits": {1: values["maxLong"], -1: values["maxShort"]},
        "reverse": bool(trade.get("reverse")), "compound": bool(trade.get("compound")), "maintenance": maintenance_for(max_leverage),
        "weekend": {"noEntry": bool(trade.get("weekendNoEntry")), "close": bool(trade.get("weekendClose"))},
    }


# ---------- сделки ----------
def _reached(price, level, direction):
    """price уже на уровне или за ним в сторону direction (+1 вверх, -1 вниз)."""
    return direction * (price - level) >= 0


def liquidation_move(side, leverage, maintenance):
    """На сколько процентов цена должна пойти против позиции side до ликвидации (изолированная маржа Hyperliquid)."""
    return (100 * (1 / leverage - maintenance)) / (1 - side * maintenance)


def reversal_minutes(entries):
    """Разворотные сигналы из входов [(index, side)]: для каждой стороны позиции минуты (по возрастанию), на закрытии которых пришёл вход в обратную сторону.

    Минута, где входы есть сразу в обе стороны, направления не задаёт и ничего не закрывает.
    """
    found = {}
    for index, side in entries:
        found.setdefault(index, set()).add(side)
    closes = {1: [], -1: []}
    for index in sorted(found):
        sides = found[index]
        if len(sides) == 1:
            closes[-1 if 1 in sides else 1].append(index)
    return closes


def _first_after(sorted_list, value):
    """Первое число отсортированного списка, большее value; INF, если такого нет."""
    i = bisect_right(sorted_list, value)
    return sorted_list[i] if i < len(sorted_list) else INF


class Fill:
    """Исполнение: свеча, цена, доля позиции, причина take|stop|breakeven|liquidation|reverse|weekend, номер тейка, результат $."""
    __slots__ = ("index", "price", "share", "reason", "take", "pnl")

    def __init__(self, index, price, share, reason, take=None):
        self.index, self.price, self.share, self.reason, self.take, self.pnl = index, price, share, reason, take, None


class Trade:
    """Сделка. entry_index — свеча сигнала (вход по рынку — по её закрытию). При входе лимиткой позиция открывается позже, внутри свечи fill_index,
    по цене entry (limit_level — уровень ордера, ref — цена сигнала, от которой он отсчитан); у входа по рынку fill_index равен None."""
    __slots__ = ("side", "entry_index", "entry", "takes", "stop", "liquidation", "fills", "exit_index", "ambiguous",
                 "margin", "size", "locked", "settled", "pnl", "cash", "fill_index", "limit_level", "ref", "be_index", "stop_pct", "takes_pct", "atr")

    def __init__(self, side, entry_index, entry, takes, stop, liquidation, fills, exit_index, ambiguous):
        self.side, self.entry_index, self.entry, self.takes, self.stop = side, entry_index, entry, takes, stop
        self.liquidation, self.fills, self.exit_index, self.ambiguous = liquidation, fills, exit_index, ambiguous
        self.margin = self.size = self.locked = self.pnl = self.cash = None     # cash — счёт (закрытые результаты) на момент входа
        self.settled = 0
        self.fill_index = self.limit_level = self.ref = None
        self.be_index = None            # свеча, где стоп перенесён в безубыток по движению цены (breakevenMove); None — не переносился
        self.stop_pct = None            # стоп и тейки сделки в % от цены входа, как они применены (при задании в ATR — пересчитанные по ATR на вход); takes_pct — по тейкам
        self.takes_pct = ()
        self.atr = None                 # ATR (в цене) на вход, если стоп или тейки заданы в ATR

    @property
    def open_index(self):
        """Свеча, на которой позиция открыта: у входа по рынку — свеча сигнала (вход по её закрытию), у лимитки — свеча исполнения."""
        return self.entry_index if self.fill_index is None else self.fill_index

    @property
    def first_float(self):
        """Первая свеча, на закрытии которой позиция уже переоценивается."""
        return self.entry_index + 1 if self.fill_index is None else self.fill_index


def fill_pnl(trade, fill, fee):
    """Результат исполнения fill сделки (side, entry, margin, size), $: комиссия fee % берётся с объёма, потерять больше изолированной маржи нельзя."""
    move = ((trade.side * (fill.price - trade.entry)) / trade.entry) * 100 - fee      # % за вычетом комиссии
    stake = trade.margin * fill.share
    return -stake if fill.reason == "liquidation" else max((trade.size * fill.share * move) / 100, -stake)


def weekend_close_index(end, index):
    """Свеча, на закрытии которой позиция, открытая на свече index, закрывается перед выходными: первая, закрывшаяся не раньше их начала; len(end), если данные до него ещё не дошли."""
    return first_ending_at(end, next_weekend_start(end[index]))


def run_trade(m, entry_index, side, targets, stop_pct, liquidation_pct=INF, breakeven=False, close_at=INF, weekend_at=INF, fill=None, be_move=None):
    """Сделка side (+1 лонг, -1 шорт), открытая по закрытию свечи entry_index.

    targets — тейки по возрастанию [{pct, share}] (сумма share равна 1); breakeven: после первого тейка стоп переносится на цену входа;
    close_at / weekend_at — свеча разворотного сигнала / закрытия перед выходными: что не закрылось раньше, закрывается по её закрытию.
    Если порядок цен внутри свечи неизвестен, засчитывается неблагоприятный исход (ambiguous).
    fill — (свеча, цена, неясно) исполнения лимитного ордера, поставленного по сигналу на свече entry_index: позиция открывается внутри свечи
    fill[0] по цене fill[1] (уровни считаются от неё). В свече исполнения тейки не засчитываются (порядок цен внутри минуты неизвестен),
    а стоп проверяется; неясно — стоп там мог сработать раньше исполнения (вход по ходу цены), тогда засчитывается стоп и ambiguous.
    be_move — расширение Maverick: стоп переносится на цену входа, когда цена ушла в пользу позиции на be_move % (не дожидаясь тейка; None — выключено). Порядок внутри свечи тот же,
    что у переноса после тейка: стоп, достигнутый в той же свече, сработает раньше (и если свеча дошла до уровня переноса, это ambiguous); дошла до уровня и вернулась ко входу — безубыток.
    """
    opens, highs, lows, closes = m.o, m.h, m.l, m.c
    entry = closes[entry_index] if fill is None else fill[1]

    def level(pct):                  # уровень на pct % против позиции
        return entry * (1 - (side * pct) / 100)

    takes = [level(-t["pct"]) for t in targets]
    liquidation = level(liquidation_pct) if math.isfinite(liquidation_pct) else None
    state = {"protection": level(min(stop_pct, liquidation_pct)), "breakeven": False, "remaining": 1.0, "next": 0}
    move_level = level(-be_move) if be_move else None          # цена, дойдя до которой позиция переносит стоп в безубыток
    move_at = None
    ambiguous = False
    fills = []
    last_at = min(close_at, weekend_at)          # дольше этой свечи позиция не держится
    count = len(targets)

    def take_profit(index, price):
        n = state["next"]
        share = state["remaining"] if n == count - 1 else targets[n]["share"]
        fills.append(Fill(index, price, share, "take", n + 1))
        state["remaining"] -= share
        state["next"] = n + 1
        if breakeven and state["next"] == 1:
            state["protection"] = entry
            state["breakeven"] = True

    def close_rest(index, price):
        liquidated = liquidation is not None and _reached(price, liquidation, -side)
        reason = "liquidation" if liquidated else "breakeven" if state["breakeven"] else "stop"
        fills.append(Fill(index, price, state["remaining"], reason))
        state["remaining"] = 0

    i = entry_index + 1 if fill is None else fill[0]
    total = len(closes)
    while i < total and state["remaining"] > 0:
        open_, high, low, close = opens[i], highs[i], lows[i], closes[i]
        worst, best = (low, high) if side > 0 else (high, low)
        if fill is not None and i == fill[0]:           # свеча исполнения лимитки: только стоп (тейки здесь не считаются) и закрытие по сигналу
            if _reached(worst, state["protection"], -side):
                ambiguous = ambiguous or bool(fill[2])
                close_rest(i, state["protection"])
                break
            if i == last_at:
                fills.append(Fill(i, close, state["remaining"], "weekend" if i == weekend_at else "reverse"))
                state["remaining"] = 0
            i += 1
            continue
        # разрыв: свеча открылась уже за уровнем, исполнение по цене открытия
        if _reached(open_, state["protection"], -side):
            close_rest(i, open_)
            break
        while state["next"] < count and _reached(open_, takes[state["next"]], side):
            take_profit(i, open_)
        if state["remaining"] <= 0:
            break
        if move_level is not None and not state["breakeven"] and _reached(open_, move_level, side):          # свеча открылась уже за уровнем переноса
            state["protection"], state["breakeven"], move_at = entry, True, i
        if _reached(worst, state["protection"], -side):
            if _reached(best, takes[state["next"]], side) or (move_level is not None and not state["breakeven"] and _reached(best, move_level, side)):
                ambiguous = True
            close_rest(i, state["protection"])
            break
        was_at_breakeven = state["breakeven"]
        while state["next"] < count and _reached(best, takes[state["next"]], side):
            take_profit(i, takes[state["next"]])
        if move_level is not None and not state["breakeven"] and state["remaining"] > 0 and _reached(best, move_level, side):
            state["protection"], state["breakeven"], move_at = entry, True, i                          # цена ушла в пользу на be_move %: стоп в безубыток
        # безубыток включился внутри этой свечи: не вернулась ли цена ко входу уже после тейка
        if not was_at_breakeven and state["breakeven"] and state["remaining"] > 0:
            closed_back = _reached(close, entry, -side)
            # экстремум против позиции в самом открытии был раньше тейка
            if closed_back or (worst != open_ and _reached(worst, entry, -side)):
                if not closed_back:
                    ambiguous = True
                close_rest(i, entry)
        # сигнал приходит на закрытии свечи: тейки и стоп внутри неё успевают сработать раньше
        if i == last_at and state["remaining"] > 0:
            fills.append(Fill(i, close, state["remaining"], "weekend" if i == weekend_at else "reverse"))
            state["remaining"] = 0
        i += 1
    exit_index = INF if state["remaining"] > 0 else fills[-1].index
    trade = Trade(side, entry_index, entry, takes, level(stop_pct), liquidation, fills, exit_index, ambiguous)
    trade.stop_pct, trade.takes_pct = stop_pct, [t["pct"] for t in targets]
    if fill is not None:
        trade.fill_index = fill[0]
    trade.be_index = move_at
    return trade


def limit_level(ref, side, limit):
    """Уровень лимитного ордера на вход от цены сигнала ref: на откат — лонг ниже, шорт выше; по ходу цены — наоборот (стоп-вход)."""
    shift = side * limit["pct"] / 100
    return ref * (1 - shift) if limit["dir"] == "pullback" else ref * (1 + shift)


def limit_fill(m, index, side, limit, last):
    """Исполнение лимитки по сигналу на свече index: (свеча, цена, неясно) или None, если свечи index+1 … last её не исполнили.

    Ордер ставится в момент закрытия свечи сигнала от её цены закрытия. На откат он исполняется, когда цена дошла до уровня (по уровню, а если
    свеча открылась за ним — по цене открытия, это лучше уровня); по ходу цены — наоборот: стоп-вход, при гэпе по открытию. неясно — вход по ходу
    цены: минимум (максимум) свечи мог быть раньше исполнения, тогда стоп в этой же свече сработал бы до входа.
    """
    level = limit_level(m.c[index], side, limit)
    pullback = limit["dir"] == "pullback"
    for j in range(index + 1, last + 1):
        open_, high, low = m.o[j], m.h[j], m.l[j]
        if pullback:
            if (low <= level) if side > 0 else (high >= level):
                return j, (min(level, open_) if side > 0 else max(level, open_)), False
        elif (high >= level) if side > 0 else (low <= level):
            return j, (max(level, open_) if side > 0 else min(level, open_)), True
    return None


def limit_deadline(entry_end, limit, weekend):
    """Момент (секунды Unix), когда ордер по сигналу, закрывшему свечу в entry_end, снимается: срок жизни limit.ttl часов, но не дальше начала выходных,
    если сделки в них не открываются или закрываются (ордер, пережив пятницу, исполнился бы уже без присмотра)."""
    deadline = entry_end + limit["ttl"] * 3600
    if weekend and (weekend.get("noEntry") or weekend.get("close")):
        deadline = min(deadline, next_weekend_start(entry_end))
    return deadline


def limit_order(m, index, side, limit, cancel_at, weekend):
    """Судьба лимитного ордера по сигналу на свече index: (исполнение | None, причина, до какой свечи ордер ещё стоит).

    Ордер живёт limit.ttl часов (limit_deadline), но не дольше обратного сигнала cancel_at (свеча; его исполнение до этой свечи включительно).
    Причина (если не исполнен): limit — не исполнился за срок, cancel — отменён обратным сигналом, pending — данные кончились раньше срока,
    ордер ещё может исполниться. Ордер, который не исполнится, занимает место до свечи until (INF — бессрочно).
    """
    end = m.end
    deadline = limit_deadline(end[index], limit, weekend)
    wall = deadline != end[index] + limit["ttl"] * 3600                         # срок обрезан выходными: в свечах, закрывшихся в момент начала выходных, ордера уже нет
    last_ttl = (bisect_left(end, deadline) if wall else bisect_right(end, deadline)) - 1
    until = bisect_left(end, deadline)                                            # с этой свечи срок ордера вышел
    last = min(last_ttl, cancel_at)
    found = limit_fill(m, index, side, limit, min(last, len(end) - 1))
    if found:
        return found, None, None
    if cancel_at <= last_ttl:
        return None, "cancel", cancel_at
    if end[-1] < deadline:
        return None, "pending", INF
    return None, "limit", until


def planned_trade(side, index, entry, targets, stop_pct, liquidation_pct):
    """Сделка-план для ордера, который ещё не исполнен: уровни тейков, стопа и ликвидации от цены ордера entry, исполнений нет."""
    def level(pct):
        return entry * (1 - (side * pct) / 100)
    liquidation = level(liquidation_pct) if math.isfinite(liquidation_pct) else None
    plan = Trade(side, index, entry, [level(-t["pct"]) for t in targets], level(stop_pct), liquidation, [], INF, False)
    plan.stop_pct, plan.takes_pct = stop_pct, [t["pct"] for t in targets]
    return plan


def resolve_levels(m, index, exit_):
    """(тейки [{pct, share}], стоп %, ATR | None) для входа по сигналу на свече index. В % — как в настройках. В ATR расстояния пересчитываются в % от цены сигнала
    (закрытие свечи index): число × ATR последней закрытой свечи таймфрейма на конец свечи index / цена × 100; для входа лимиткой процент остаётся тем же и применяется к цене исполнения.
    None — ATR недоступен (закрытых свечей таймфрейма меньше периода или ATR равен нулю): сигнал пропускается."""
    atr = exit_.get("atr")
    if not atr:
        return exit_["takes"], exit_["stop"], None
    value = m.atr(atr["tf"], atr["period"])(m.end[index])
    if value is None:
        return None
    k = value / m.c[index] * 100
    takes = [{**t, "pct": t["pct"] * k} for t in exit_["takes"]] if atr["take"] else exit_["takes"]
    return takes, (exit_["stop"] * k if atr["stop"] else exit_["stop"]), value


class Skipped(list):
    """Пропуски simulate [(сторона, свеча сигнала, причина)]. orders — ордера на вход лимиткой, которые не исполнились (limit, cancel) или ещё ждут исполнения (pending):
    {(свеча сигнала, сторона): сделка-план с маржой и размером}."""

    def __init__(self, *args):
        super().__init__(*args)
        self.orders = {}


def simulate(m, entries, params):
    """Сделки по входам [(index, side)] по возрастанию index (вход по закрытию свечи index) с одного депозита.

    Маржа сделки — share % от начального депозита (compound: от текущего), объём — маржа * leverage; комиссия fee % берётся с объёма.
    Частичный выход освобождает такую же часть маржи и сразу добавляет свой результат к депозиту. limits {1: n, -1: n} — сколько позиций
    одной стороны может быть открыто сразу (INF — сколько угодно): пока лимит занят, новые сигналы этой стороны пропускаются.
    exits {1: выход, -1: выход} — тейки, стоп и безубыток каждой стороны. params.reversals (из reversal_minutes): позиция закрывается и на
    первом следующем обратном сигнале, даже если сделка по нему в этом расчёте не открывается. params.weekend {noEntry, close}: не открывать
    сделки в выходные; закрывать позиции перед ними. Возвращает (trades, skipped [(side, entry_index, reason: weekend|busy|funds|atr|limit|cancel|pending)]).

    params.limit {pct, dir, ttl} (None — по рынку): вход не по закрытию свечи сигнала, а лимитным ордером от этой цены (см. limit_order). Пока ордер
    стоит, он занимает место в лимите позиций стороны и резервирует маржу. Не исполнился за срок — limit, снят обратным сигналом (при reverse) — cancel,
    ещё ждёт исполнения, а данные кончились — pending (в итогах это не пропуск). Исполненный ордер — обычная сделка с входом внутри свечи fill_index.
    """
    exits, fee, deposit, share = params["exits"], params["fee"], params["deposit"], params["share"]
    leverage, compound, maintenance = params["leverage"], params["compound"], params["maintenance"]
    limits = params["limits"]
    limit = params.get("limit")
    reversals = params.get("reversals")
    weekend = params.get("weekend") or {}
    end = m.end
    trades, skipped = [], Skipped()
    cash = deposit                      # депозит с учётом закрытых сделок
    open_trades = []
    waiting = []                        # ордера, которые не исполнятся, но ещё стоят: (сторона, маржа, свеча, с которой они сняты)
    for index, side in entries:
        alive = []
        for trade in open_trades:
            while trade.settled < len(trade.fills) and trade.fills[trade.settled].index <= index:
                done = trade.fills[trade.settled]
                cash += done.pnl
                trade.locked -= trade.margin * done.share
                trade.settled += 1
            if trade.exit_index > index:
                alive.append(trade)
        open_trades = alive
        waiting = [w for w in waiting if w[3] > index]
        locked = _total(trade.locked for trade in open_trades) + _total(w[1] for w in waiting)
        # без сложного процента маржа от начального депозита, но не больше того, что на счёте осталось
        margin = min(((cash if compound else deposit) * share) / 100, cash)
        if weekend.get("noEntry") and is_weekend(end[index]):
            reason = "weekend"
        elif sum(1 for trade in open_trades if trade.side == side) + sum(1 for w in waiting if w[0] == side) >= limits[side]:
            reason = "busy"
        elif not (margin >= 0.01) or margin > cash - locked + 1e-9:
            reason = "funds"
        else:
            reason = None
        if reason:
            skipped.append((side, index, reason))
            continue
        exit_ = exits[side]
        resolved = resolve_levels(m, index, exit_)
        if resolved is None:
            skipped.append((side, index, "atr"))
            continue
        takes, stop_pct, atr_value = resolved
        close_at = _first_after(reversals[side], index) if reversals else INF
        fill = None
        if limit:
            fill, why, until = limit_order(m, index, side, limit, close_at, weekend)
            if fill is None:
                skipped.append((side, index, why))
                waiting.append((side, margin, index, until))
                plan = planned_trade(side, index, limit_level(m.c[index], side, limit), takes, stop_pct, liquidation_move(side, leverage, maintenance))
                plan.atr = atr_value
                plan.ref, plan.limit_level, plan.margin, plan.size, plan.locked, plan.cash = m.c[index], plan.entry, margin, margin * leverage, margin, cash
                skipped.orders[(index, side)] = plan
                continue
        at = index if fill is None else fill[0]
        weekend_at = weekend_close_index(end, at) if weekend.get("close") else INF
        trade = run_trade(m, index, side, takes, stop_pct, liquidation_move(side, leverage, maintenance),
                          exit_["breakeven"], close_at, weekend_at, fill, exit_.get("move"))
        trade.atr = atr_value
        if fill is not None:
            trade.ref, trade.limit_level = m.c[index], limit_level(m.c[index], side, limit)
        trade.margin, trade.size, trade.locked, trade.cash = margin, margin * leverage, margin, cash
        for fill_ in trade.fills:
            fill_.pnl = fill_pnl(trade, fill_, fee)
        # итог сделки известен, только когда позиция закрыта целиком
        trade.pnl = None if trade.exit_index == INF else _total(f.pnl for f in trade.fills)
        trades.append(trade)
        open_trades.append(trade)
    return trades, skipped


# ---------- статистика (как в «Всего» дашборда; нужна для сверки с сохранёнными результатами наборов) ----------
def _accumulate(curve, initial):
    total = initial
    for i, change in enumerate(curve):
        total += change
        curve[i] = total
    return curve


def equity_curve(m, trades, start, deposit):
    """Капитал на закрытие каждой свечи начиная с start: закрытые сделки плюс переоценка открытых."""
    closes = m.c
    curve = [0.0] * (len(closes) - start)       # сначала изменения по свечам, потом сумма
    for trade in trades:
        last = trade.exit_index if trade.pnl is not None else len(closes) - 1
        previous = realized = 0.0
        remaining = 1.0
        done = 0
        fills = trade.fills
        for i in range(trade.first_float, last + 1):
            while done < len(fills) and fills[done].index == i:
                realized += fills[done].pnl
                remaining -= fills[done].share
                done += 1
            floating = (max((trade.size * remaining * trade.side * (closes[i] - trade.entry)) / trade.entry, -trade.margin * remaining)
                        if remaining > 1e-9 else 0)
            curve[max(i - start, 0)] += realized + floating - previous
            previous = realized + floating
    return _accumulate(curve, deposit)


def balance_curve(m, trades, start, deposit):
    """Депозит на закрытие каждой свечи начиная с start только по закрытым частям сделок, без переоценки открытых."""
    curve = [0.0] * (len(m.c) - start)
    for trade in trades:
        for fill in trade.fills:
            curve[max(fill.index - start, 0)] += fill.pnl
    return _accumulate(curve, deposit)


def max_drawdown(equity, deposit):
    """Наибольшее падение капитала от предыдущего максимума, % (отрицательное число или 0)."""
    peak, worst = deposit, 0.0
    for value in equity:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1)
    return worst * 100


def daily_returns(m, equity, start, deposit, compound):
    """Доходность по дням UTC: от вчерашнего капитала (compound) или от начального депозита."""
    end = m.end
    returns = []
    previous = deposit
    last = len(equity) - 1
    for i in range(len(equity)):
        if i < last and (end[start + i + 1] - 1) // DAY == (end[start + i] - 1) // DAY:
            continue
        returns.append((equity[i] / previous - 1 if previous > 0 else 0) if compound else (equity[i] - previous) / deposit)
        previous = equity[i]
    return returns


def sharpe(days):
    """Годовой коэффициент Шарпа по дневным доходностям, безрисковая ставка 0."""
    if not days:
        return None
    mean = _total(days) / len(days)
    deviation = math.sqrt(_total((x - mean) ** 2 for x in days) / len(days))
    return (mean / deviation) * math.sqrt(YEAR_DAYS) if deviation > 1e-12 else None


def summarize(m, result, start, params, equity=None):
    trades, skipped = result
    deposit, compound = params["deposit"], params["compound"]
    if equity is None:
        equity = equity_curve(m, trades, start, deposit)
    closed = [t for t in trades if t.pnl is not None]
    wins = [t for t in closed if t.pnl > 0]
    gain = _total(t.pnl for t in wins)
    loss = -_total(t.pnl for t in closed if t.pnl < 0)
    returns = daily_returns(m, equity, start, deposit, compound)
    final = equity[-1] if equity else deposit
    return {
        "sharpe": sharpe(returns) if trades else None,
        "profitFactor": gain / loss if loss > 0 else INF if gain > 0 else None,
        "finalEquity": final,
        "totalReturn": (final / deposit - 1) * 100,
        "maxDrawdown": max_drawdown(equity, deposit),
        "trades": len(closed),
        "winRate": len(wins) / len(closed) * 100 if closed else None,
        "open": len(trades) - len(closed),
        "skipped": sum(1 for s in skipped if s[2] != "pending"),         # ордер, который ещё ждёт исполнения, — не пропуск
        "noFunds": sum(1 for s in skipped if s[2] == "funds"),
        "weekendSkipped": sum(1 for s in skipped if s[2] == "weekend"),
        "liquidations": sum(1 for t in closed if any(f.reason == "liquidation" for f in t.fills)),
        "takeHits": [sum(1 for t in trades if any(f.take == n for f in t.fills)) for n in (1, 2, 3)],
        "breakevenExits": sum(1 for t in closed if any(f.reason == "breakeven" for f in t.fills)),
        "reversed": sum(1 for t in closed if any(f.reason == "reverse" for f in t.fills)),
        "weekendClosed": sum(1 for t in closed if any(f.reason == "weekend" for f in t.fills)),
        "ambiguous": sum(1 for t in closed if t.ambiguous),
        "days": len(returns),
    }


# ---------- весь расчёт набора ----------
ROWS = (("long", (1,)), ("short", (-1,)), ("total", (1, -1)))      # как строки таблицы дашборда: лонг, шорт, всего


class Computation:
    """Итог расчёта набора по данным: стрелки каждого снимка, входы, сделки по строкам long / short / total."""

    def __init__(self):
        self.settings = self.params = self.scanner = None
        self.problems = []               # что заполнено неверно (понятным языком)
        self.found = []                  # [(снимок, {hits, unknown, arrows})] по порядку
        self.entries, self.time_of, self.missing = [], {}, 0
        self.reversals = None
        self.rows = {}                   # long / short / total -> (trades, skipped)
        self.start = self.first_time = None

    @property
    def ok(self):
        return self.params is not None and self.scanner is not None and bool(self.scanner.active)


def compute(saved, snapshots, depths, trend_meta, m, max_leverage, default_source, fee=None, rows=tuple(name for name, _ in ROWS)):
    """Расчёт набора настроек saved (в виде набора tradfi_smart) по снимкам стакана и минутным свечам m.

    fee — переопределяет комиссию набора (% от объёма за вход и выход вместе); None — как в наборе.
    rows — какие строки считать: long / short (отдельные симуляции, как в дашборде) и total (обе стороны с общего депозита); бэктесту Maverick нужна только total.
    """
    out = Computation()
    settings = out.settings = normalize_strategy(saved, default_source)
    rules = trade_rules(max_leverage)
    exits = {side: parse_exit(settings["trade"]["exits"][side]) for side in SIDE_SIGN}
    values = parse_trade(settings["trade"], rules)
    if fee is not None:
        values["fee"] = fee if rules["fee"](fee) else None
    labels = {"fee": "Комиссия", "deposit": "Депозит", "share": "Доля депозита на сделку", "leverage": f"Плечо (от 1 до {fmt(max_leverage)})",
              "streakUp": "Отчётов подряд для лонга", "streakDown": "Отчётов подряд для шорта",
              "maxLong": "Лимит позиций лонг", "maxShort": "Лимит позиций шорт"}
    out.problems = [f"{labels[name]}: заполнено неверно." for name, value in values.items() if value is None]
    out.problems += [f"{'Лонг' if side == 'long' else 'Шорт'}: {exit_['problem']}" for side, exit_ in exits.items() if exit_["problem"]]
    limit, limit_problem = parse_limit(settings["trade"])
    if limit_problem:
        out.problems.append(limit_problem)
    out.params = None if limit_problem else simulation_params(settings["trade"], values, {side: e["value"] for side, e in exits.items()}, max_leverage, limit)
    out.scanner = scanner = Scanner(settings, depths, trend_meta, rules)
    if not scanner.active:
        out.problems.append("Нет действующих сигналов: включите сигнал и заполните его условия.")
    by_time = {}
    for snapshot in snapshots:
        result = scanner.next(snapshot)
        by_time[snapshot.time] = result
        out.found.append((snapshot, result))
    out.entries, out.time_of, out.missing = minute_entries(snapshots, lambda s: by_time[s.time]["arrows"], m.end)
    out.first_time = next((s.time for s in snapshots if entry_minute(m.end, s.time) >= 0), None)
    if out.params is None or out.first_time is None:
        return out
    out.start = entry_minute(m.end, out.first_time)
    # обратный сигнал закрывает позицию во всех строках, поэтому берётся из входов обеих сторон
    out.reversals = reversal_minutes(out.entries) if out.params["reverse"] else None
    for name, sides in ROWS:
        if name not in rows:
            continue
        out.rows[name] = simulate(m, [e for e in out.entries if e[1] in sides], {**out.params, "reversals": out.reversals})
    return out
