"""ATR (Average True Range) для стопов и тейков «в ATR»: расстояние = число ATR × значение ATR на момент входа.

ATR считается по свечам выбранного таймфрейма (минутки агрегируются), по Уайлдеру, как «ATR» в TradingView: истинный диапазон
TR = max(high − low, |high − прошлое закрытие|, |low − прошлое закрытие|); первое значение — простое среднее первых `period` TR, дальше
ATR = (прошлый ATR × (period − 1) + TR) / period. Пока свечей меньше периода, ATR неизвестен (None) и сделка по такому входу не открывается.

На момент входа берётся последняя уже ЗАКРЫТАЯ свеча таймфрейма (конец свечи не позже момента входа): данных из будущего нет, как в фильтре тренда (trend.py)."""
from bisect import bisect_right

from .backtest import tf_to_ms

TFS = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")
DEFAULT_TF = "15m"
DEFAULT_PERIOD = 14
MAX_PERIOD = 200


class Atr:
    """Свечи таймфрейма шага step (в тех же единицах, что и время входных данных) и ATR по каждой из них."""

    def __init__(self, step, period):
        self.step, self.period = step, period
        self.starts, self.high, self.low, self.close, self.atr = [], [], [], [], []
        self._tr = []                                  # истинный диапазон каждой свечи: нужен, пока набираются первые `period` значений

    def copy(self):
        out = Atr(self.step, self.period)
        out.starts, out.high, out.low, out.close, out.atr, out._tr = (list(x) for x in (self.starts, self.high, self.low, self.close, self.atr, self._tr))
        return out

    def drop_last(self):
        """Выбросить последнюю свечу таймфрейма (она могла быть неполной — её досчитают заново). Возвращает её открытие или None."""
        if not self.starts:
            return None
        k = len(self.starts) - 1
        for lst in (self.high, self.low, self.close):
            lst.pop()
        for lst in (self.atr, self._tr):                 # TR и ATR последней свечи есть, только если её уже закончили (done)
            if len(lst) > k:
                lst.pop()
        return self.starts.pop()

    def add(self, t, high, low, close):
        """Добавить минутную (любую мелкую) свечу: время открытия t, high, low, close. Свечи идут по возрастанию времени."""
        b = t // self.step * self.step
        if self.starts and self.starts[-1] == b:
            if high > self.high[-1]:
                self.high[-1] = high
            if low < self.low[-1]:
                self.low[-1] = low
            self.close[-1] = close
            return
        self._finish()
        self.starts.append(b)
        self.high.append(high)
        self.low.append(low)
        self.close.append(close)

    def _finish(self):
        """Считает TR и ATR последней начатой свечи (вызывается, когда начинается следующая, и в конце загрузки)."""
        k = len(self.starts) - 1
        if k < 0 or len(self._tr) > k:
            return
        h, l = self.high[k], self.low[k]
        tr = h - l if k == 0 else max(h - l, abs(h - self.close[k - 1]), abs(l - self.close[k - 1]))
        self._tr.append(tr)
        n = self.period
        if k < n - 1:
            self.atr.append(None)
        elif k == n - 1:
            self.atr.append(sum(self._tr) / n)
        else:
            self.atr.append((self.atr[k - 1] * (n - 1) + tr) / n)

    def done(self):
        self._finish()
        return self

    def at(self, moment):
        """ATR по последней свече таймфрейма, закрывшейся не позже moment (в тех же единицах времени); None — свечей меньше периода, данных ещё нет
        или ATR равен нулю (рынок стоял: расстояний от нуля не отложить)."""
        i = bisect_right(self.starts, moment - self.step) - 1
        if i < 0 or i >= len(self.atr):
            return None
        value = self.atr[i]
        return value if value else None


def build_atr(candles, tf, period=DEFAULT_PERIOD, state=None):
    """-> функция at(ts_мс): ATR (в цене) по последней закрытой свече таймфрейма tf на момент ts_мс или None, если ATR ещё не прогрет.
    candles — свечи [ts_мс, open, high, low, close] по возрастанию времени.
    state — необязательный словарь для докладывания новых свечей (как у build_trend): если в нём снимок тех же tf/period и свечи до state["n"] не менялись
    (это проверяет вызывающий), пересчитываются только новые свечи и последняя, возможно незакрытая, свеча таймфрейма. Результат тот же, что при расчёте с нуля."""
    step = tf_to_ms(tf)
    series, begin = None, 0
    if state and state.get("n") and state.get("tf") == tf and state.get("period") == period and state.get("series") is not None and 0 < state["n"] <= len(candles):
        series = state["series"].copy()                 # снимок может лежать в кеше расчётов: его не меняем
        last = series.drop_last()
        if last is not None:
            begin = state["n"]
            while begin > 0 and candles[begin - 1][0] >= last:
                begin -= 1
    if series is None:
        series = Atr(step, period)
    add = series.add
    for i in range(begin, len(candles)):
        c = candles[i]
        add(c[0], c[2], c[3], c[4])
    series.done()
    if state is not None:
        state.clear()
        state.update(n=len(candles), tf=tf, period=period, series=series)
    return series.at


def build_atr_columns(start, high, low, close, tf, period=DEFAULT_PERIOD):
    """То же по свечам, заданным колонками (минуты TradFi: время открытия в секундах Unix). -> функция at(секунды)."""
    series = Atr(tf_to_ms(tf) // 1000, period)
    for t, h, l, c in zip(start, high, low, close):
        series.add(t, h, l, c)
    return series.done().at
