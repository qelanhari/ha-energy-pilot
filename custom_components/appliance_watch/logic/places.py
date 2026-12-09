"""Places outside the HA zones: stops, what they are, and planned activities.

Pure — no `homeassistant` import.

* **Stop**: someone outside every zone who stays within ``STOP_RADIUS_M``
  for ``STOP_AFTER`` has stopped somewhere; the place is then looked up
  once (Woosmap nearby, cached by ~100 m cell) and its POI types say what it
  is: shops, sport, school, health, food… are errands; a hotel is a stay.
* **Activities**: calendar events with an address (sport, family calendar)
  are geocoded once. Someone located at an activity while it runs is due
  home at its end plus the drive back.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .whereabouts import ELSEWHERE, ERRAND

STOP_RADIUS_M = 150.0
STOP_AFTER = timedelta(minutes=10)
AT_ACTIVITY_M = 300.0
CELL_DEG = 0.001  # ~100 m: the POI cache's cell
STAY = "séjour"
ERRAND_TYPES = ("business", "sports", "medical", "education", "park", "post_office",
                "government", "place_of_worship", "beach", "tourism", "police")
STAY_TYPES = ("hospitality",)
DEFAULT_KMH = 50.0
DEFAULT_EXTRA = timedelta(minutes=5)


def metres(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * 6_371_000.0 * math.asin(math.sqrt(h))


def cell(point: tuple[float, float]) -> str:
    return f"{round(point[0] / CELL_DEG)}:{round(point[1] / CELL_DEG)}"


def poi_kind(types: list[str]) -> str:
    """What a POI is for the heating, from its Woosmap types."""
    if any(t.startswith(STAY_TYPES) for t in types):
        return STAY
    if any(t.startswith(ERRAND_TYPES) for t in types):
        return ERRAND
    return ELSEWHERE


@dataclass(frozen=True)
class Poi:
    name: str
    kind: str


@dataclass
class Stop:
    """One person's current stop, outside every zone."""

    anchor: tuple[float, float] | None = None
    since: datetime | None = None
    poi: Poi | None = None
    looked_up: bool = False

    def feed(self, point: tuple[float, float] | None, at: datetime) -> None:
        if point is None or self.anchor is None or metres(self.anchor, point) > STOP_RADIUS_M:
            self.anchor, self.since, self.poi, self.looked_up = point, at, None, False

    def due(self, now: datetime) -> bool:
        """Stopped long enough, not looked up yet."""
        return (self.anchor is not None and self.since is not None and not self.looked_up
                and now - self.since >= STOP_AFTER)


@dataclass(frozen=True)
class Activity:
    name: str
    start: datetime
    end: datetime
    point: tuple[float, float]
    address: str = ""


@dataclass
class Places:
    stops: dict[str, Stop] = field(default_factory=dict)
    pois: dict[str, Poi | None] = field(default_factory=dict)  # by cell
    addresses: dict[str, tuple[float, float] | None] = field(default_factory=dict)

    def stop_of(self, person: str) -> Stop:
        return self.stops.setdefault(person, Stop())

    def known(self, point: tuple[float, float]) -> Poi | None | bool:
        """The cached POI of this cell; False when never looked up."""
        key = cell(point)
        return self.pois[key] if key in self.pois else False

    def remember(self, point: tuple[float, float], poi: Poi | None) -> None:
        self.pois[cell(point)] = poi


def activity_at(activities: list[Activity], point: tuple[float, float],
                now: datetime) -> Activity | None:
    """The activity under way where this person is."""
    for activity in activities:
        if activity.start <= now < activity.end and metres(activity.point, point) <= AT_ACTIVITY_M:
            return activity
    return None


def back_from(activity: Activity, drive: timedelta | None, km: float) -> datetime:
    """Home after the activity: its end plus the drive (or a town pace)."""
    if drive is None:
        drive = timedelta(hours=km / DEFAULT_KMH) + DEFAULT_EXTRA
    return activity.end + drive


WEEKDAYS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")


def _words(text: str) -> set[str]:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    return set(re.findall(r"[a-z0-9]+", plain))


def zone_of(summary: str, start: datetime,
            zones: dict[str, tuple[float, float]]) -> tuple[float, float] | None:
    """A known place named like the event: all of the zone's words in the
    summary, and its weekday (« Ping-pong mercredi ») the event's day.
    Known places beat geocoding an event's address."""
    said = _words(summary)
    best: tuple[int, tuple[float, float]] | None = None
    for name, point in zones.items():
        words = _words(name)
        days = words & set(WEEKDAYS)
        if days and WEEKDAYS[start.weekday()] not in days:
            continue
        words -= days
        if words and words <= said and (best is None or len(words) > best[0]):
            best = (len(words), point)
    return None if best is None else best[1]
