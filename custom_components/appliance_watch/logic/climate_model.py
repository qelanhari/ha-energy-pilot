"""What the heat pump (clim) draws, by outdoor temperature, night and day.

Pure — no `homeassistant` import.

In winter the night belongs to heating: on 2 Dec 2026 the clim meter read
966 W of a 1.1 kW house. A battery plan that ignores it promises the car
energy the bedrooms will need at 03:00. So the clim is learned on its own
meter, hour by hour, in 2 °C bins of outdoor temperature, heating and cooling
apart, night (22:00-06:00) and day apart — setpoints differ.

An hour teaches only if it was watched for most of its length, and a bin is
trusted only after a few hours: until then the expectation is None, unknown.

Each hour also teaches its *shape* (see :mod:`logic.clim_profile`): what it
drew over the level it was expected at, for working days and weekends apart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .clim_profile import DAY_TYPES, ClimProfile, day_type, is_night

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
# An hour's shape is learned only against a level worth dividing by, and a
# ratio is capped: an hour that starts every zone at once is not a trend.
SHAPE_MIN_LEVEL_W: float = 50.0
SHAPE_MAX_RATIO: float = 4.0
SHAPE_PREFIX = "forme"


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


def clim_floor(model_w: float | None, mode: str | None, recent_w: float | None) -> float | None:
    """The day draw to plan on: the model, never below the measured draw.

    A model unlearned (or lost) must not read as a clim that draws nothing:
    on 07/12 it did, and the battery was spent heating water at 10:00.
    """
    if mode not in (HEAT, COOL):
        return model_w
    values = [w for w in (model_w, recent_w) if w is not None]
    return max(values) if values else None


def mode_of(state: str | None) -> str | None:
    """The climate entity's state as a mode: heat, cool, off, or None."""
    if state in (HEAT, COOL, OFF):
        return state
    return None


def _key(mode: str, outdoor_c: float, night: bool) -> str:
    return f"{mode}|{int(outdoor_c // BIN_C)}|{'nuit' if night else 'jour'}"


def _shape_key(kind: str, hour: int) -> str:
    return f"{SHAPE_PREFIX}|{kind}|{hour:02d}"


@dataclass
class Bin:
    mean_w: float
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
    shape: dict[str, Bin] = field(default_factory=dict)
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
        night = is_night(hour.start)
        self._learn_shape(hour.start, mean_w, self.expected_w(outdoor, hour.mode, night))
        _ema(self.bins, _key(hour.mode, outdoor, night), mean_w)

    def _learn_shape(self, start: datetime, mean_w: float, level_w: float | None) -> None:
        """The hour over the level it was expected at, before this hour moved it."""
        if level_w is None or level_w < SHAPE_MIN_LEVEL_W:
            return
        ratio = min(mean_w / level_w, SHAPE_MAX_RATIO)
        _ema(self.shape, _shape_key(day_type(start), start.hour), ratio)

    def shape_of(self, kind: str) -> tuple[float, ...]:
        """The 24 learned ratios of a day type; 1 where not yet trusted."""
        return tuple(b.mean_w if (b := self.shape.get(_shape_key(kind, h))) is not None
                     and b.samples >= MIN_SAMPLES else 1.0 for h in range(24))

    def profile(self, outdoor_c: float | None, mode: str | None,
                recent_w: float | None) -> ClimProfile | None:
        """Hour by hour, at today's outdoor temperature; None while the day
        level is unknown. An unknown night borrows the day's level."""
        day = clim_floor(self.expected_w(outdoor_c, mode, night=False), mode, recent_w)
        if day is None:
            return None
        night = self.expected_w(outdoor_c, mode, night=True)
        return ClimProfile(day, day if night is None else night,
                           {kind: self.shape_of(kind) for kind in DAY_TYPES})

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
    """Bins and shape in one flat mapping: the shape's keys carry their prefix."""
    return {key: [b.mean_w, b.samples] for key, b in (model.bins | model.shape).items()}


def model_from_dict(data: dict[str, Any] | None) -> ClimModel:
    """A stored model, or an empty one if it cannot be read."""
    try:
        read = {key: Bin(float(v[0]), int(v[1])) for key, v in (data or {}).items()}
    except (TypeError, ValueError, IndexError):
        return ClimModel()
    shape = {k: b for k, b in read.items() if k.startswith(f"{SHAPE_PREFIX}|")}
    return ClimModel({k: b for k, b in read.items() if k not in shape}, shape)
