"""What the clim and its rooms would have learned, replayed from history.

Pure — no `homeassistant` import. The integration reads the recorder (room
thermostats and outdoor probes in detail, the clim's draw and the panels'
output as hourly means: their detail is purged after 10 days) and hands the
series here. They are replayed minute by minute through the same models the
live ticks feed, so what is learned is what the live code would have learned.

A reading holds until the next one, as live; an hourly mean holds for its
hour only (a missing hour is unread, not the hour before).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Generic, TypeVar

from .climate_model import ClimModel, mode_of
from .zone_thermal import ZoneReading, ZoneThermal

T = TypeVar("T")
STEP = timedelta(minutes=1)
HOURLY = timedelta(hours=1)


@dataclass
class Held(Generic[T]):
    """A series read forward in time: the last value at or before ``at``."""

    points: Sequence[tuple[datetime, T | None]]
    max_age: timedelta | None = None
    _i: int = field(default=-1, init=False)

    def at(self, at: datetime) -> T | None:
        while self._i + 1 < len(self.points) and self.points[self._i + 1][0] <= at:
            self._i += 1
        if self._i < 0:
            return None
        start, value = self.points[self._i]
        if self.max_age is not None and at - start >= self.max_age:
            return None
        return value


@dataclass
class Replayed:
    clim: ClimModel | None
    zones: dict[str, ZoneThermal]
    minutes: int


def replay(start: datetime, end: datetime, *,
           outdoor: Sequence[Sequence[tuple[datetime, float | None]]],
           mode: Sequence[tuple[datetime, str | None]],
           zones: Mapping[str, Sequence[tuple[datetime, ZoneReading | None]]],
           clim_w: Sequence[tuple[datetime, float | None]] | None = None,
           pv_w: Sequence[tuple[datetime, float | None]] | None = None,
           step: timedelta = STEP) -> Replayed:
    """Fresh models fed every ``step`` from ``start`` to ``end``, in real time
(the clock stepped in UTC, each minute read in local time: a DST change
neither repeats nor skips an hour).

    ``outdoor`` is several probes, the lowest read taken (each one errs warm,
    at its own hours); ``clim_w`` and ``pv_w`` are hourly means. Without
    ``clim_w`` (no clim meter), only the rooms are learned.
    """
    probes = [Held(series) for series in outdoor]
    modes = Held(mode)
    rooms = {entity_id: Held(series) for entity_id, series in zones.items()}
    clim = Held(clim_w, HOURLY) if clim_w is not None else None
    pv = Held(pv_w, HOURLY) if pv_w is not None else None
    model = ClimModel() if clim is not None else None
    thermal = {entity_id: ZoneThermal() for entity_id in zones}
    tz = start.tzinfo
    utc_at, utc_end = _utc(start), _utc(end)
    elapsed, minutes = 0.0, 0
    while utc_at < utc_end:
        at = utc_at.astimezone(tz) if tz is not None else utc_at
        read = [value for value in (probe.at(at) for probe in probes) if value is not None]
        out = min(read) if read else None
        current = mode_of(modes.at(at))
        if model is not None and clim is not None:
            model.feed(at, out, clim.at(at), current, elapsed)
        sun = pv.at(at) if pv is not None else None
        for entity_id, series in rooms.items():
            reading = series.at(at) or ZoneReading(None, None, None)
            thermal[entity_id].feed(at, reading, out, sun, current, elapsed)
        utc_at, elapsed, minutes = utc_at + step, step.total_seconds(), minutes + 1
    return Replayed(model, thermal, minutes)


def _utc(when: datetime) -> datetime:
    return when.astimezone(timezone.utc) if when.tzinfo is not None else when


__all__ = ["HOURLY", "STEP", "Held", "Replayed", "replay"]
