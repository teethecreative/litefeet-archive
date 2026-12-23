"""US public observances and federal holidays, calculated in local dates.

Federal dates follow OPM's nationwide Monday–Friday observance convention.
https://www.opm.gov/policy-data-oversight/pay-leave/federal-holidays/
"""
from calendar import monthrange
from datetime import date, timedelta


def _weekday_in_month(year, month, weekday, occurrence):
    if occurrence == -1:
        last = date(year, month, monthrange(year, month)[1])
        return last - timedelta(days=(last.weekday() - weekday) % 7)
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (occurrence - 1))


def _easter(year):
    # Gregorian computus.
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def us_holidays(year):
    """Include actual and observed dates separately when they differ."""
    if not 2 <= year <= 9998:
        return []
    result = []

    def add(day, name, kind, observed=False):
        result.append(dict(date=day, name=name, kind=kind, observed=observed))

    # Adjacent years account for New Year's Day observed on December 31.
    for y in (year - 1, year, year + 1):
        fixed = [(1, 1, 'New Year’s Day'), (6, 19, 'Juneteenth National Independence Day'),
                 (7, 4, 'Independence Day'), (11, 11, 'Veterans Day'), (12, 25, 'Christmas Day')]
        for month, day, name in fixed:
            actual = date(y, month, day)
            if actual.year == year:
                add(actual, name, 'Federal holiday')
            observed = actual + timedelta(days= -1 if actual.weekday() == 5 else 1 if actual.weekday() == 6 else 0)
            if observed != actual and observed.year == year:
                add(observed, name + ' (observed)', 'Federal holiday', True)
    moving = [(1, 0, 3, 'Martin Luther King Jr. Day'), (2, 0, 3, 'Washington’s Birthday (Presidents’ Day)'),
              (5, 0, -1, 'Memorial Day'), (9, 0, 1, 'Labor Day'),
              (10, 0, 2, 'Columbus Day'), (11, 3, 4, 'Thanksgiving Day')]
    for month, weekday, occurrence, name in moving:
        add(_weekday_in_month(year, month, weekday, occurrence), name, 'Federal holiday')
    for month, day, name in [(2, 14, 'Valentine’s Day'), (10, 31, 'Halloween'),
                             (12, 24, 'Christmas Eve'), (12, 31, 'New Year’s Eve')]:
        add(date(year, month, day), name, 'US observance')
    add(_easter(year), 'Easter Sunday', 'US observance')
    add(_weekday_in_month(year, 5, 6, 2), 'Mother’s Day', 'US observance')
    add(_weekday_in_month(year, 6, 6, 3), 'Father’s Day', 'US observance')
    return sorted(result, key=lambda h: (h['date'], h['kind'], h['name']))


def holidays_near(day, radius=2):
    """Return holidays within the requested number of calendar days."""
    if not 2 <= day.year <= 9998:
        return []
    start, end = day - timedelta(days=radius), day + timedelta(days=radius)
    years = range(max(2, start.year), min(9998, end.year) + 1)
    return [h for year in years for h in us_holidays(year) if start <= h['date'] <= end]
