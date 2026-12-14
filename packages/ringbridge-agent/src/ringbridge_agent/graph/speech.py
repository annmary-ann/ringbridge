"""Dates and times as a receptionist says them, in the business's time zone.

Tool results go to the LLM, which reads them back to the caller, so they say "tomorrow,
Tuesday 5 January at 10:30 am", not "2027-01-05T10:30:00+05:30". "Tomorrow" always comes with
its weekday and date: given only "tomorrow", small models relabel it as whatever day the caller
asked for (#104). Where the LLM has to pass a time back to another
tool, the result also gives the exact values in brackets, e.g. `[date 2027-01-05, time 10:30]`.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


def clock(dt: datetime, tz: ZoneInfo) -> str:
    """`10:30 am`, `4 pm`, `12 pm` (noon)."""
    local = dt.astimezone(tz)
    hour = local.hour % 12 or 12
    minutes = f":{local.minute:02d}" if local.minute else ""
    return f"{hour}{minutes} {'am' if local.hour < 12 else 'pm'}"


def day(value: date, today: date) -> str:
    """`Tuesday 5 January` (with the year if it isn't this year's), after `today, ` or
    `tomorrow, ` when it is one of those."""
    text = f"{value:%A} {value.day} {value:%B}"
    if value.year != today.year:
        text = f"{text} {value.year}"
    if value == today:
        return f"today, {text}"
    if (value - today).days == 1:
        return f"tomorrow, {text}"
    return text


def when(dt: datetime, tz: ZoneInfo, now: datetime) -> str:
    """`tomorrow, Tuesday 5 January at 10:30 am`."""
    return f"{day(dt.astimezone(tz).date(), now.astimezone(tz).date())} at {clock(dt, tz)}"


def exact(dt: datetime, tz: ZoneInfo) -> str:
    """The values a tool takes back: `[date 2027-01-05, time 10:30]`."""
    local = dt.astimezone(tz)
    return f"[date {local:%Y-%m-%d}, time {local:%H:%M}]"


def week(today: date, days: int = 7) -> str:
    """The coming days with their dates: `Tuesday 5 January is 2027-01-05; ...`. Small models
    can't reliably work out which date "Thursday" is; with this they look it up."""
    return "; ".join(
        f"{d:%A} {d.day} {d:%B} is {d:%Y-%m-%d}"
        for d in (today + timedelta(days=i) for i in range(1, days + 1))
    )


def today_line(now: datetime, tz: ZoneInfo) -> str:
    """For the instructions: small models get dates wrong without being told today's, and the
    weekdays' dates."""
    local = now.astimezone(tz)
    return (
        f"Today is {local:%A} {local.day} {local:%B} {local.year} ({local:%Y-%m-%d}), "
        f"{clock(local, tz)} {tz.key} time. Use this time zone for every date and time. "
        f"The next 7 days: {week(local.date())}. When the caller names a weekday, use the date "
        "this list gives for it, and say that weekday back."
    )
