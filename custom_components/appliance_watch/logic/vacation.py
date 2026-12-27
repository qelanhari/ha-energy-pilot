"""Holidays away from home, read from the family calendar.

Pure — no `homeassistant` import.

A trip is an event whose title starts with « Vacances »: « Vacances
Saint Sauves D'Auverge ». Not Chloé's days off (« Vacances chloé »: she is
home) nor the school holidays the calendar also carries (« Vacances de
Noël », « … de la Toussaint »): the children are home for those.

An event with hours says when we leave and when we are back; it must span a
night (« Vacances : réserver » from 14:00 to 15:00 is a reminder). An all-day
one empties the house from its first day at midnight until its last day at
``back`` (18:00 by default): warm when the family walks in.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

TRIP_WORD = "vacances"
# Not a trip: someone is home.
NOT_TRIPS = ("chlo", "noel", "hiver", "fevrier", "printemps", "paques", "automne",
             "toussaint", "scolaire", "zone")
# Whole words only: « Etel » is a trip, « d'été » is not.
NOT_TRIP_WORDS = ("ete",)


def _plain(text: str) -> str:
    """Lower case, without accents: « Été » and « ete » are one word."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def is_trip(summary: str) -> bool:
    plain = _plain(summary).strip()
    if not plain.startswith(TRIP_WORD):
        return False
    words = plain[len(TRIP_WORD):].replace("'", " ").replace("’", " ").split()
    return not any(word.startswith(NOT_TRIPS) or word in NOT_TRIP_WORDS for word in words)


@dataclass(frozen=True)
class Trip:
    first_day: date
    last_day: date  # inclusive
    name: str = ""
    leaves: datetime | None = None  # an event with hours
    returns: datetime | None = None

    def away(self, back: time, tz: object) -> tuple[datetime, datetime]:
        """The event's hours, else the first midnight to the last day at ``back``."""
        return (self.leaves or datetime.combine(
                    self.first_day, time(0), tzinfo=tz),  # type: ignore[arg-type]
                self.returns or datetime.combine(
                    self.last_day, back, tzinfo=tz))  # type: ignore[arg-type]


def trip_of(summary: str, start: date | datetime, end: date | datetime) -> Trip | None:
    """A trip event; an all-day ``end`` is exclusive, as calendars give it."""
    if not is_trip(summary):
        return None
    if isinstance(start, datetime) and isinstance(end, datetime):
        if end.date() <= start.date():
            return None
        return Trip(start.date(), end.date(), summary, start, end)
    if isinstance(start, datetime) or isinstance(end, datetime):
        return None
    last = end - timedelta(days=1)
    return Trip(start, max(last, start), summary)


def _home_between(first: Trip, then: Trip) -> bool:
    """Back at a known hour, before the next one starts."""
    if first.returns is None:
        return False
    start = then.leaves or datetime.combine(then.first_day, time(0), tzinfo=first.returns.tzinfo)
    return start > first.returns


def merged(trips: list[Trip]) -> list[Trip]:
    """Overlapping or back-to-back trips are one stay."""
    out: list[Trip] = []
    # The same first day: the known hour of departure first.
    for trip in sorted(trips, key=lambda t: (t.first_day, t.leaves is None)):
        if (out and trip.first_day <= out[-1].last_day + timedelta(days=1)
                and not _home_between(out[-1], trip)):
            before = out[-1]
            last = _later(before, trip)
            out[-1] = Trip(before.first_day, last.last_day, before.name,
                           before.leaves, last.returns)
        else:
            out.append(trip)
    return out


def _later(a: Trip, b: Trip) -> Trip:
    """The one that ends last; the same day, the known hour, the latest."""
    if a.last_day != b.last_day:
        return a if a.last_day > b.last_day else b
    if a.returns is None or b.returns is None:
        return b if a.returns is None else a
    return a if a.returns >= b.returns else b


def current_or_next(trips: list[Trip], now: datetime, back: time) -> Trip | None:
    """The stay under way, else the next one."""
    for trip in merged(trips):
        if now < trip.away(back, now.tzinfo)[1]:
            return trip
    return None
