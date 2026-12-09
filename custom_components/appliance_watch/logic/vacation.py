"""Holidays away from home, read from the family calendar.

Pure — no `homeassistant` import.

A trip is an all-day event whose title starts with « Vacances »: « Vacances
Saint Sauves D'Auverge ». Not Chloé's days off (« Vacances chloé »: she is
home) nor the school holidays the calendar also carries (« Vacances de
Noël », « … de la Toussaint »): the children are home for those.

The house is empty from the trip's first day at midnight until its last day
at ``back`` (18:00 by default): warm when the family walks in.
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

    def away(self, back: time, tz: object) -> tuple[datetime, datetime]:
        """From the first day's midnight to the last day at ``back``."""
        return (datetime.combine(self.first_day, time(0), tzinfo=tz),  # type: ignore[arg-type]
                datetime.combine(self.last_day, back, tzinfo=tz))  # type: ignore[arg-type]


def trip_of(summary: str, start: date | datetime, end: date | datetime) -> Trip | None:
    """An all-day trip event; ``end`` is exclusive, as calendars give it."""
    if isinstance(start, datetime) or isinstance(end, datetime) or not is_trip(summary):
        return None
    last = end - timedelta(days=1)
    return Trip(start, max(last, start), summary)


def merged(trips: list[Trip]) -> list[Trip]:
    """Overlapping or back-to-back trips are one stay."""
    out: list[Trip] = []
    for trip in sorted(trips, key=lambda t: t.first_day):
        if out and trip.first_day <= out[-1].last_day + timedelta(days=1):
            last = max(out[-1].last_day, trip.last_day)
            out[-1] = Trip(out[-1].first_day, last, out[-1].name)
        else:
            out.append(trip)
    return out


def current_or_next(trips: list[Trip], now: datetime, back: time) -> Trip | None:
    """The stay under way, else the next one."""
    for trip in merged(trips):
        if now < trip.away(back, now.tzinfo)[1]:
            return trip
    return None
