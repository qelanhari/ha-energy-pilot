"""What the house will draw from now until the sun takes over again.

Pure — no `homeassistant` import.

Three parts, each from its own measurement:

* the house's base draw, the learned hourly profile (`SkyMemory.house_w`),
  which already excludes every metered load;
* the clim, from its own model (`logic.climate_model`), hour by hour
  (`logic.clim_profile`);
* loads already planned for the night (the heater's off-peak cycle, the
  pool's winter top-up), given by the caller in kWh.

The night runs from when the forecast stops covering the house until the
first hour it covers it again — not from sunset to sunrise: a December 08:00
gives 50 W.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from .clim_profile import ClimDraw, kwh_between
from .solar_curve import Sky

# How far ahead the sun is looked for: tomorrow, whatever the hour now.
HORIZON = timedelta(hours=36)


def _hour(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


def _hours(after: datetime) -> list[datetime]:
    """Every hour from ``after``'s own, over the horizon."""
    first = _hour(after)
    return [first + timedelta(hours=n) for n in range(int(HORIZON.total_seconds() // 3600))]


def night_window(sky: Sky, now: datetime) -> tuple[datetime, datetime] | None:
    """The coming night: from when the sun stops covering the house — now, if
    it already has — until the first hour it covers it again. None if the
    curve does not reach that far. An hour missing from the curve has no sun.
    """
    start: datetime | None = None if sky.net_w(now) > 0 else now
    for hour in _hours(now):
        covered = sky.net_w(hour) > 0
        if start is None and not covered:
            start = hour
        elif start is not None and covered:
            return start, hour
    return None


def house_kwh(house_w: Sequence[float], start: datetime, end: datetime) -> float:
    """The hourly profile integrated over [start, end)."""
    total, at = 0.0, start
    while at < end:
        stop = min(_hour(at) + timedelta(hours=1), end)
        total += house_w[at.hour] * (stop - at).total_seconds() / 3600
        at = stop
    return total / 1000


@dataclass(frozen=True)
class NightNeed:
    """kWh the house will ask for between ``start`` and ``until``."""

    house_kwh: float
    clim_kwh: float
    planned_kwh: float
    start: datetime
    until: datetime

    @property
    def total_kwh(self) -> float:
        return self.house_kwh + self.clim_kwh + self.planned_kwh


def night_need(now: datetime, sky: Sky, clim: ClimDraw | None,
               planned_kwh: float = 0.0) -> NightNeed | None:
    """The coming night; None while the clim or the night's bounds are unknown."""
    window = night_window(sky, now)
    if window is None or clim is None:
        return None
    start, until = window
    return NightNeed(house_kwh=house_kwh(sky.house_w, start, until),
                     clim_kwh=kwh_between(clim, start, until),
                     planned_kwh=planned_kwh, start=start, until=until)
