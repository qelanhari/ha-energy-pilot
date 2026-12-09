"""The clim's draw hour by hour, not one figure for the whole day.

Pure — no `homeassistant` import.

The bins of :mod:`logic.climate_model` give a level: what the clim draws, on
average, by day or by night at this outdoor temperature. The house does not
draw it evenly: the salon starts at 07:00, the bedrooms at 17:00, the office
only on working days. The *shape* is learned on top of the level: for each
hour of a working day and of a weekend, the ratio of what that hour drew to
the level it was expected at. A shape hour trusted on few samples reads 1:
the level alone, as before.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

NIGHT_START_H, NIGHT_END_H = 22, 6
WORKDAY = "semaine"
WEEKEND = "weekend"
DAY_TYPES: tuple[str, ...] = (WORKDAY, WEEKEND)
FLAT: tuple[float, ...] = (1.0,) * 24


def night_hour(hour: int) -> bool:
    return hour >= NIGHT_START_H or hour < NIGHT_END_H


def is_night(at: datetime) -> bool:
    return night_hour(at.hour)


def day_type(at: datetime) -> str:
    return WEEKEND if at.weekday() >= 5 else WORKDAY


@dataclass(frozen=True)
class ClimProfile:
    """Day and night levels, shaped by the learned hour of each day type."""

    day_w: float
    night_w: float
    shape: Mapping[str, tuple[float, ...]] = field(default_factory=dict)

    def w(self, at: datetime) -> float:
        level = self.night_w if is_night(at) else self.day_w
        return level * self.shape.get(day_type(at), FLAT)[at.hour]

    def hours(self, kind: str) -> tuple[float, ...]:
        """The 24 hours of a day of ``kind``, for display."""
        shape = self.shape.get(kind, FLAT)
        return tuple((self.night_w if night_hour(h) else self.day_w) * shape[h]
                     for h in range(24))


# A constant (the old single figure, or 0 without a clim) or a profile.
ClimDraw = float | ClimProfile


def draw_w(clim: ClimDraw, at: datetime) -> float:
    """What the clim is expected to draw during the hour of ``at``."""
    return clim.w(at) if isinstance(clim, ClimProfile) else clim


def kwh_between(clim: ClimDraw, start: datetime, end: datetime) -> float:
    """The draw integrated over [start, end), hour by hour."""
    total, at = 0.0, start
    while at < end:
        stop = min(at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1), end)
        total += draw_w(clim, at) * (stop - at).total_seconds() / 3600
        at = stop
    return total / 1000
