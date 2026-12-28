"""The clim's draw hour by hour, not one figure for the whole day.

Pure — no `homeassistant` import.

The house does not draw its clim evenly: the salon starts at 07:00, the
bedrooms at 17:00, the office only on working days. Each hour of a working
day and of a weekend is learned on its own (see :mod:`logic.climate_model`),
as watts per degree of the gap to the outdoors, so that a colder day scales
the whole day. A profile is that, already worked out for today's outdoor
temperature: 24 watts per day type, an hour not yet learned standing in from
the coarser bins, or from what the clim draws lately.

The draw measured lately also floors the hour under way: a model that reads
less than the meter is wrong now, whatever it learned.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

NIGHT_START_H, NIGHT_END_H = 22, 6
WORKDAY = "semaine"
WEEKEND = "weekend"
DAY_TYPES: tuple[str, ...] = (WORKDAY, WEEKEND)


def night_hour(hour: int) -> bool:
    return hour >= NIGHT_START_H or hour < NIGHT_END_H


def is_night(at: datetime) -> bool:
    return night_hour(at.hour)


def day_type(at: datetime) -> str:
    return WEEKEND if at.weekday() >= 5 else WORKDAY


def hour_start(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


@dataclass(frozen=True)
class ClimProfile:
    """24 watts per day type; the hour under way never below ``floor_w``."""

    watts: Mapping[str, tuple[float, ...]]
    floor_at: datetime | None = None   # the hour the floor applies to
    floor_w: float = 0.0
    # Away (`logic.vacant`): the hours that follow the routine; the others
    # draw ``idle_w``. None: every hour does.
    only: frozenset[datetime] | None = None
    idle_w: float = 0.0

    @classmethod
    def flat(cls, watts: float) -> ClimProfile:
        return cls({kind: (watts,) * 24 for kind in DAY_TYPES})

    def w(self, at: datetime) -> float:
        if self.only is not None and hour_start(at) not in self.only:
            return self.idle_w
        watts = self.watts[day_type(at)][at.hour]
        if self.floor_at is not None and hour_start(at) == self.floor_at:
            return max(watts, self.floor_w)
        return watts

    def hours(self, kind: str) -> tuple[float, ...]:
        """The 24 hours of a day of ``kind``, for display."""
        return self.watts[kind]


# A constant (the old single figure, or 0 without a clim) or a profile.
ClimDraw = float | ClimProfile


def draw_w(clim: ClimDraw, at: datetime) -> float:
    """What the clim is expected to draw during the hour of ``at``."""
    return clim.w(at) if isinstance(clim, ClimProfile) else clim


def kwh_between(clim: ClimDraw, start: datetime, end: datetime) -> float:
    """The draw integrated over [start, end), hour by hour."""
    total, at = 0.0, start
    while at < end:
        stop = min(hour_start(at) + timedelta(hours=1), end)
        total += draw_w(clim, at) * (stop - at).total_seconds() / 3600
        at = stop
    return total / 1000
