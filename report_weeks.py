"""Shared, display-only Swedish ISO week labels for inclusive report periods."""
from datetime import date, datetime


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def swedish_weeks(start, end):
    """Use the ISO week-year, even when January belongs to the previous year."""
    try:
        first, last = _day(start), _day(end)
    except (TypeError, ValueError):
        return ""
    if last < first:
        return ""
    y1, w1, _ = first.isocalendar()
    y2, w2, _ = last.isocalendar()
    if y1 != y2:
        return f"Vecka {w1} ({y1}) – vecka {w2} ({y2})"
    if w1 == w2:
        return f"Vecka {w1}"
    return f"Veckor {w1}–{w2}"


def with_weeks(label, start, end):
    weeks = swedish_weeks(start, end)
    return f"{label} | {weeks}" if weeks else label


def period_text(start, end):
    return with_weeks(f"Period: {start} – {end}", start, end)
