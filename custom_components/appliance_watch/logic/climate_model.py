"""What the heat pump (clim) draws, by outdoor temperature, night and day.

Pure — no `homeassistant` import.

In winter the night belongs to heating: on 2 Dec 2026 the clim meter read
966 W of a 1.1 kW house. A battery plan that ignores it promises the car
energy the bedrooms will need at 03:00. So the clim is learned on its own
meter, hour by hour, in 2 °C bins of outdoor temperature, heating and cooling
apart, night (22:00-06:00) and day apart — setpoints differ.

An hour teaches only if it was watched for most of its length, and a bin is
trusted only after a few hours: until then the expectation is None, unknown.

Each hour of a working day and of a weekend is also learned on its own
(see :mod:`logic.clim_profile`), as watts per degree of the gap to the
outdoors: what that hour of the routine draws, scaled by how cold it is. The
degrees are the heating gap to 20 °C (the cooling gap to 22 °C), never under 3:
near the base a mild hour would otherwise make a huge coefficient. A learned
hour is predicted at its own usual gap (03:00 is colder than 15:00), shifted
by how much colder than usual the hour under way is, and by at most half to
twice that usual gap: no extrapolation the hour has not seen.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .clim_profile import (NIGHT_END_H, NIGHT_START_H, DAY_TYPES, ClimProfile, day_type,
                           hour_start, is_night, night_hour)

HEAT = "heat"
COOL = "cool"
OFF = "off"
BIN_C: float = 2.0
ALPHA: float = 0.2
MIN_SAMPLES: int = 3
# An hour watched for less than this teaches nothing.
MIN_OBSERVED_S: float = 2700.0
# How far an empty bin may borrow from a known one.
MAX_BORROW_BINS: int = 2
# Each hour of the routine, in watts per degree of the gap to the outdoors.
HOUR_PREFIX = "heure"
HEAT_BASE_C: float = 20.0
COOL_BASE_C: float = 22.0
MIN_DEGREES: float = 3.0
MAX_SCALE: float = 2.0


# The clim's recent draw: smoothed over half an hour, enough to ride its cycling.
RECENT_TAU_S: float = 1800.0


def smooth(previous: float | None, watts: float | None, elapsed_s: float,
           tau_s: float) -> float | None:
    """Exponential mean; an unread reading keeps what was known."""
    if watts is None:
        return previous
    if previous is None or elapsed_s <= 0:
        return watts if previous is None else previous
    weight = min(1.0, elapsed_s / tau_s)
    return previous + weight * (watts - previous)


def mode_of(state: str | None) -> str | None:
    """The climate entity's state as a mode: heat, cool, off, or None."""
    if state in (HEAT, COOL, OFF):
        return state
    return None


def _key(mode: str, outdoor_c: float, night: bool) -> str:
    return f"{mode}|{int(outdoor_c // BIN_C)}|{'nuit' if night else 'jour'}"


def _hour_key(mode: str, kind: str, hour: int) -> str:
    return f"{HOUR_PREFIX}|{mode}|{kind}|{hour:02d}"


def degrees(mode: str, outdoor_c: float) -> float:
    """The gap the clim works against, never under ``MIN_DEGREES``."""
    gap = HEAT_BASE_C - outdoor_c if mode == HEAT else outdoor_c - COOL_BASE_C
    return max(gap, MIN_DEGREES)


@dataclass
class Bin:
    mean_w: float
    samples: int = 1


@dataclass
class HourRate:
    """One hour of the routine: W per degree, and the degrees it was seen at."""

    w_per_c: float
    degrees: float
    samples: int = 1


@dataclass
class _Hour:
    """The hour being watched: energy, time, temperature, mode."""

    start: datetime
    mode: str | None
    wh: float = 0.0
    seconds: float = 0.0
    outdoor_sum: float = 0.0


@dataclass
class ClimModel:
    """Learned mean power per (mode, outdoor bin, night). Persisted, but not the hour."""

    bins: dict[str, Bin] = field(default_factory=dict)
    hours: dict[str, HourRate] = field(default_factory=dict)
    _hour: _Hour | None = None

    def feed(self, at: datetime, outdoor_c: float | None, clim_w: float | None,
             mode: str | None, elapsed_s: float) -> None:
        """One reading, held for ``elapsed_s``. Unread inputs teach nothing."""
        start = at.replace(minute=0, second=0, microsecond=0)
        if self._hour is None or self._hour.start != start or self._hour.mode != mode:
            self._roll()
            self._hour = _Hour(start, mode)
        if outdoor_c is None or clim_w is None or elapsed_s <= 0:
            return
        hour = self._hour
        hour.wh += clim_w * elapsed_s / 3600
        hour.seconds += elapsed_s
        hour.outdoor_sum += outdoor_c * elapsed_s

    def _roll(self) -> None:
        hour = self._hour
        if hour is None or hour.mode not in (HEAT, COOL) or hour.seconds < MIN_OBSERVED_S:
            return
        outdoor = hour.outdoor_sum / hour.seconds
        mean_w = hour.wh * 3600 / hour.seconds
        _ema(self.bins, _key(hour.mode, outdoor, is_night(hour.start)), mean_w)
        self._learn_hour(hour.mode, hour.start, mean_w, degrees(hour.mode, outdoor))

    def _learn_hour(self, mode: str, start: datetime, mean_w: float, gap: float) -> None:
        key = _hour_key(mode, day_type(start), start.hour)
        known = self.hours.get(key)
        if known is None:
            self.hours[key] = HourRate(mean_w / gap, gap)
            return
        known.w_per_c += ALPHA * (mean_w / gap - known.w_per_c)
        known.degrees += ALPHA * (gap - known.degrees)
        known.samples += 1

    def _known(self, mode: str, kind: str, hour: int) -> HourRate | None:
        known = self.hours.get(_hour_key(mode, kind, hour))
        return known if known is not None and known.samples >= MIN_SAMPLES else None

    def hour_w(self, mode: str, kind: str, hour: int, anomaly: float = 0.0) -> float | None:
        """That hour of the routine, at its own usual gap shifted by today's
        ``anomaly`` (degrees); None until seen three times."""
        known = self._known(mode, kind, hour)
        if known is None:
            return None
        gap = min(max(known.degrees + anomaly, known.degrees / MAX_SCALE, MIN_DEGREES),
                  known.degrees * MAX_SCALE)
        return known.w_per_c * gap

    def knows_night(self, now: datetime, mode: str | None) -> bool:
        """Every hour of the coming (or current) night learned: its need can
        be planned from them by day, when the night bin at the day's outdoor
        has never been seen (unknown all day from 08/12 07:40)."""
        if mode not in (HEAT, COOL):
            return False
        start = now.replace(hour=NIGHT_START_H, minute=0, second=0, microsecond=0)
        if now.hour < NIGHT_END_H:
            start -= timedelta(days=1)
        hours = (start + timedelta(hours=h) for h in range(24 - NIGHT_START_H + NIGHT_END_H))
        return all(self._known(mode, day_type(at), at.hour) is not None for at in hours)

    def anomaly(self, now: datetime, outdoor_c: float | None, mode: str) -> float:
        """How much colder (warmer, cooling) than usual it is now, in degrees.

        Read on the hour under way only: each hour is predicted at its own
        usual gap, so 15:00 is not planned at 03:00's cold (Fable's review of
        0.21.1: +46 % at night, −32 % in the afternoon). 0 when unread or the
        hour is not learned yet: a usual day.
        """
        known = self._known(mode, day_type(now), now.hour)
        if known is None or outdoor_c is None:
            return 0.0
        return degrees(mode, outdoor_c) - known.degrees

    def profile(self, now: datetime, outdoor_c: float | None, mode: str | None,
                recent_w: float | None) -> ClimProfile | None:
        """Hour by hour: the learned hour, else its bin (night or day, else the
        other), else the recent draw; None if an hour has none of them. The
        hour under way is never below the recent draw."""
        if mode == OFF:
            return ClimProfile.flat(0.0)
        if mode not in (HEAT, COOL):
            return None
        shift = self.anomaly(now, outdoor_c, mode)
        watts: dict[str, tuple[float, ...]] = {}
        for kind in DAY_TYPES:
            day = [self._hour_or_bin(mode, kind, h, outdoor_c, shift) for h in range(24)]
            filled = [recent_w if w is None else w for w in day]
            if any(w is None for w in filled):
                return None
            watts[kind] = tuple(w for w in filled if w is not None)
        if recent_w is None:
            return ClimProfile(watts)
        return ClimProfile(watts, hour_start(now), recent_w)

    def _hour_or_bin(self, mode: str, kind: str, hour: int, outdoor_c: float | None,
                     shift: float) -> float | None:
        learned = self.hour_w(mode, kind, hour, shift)
        if learned is not None:
            return learned
        night = night_hour(hour)
        own = self.expected_w(outdoor_c, mode, night)
        return own if own is not None else self.expected_w(outdoor_c, mode, not night)

    def expected_w(self, outdoor_c: float | None, mode: str | None,
                   night: bool) -> float | None:
        """Mean draw to expect; 0 when off; None when not learned or unread."""
        if mode == OFF:
            return 0.0
        if mode not in (HEAT, COOL) or outdoor_c is None:
            return None
        for step in range(MAX_BORROW_BINS + 1):
            found = self._nearest(mode, outdoor_c, night, step)
            if found is not None:
                return found
        return None

    def _nearest(self, mode: str, outdoor_c: float, night: bool, step: int) -> float | None:
        offsets = (0,) if step == 0 else (-step, step)
        values = [b.mean_w for off in offsets
                  if (b := self.bins.get(_key(mode, outdoor_c + off * BIN_C, night)))
                  is not None and b.samples >= MIN_SAMPLES]
        return sum(values) / len(values) if values else None


def _ema(bins: dict[str, Bin], key: str, value: float) -> None:
    known = bins.get(key)
    if known is None:
        bins[key] = Bin(value)
        return
    known.mean_w += ALPHA * (value - known.mean_w)
    known.samples += 1


def model_as_dict(model: ClimModel) -> dict[str, Any]:
    """Bins and hours in one flat mapping: the hours' keys carry their prefix."""
    return ({key: [b.mean_w, b.samples] for key, b in model.bins.items()}
            | {key: [h.w_per_c, h.samples, h.degrees] for key, h in model.hours.items()})


def model_from_dict(data: dict[str, Any] | None) -> ClimModel:
    """A stored model, or an empty one if it cannot be read."""
    data = data or {}
    try:
        bins = {key: Bin(float(v[0]), int(v[1])) for key, v in data.items()
                if key.split("|")[0] in (HEAT, COOL)}
        hours = {key: HourRate(float(v[0]), float(v[2]), int(v[1])) for key, v in data.items()
                 if key.startswith(f"{HOUR_PREFIX}|") and float(v[2]) >= MIN_DEGREES}
    except (TypeError, ValueError, IndexError):
        return ClimModel()
    return ClimModel(bins, hours)
