"""Opening hours from `spec.business.hours`, as bookable windows in the business's time zone.

    hours: { mon-fri: "09:00-18:00", sat: "10:00-14:00", sun: closed }

Calendar connectors use this to offer slots only when the business is open: most calendar APIs
know when people are busy, not when the shop is.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass(frozen=True)
class OpeningHours:
    by_weekday: Mapping[int, tuple[time, time]]  # 0 = Monday; missing = closed
    tz: ZoneInfo

    @classmethod
    def parse(cls, hours: Mapping[str, str], tz: ZoneInfo) -> OpeningHours:
        """Day keys are `mon`..`sun` or ranges like `mon-fri`; later keys override earlier ones.
        No hours at all means open every day, 09:00-17:00."""
        if not hours:
            return cls({d: (time(9), time(17)) for d in range(7)}, tz)
        out: dict[int, tuple[time, time]] = {}
        for key, span in hours.items():
            first, _, last = key.partition("-")
            a, b = DAYS.index(first), DAYS.index(last or first)
            days = range(a, b + 1) if a <= b else [*range(a, 7), *range(0, b + 1)]
            for d in days:
                if span == "closed":
                    out.pop(d, None)
                else:
                    opens, closes = span.split("-")
                    out[d] = (time.fromisoformat(opens), time.fromisoformat(closes))
        return cls(out, tz)

    def windows(self, start: datetime, end: datetime) -> Iterator[tuple[datetime, datetime]]:
        """Open periods overlapping [start, end), clipped to it, in order."""
        day: date = start.astimezone(self.tz).date()
        last: date = end.astimezone(self.tz).date()
        while day <= last:
            span = self.by_weekday.get(day.weekday())
            if span is not None:
                opens = datetime.combine(day, span[0], self.tz)
                closes = datetime.combine(day, span[1], self.tz)
                lo, hi = max(opens, start), min(closes, end)
                if lo < hi:
                    yield lo, hi
            day += timedelta(days=1)

    def is_open(self, start: datetime, end: datetime) -> bool:
        """True if [start, end) lies inside one opening period."""
        return any(lo <= start and end <= hi for lo, hi in self.windows(start, end))
