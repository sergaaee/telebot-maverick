"""Выходные традиционных рынков (порт dashboard/static/weekend.js): с пятницы 20:00 по Нью-Йорку (конец after-hours)
до понедельника 00:00 там же. Переход США на летнее и зимнее время учитывается, праздники — нет. Всё время — секунды Unix (UTC).

Часовой пояс считается по правилам США с 2007 года (второе воскресенье марта — первое воскресенье ноября, смена в 2:00 по местному),
без базы часовых поясов: на сервере она может быть не установлена, а данные режима начинаются позже 2007 года.
"""
from calendar import timegm
from datetime import date, datetime, timedelta, timezone

DAY = 86400
CLOSE_HOUR = 20        # час по Нью-Йорку, когда в пятницу кончается after-hours
EST, EDT = -5 * 3600, -4 * 3600


def _nth_sunday(year, month, nth):
    first = date(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))


_dst_cache = {}


def _dst_range(year):
    """[начало, конец) летнего времени года, секунды UTC: 2:00 EST второго воскресенья марта … 2:00 EDT первого воскресенья ноября."""
    found = _dst_cache.get(year)
    if found is None:
        start = timegm(_nth_sunday(year, 3, 2).timetuple()) + 2 * 3600 - EST
        end = timegm(_nth_sunday(year, 11, 1).timetuple()) + 2 * 3600 - EDT
        found = _dst_cache[year] = (start, end)
    return found


def offset(moment):
    """На сколько секунд часы Нью-Йорка отличаются от UTC в момент moment (отрицательное число)."""
    start, end = _dst_range(datetime.fromtimestamp(moment, timezone.utc).year)
    return EDT if start <= moment < end else EST


def from_new_york(wall):
    """Момент, когда часы Нью-Йорка показывают wall (те же дата и время, записанные как UTC)."""
    return wall - offset(wall - offset(wall))


_found = {}      # номер недели -> (from, to)


def weekend(week):
    """Выходные номер week: пятница — день 7 * week + 1 от 01.01.1970 (тот был четвергом)."""
    own = _found.get(week)
    if own is None:
        friday = (7 * week + 1) * DAY
        own = _found[week] = (from_new_york(friday + CLOSE_HOUR * 3600), from_new_york(friday + 3 * DAY))
    return own


def weekend_after(moment):
    """Идущие в момент moment или ближайшие после него выходные (from, to): to уже не выходной."""
    week = (moment - DAY) // (7 * DAY) - 1
    while weekend(week)[1] <= moment:
        week += 1
    return weekend(week)


def is_weekend(moment):
    """Приходится ли момент на выходные."""
    return weekend_after(moment)[0] <= moment


def next_weekend_start(moment):
    """Начало первых выходных, наступающих позже moment."""
    own = weekend_after(moment)
    return own[0] if own[0] > moment else weekend_after(own[1])[0]
