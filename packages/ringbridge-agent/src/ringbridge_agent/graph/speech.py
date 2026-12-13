"""Dates and times as a receptionist says them, in the business's time zone.

Tool results go to the LLM, which reads them back to the caller, so they say "tomorrow at
10:30 am", not "2027-01-05T10:30:00+05:30". Where the LLM has to pass a time back to another
tool, the result also gives the exact values in brackets, e.g. `[date 2027-01-05, time 10:30]`.
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo


def clock(dt: datetime, tz: ZoneInfo) -> str:
    """`10:30 am`, `4 pm`, `12 pm` (noon)."""
    local = dt.astimezone(tz)
    hour = local.hour % 12 or 12
    minutes = f":{local.minute:02d}" if local.minute else ""
    return f"{hour}{minutes} {'am' if local.hour < 12 else 'pm'}"


def day(value: date, today: date) -> str:
    """`today`, `tomorrow`, or `Tuesday 5 January` (with the year if it isn't this year's)."""
    if value == today:
        return "today"
    if (value - today).days == 1:
        return "tomorrow"
    text = f"{value:%A} {value.day} {value:%B}"
    return text if value.year == today.year else f"{text} {value.year}"


def when(dt: datetime, tz: ZoneInfo, now: datetime) -> str:
    """`tomorrow at 10:30 am`."""
    return f"{day(dt.astimezone(tz).date(), now.astimezone(tz).date())} at {clock(dt, tz)}"


def exact(dt: datetime, tz: ZoneInfo) -> str:
    """The values a tool takes back: `[date 2027-01-05, time 10:30]`."""
    local = dt.astimezone(tz)
    return f"[date {local:%Y-%m-%d}, time {local:%H:%M}]"


def today_line(now: datetime, tz: ZoneInfo) -> str:
    """For the instructions: small models get dates wrong without being told today's."""
    local = now.astimezone(tz)
    return (
        f"Today is {local:%A} {local.day} {local:%B} {local.year} ({local:%Y-%m-%d}), "
        f"{clock(local, tz)} {tz.key} time. Use this time zone for every date and time."
    )
