"""How each room warms, cools and is warmed by the sun.

Pure — no `homeassistant` import.

Each zone of the clim (Atlantic Zone Control: a thermostat per room) is
watched through windows of time, and only its own thermostat is read:

* **switched off**, an hour teaches how the room drifts:
  ``dT/dt = a·(T_out − T_in) + b·PV`` — ``a`` its losses, ``b`` what the sun
  gives it, the panels' output standing for the sunshine (the salon faces
  south, the panels south-west). Least squares, the older hours fading.
* **heating below its setpoint** (cooling above it), half an hour teaches how
  fast it gets there: what a planner needs to have the room warm *at* 17:00,
  not an hour after.

A window that changes kind, loses a reading, or lasts too little teaches
nothing: a reading holds until the next one, and one reading is no trend.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from collections.abc import Mapping
from typing import Any

HEAT = "heat"
COOL = "cool"
FREE = "libre"
FREE_WINDOW_S: float = 3600.0
ACTIVE_WINDOW_S: float = 1800.0
# The shortest window that teaches: most of an hour adrift, 10 min heating
# (a room that reaches its setpoint sooner still says how fast it went).
MIN_FREE_S: float = 2700.0
MIN_ACTIVE_S: float = 600.0
# Below its setpoint by more than this, a zone is heating flat out.
ACTIVE_MARGIN_C: float = 0.5
# Each new hour weighs against the older ones: ~2 weeks of hours remembered.
FADE: float = 0.997
ALPHA: float = 0.2
MIN_FREE_SAMPLES: int = 12
MIN_ACTIVE_SAMPLES: int = 3
# Rates outside this are a thermostat glitch or an open window, not a room.
MAX_RATE_C_H: float = 6.0


@dataclass(frozen=True)
class ZoneReading:
    """One zone: switched on (``auto``) or off, its setpoint, its room, and
    whether it is conditioning now (its ``hvac_action``; None if not said)."""

    on: bool | None
    setpoint_c: float | None
    temp_c: float | None
    conditioning: bool | None = None


def kind_of(reading: ZoneReading, mode: str | None) -> str | None:
    """What the zone is doing: adrift, heating, cooling; None if unread or idle."""
    if reading.on is None or reading.temp_c is None:
        return None
    if not reading.on:
        return FREE
    if reading.setpoint_c is None or reading.conditioning is False:
        return None
    if mode == HEAT and reading.temp_c < reading.setpoint_c - ACTIVE_MARGIN_C:
        return HEAT
    if mode == COOL and reading.temp_c > reading.setpoint_c + ACTIVE_MARGIN_C:
        return COOL
    return None


@dataclass
class _Window:
    kind: str
    start: datetime
    temp0_c: float
    temp_c: float
    seconds: float = 0.0
    outdoor_s: float = 0.0
    pv_s: float = 0.0


@dataclass
class Rate:
    mean_c_h: float
    samples: int = 1


@dataclass
class ZoneThermal:
    """Learned for one zone; persisted without the window under way."""

    # Least squares for (a, b): sums of x·xᵀ and x·y, faded.
    saa: float = 0.0
    sab: float = 0.0
    sbb: float = 0.0
    say: float = 0.0
    sby: float = 0.0
    free_samples: int = 0
    rates: dict[str, Rate] = field(default_factory=dict)
    _window: _Window | None = None

    def feed(self, at: datetime, reading: ZoneReading, outdoor_c: float | None,
             pv_w: float | None, mode: str | None, elapsed_s: float) -> None:
        """One reading, the previous inputs held for ``elapsed_s``."""
        window = self._window
        if window is not None and elapsed_s > 0:
            if outdoor_c is None or (window.kind == FREE and pv_w is None):
                self._window = None
                return
            window.seconds += elapsed_s
            window.outdoor_s += outdoor_c * elapsed_s
            window.pv_s += (pv_w or 0.0) * elapsed_s
        if window is not None and (reading.on is None or reading.temp_c is None):
            # A lost reading ends the window untaught: its last temperature is stale.
            self._window = None
            return
        kind = kind_of(reading, mode)
        if window is not None and reading.temp_c is not None:
            window.temp_c = reading.temp_c
        if window is not None and (kind != window.kind or window.seconds >= _length(window)):
            self._close(window)
            window = self._window = None
        if window is None and kind is not None and reading.temp_c is not None:
            self._window = _Window(kind, at, reading.temp_c, reading.temp_c)

    def _close(self, window: _Window) -> None:
        if window.seconds < (MIN_FREE_S if window.kind == FREE else MIN_ACTIVE_S):
            return
        rate = (window.temp_c - window.temp0_c) * 3600 / window.seconds
        if abs(rate) > MAX_RATE_C_H:
            return
        if window.kind == FREE:
            indoor = (window.temp0_c + window.temp_c) / 2
            self._learn_free(window.outdoor_s / window.seconds - indoor,
                             window.pv_s / window.seconds / 1000, rate)
            return
        towards = rate if window.kind == HEAT else -rate
        if towards <= 0:
            return
        known = self.rates.get(window.kind)
        if known is None:
            self.rates[window.kind] = Rate(towards)
            return
        known.mean_c_h += ALPHA * (towards - known.mean_c_h)
        known.samples += 1

    def _learn_free(self, x_a: float, x_b: float, y: float) -> None:
        self.saa = self.saa * FADE + x_a * x_a
        self.sab = self.sab * FADE + x_a * x_b
        self.sbb = self.sbb * FADE + x_b * x_b
        self.say = self.say * FADE + x_a * y
        self.sby = self.sby * FADE + x_b * y
        self.free_samples += 1

    def drift(self) -> tuple[float, float] | None:
        """(a per hour, b in °C/h per kW of panels); None until learned.

        Without enough sunny hours to tell ``b`` apart, ``b`` is 0 and ``a``
        is fitted alone: the losses are known before the sun is. No intercept:
        a neighbouring room's heat lands in ``a`` and ``b`` — they describe
        the room as lived in, not its walls.
        """
        if self.free_samples < MIN_FREE_SAMPLES or self.saa <= 0:
            return None
        det = self.saa * self.sbb - self.sab * self.sab
        if self.sbb <= 0 or det <= 1e-6 * self.saa * self.sbb:
            return self.say / self.saa, 0.0
        return ((self.say * self.sbb - self.sby * self.sab) / det,
                (self.saa * self.sby - self.sab * self.say) / det)

    def rate_c_h(self, mode: str) -> float | None:
        known = self.rates.get(mode)
        return known.mean_c_h if known and known.samples >= MIN_ACTIVE_SAMPLES else None

    def lead_time(self, from_c: float, to_c: float, mode: str) -> timedelta | None:
        """How long the zone takes to go from ``from_c`` to ``to_c``; 0 if there."""
        gap = to_c - from_c if mode == HEAT else from_c - to_c
        if gap <= 0:
            return timedelta(0)
        rate = self.rate_c_h(mode)
        return None if rate is None else timedelta(hours=gap / rate)


def _length(window: _Window) -> float:
    return FREE_WINDOW_S if window.kind == FREE else ACTIVE_WINDOW_S


ZONE_ON = {"off": False, "auto": True, "heat": True, "cool": True, "heat_cool": True}
ZONE_ACTION = {"heating": True, "cooling": True, "idle": False, "off": False}


def reading_of(state: str | None, attributes: Mapping[str, Any]) -> ZoneReading:
    """A zone's thermostat state as a reading: on (auto, heat, cool) or off,
    its setpoint, its room temperature, and whether it conditions now."""
    if state is None:
        return ZoneReading(None, None, None)
    return ZoneReading(ZONE_ON.get(state), _number(attributes.get("temperature")),
                       _number(attributes.get("current_temperature")),
                       ZONE_ACTION.get(str(attributes.get("hvac_action"))))


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def thermal_as_dict(zone: ZoneThermal) -> dict[str, Any]:
    return {"libre": [zone.saa, zone.sab, zone.sbb, zone.say, zone.sby, zone.free_samples],
            "vitesse": {k: [r.mean_c_h, r.samples] for k, r in zone.rates.items()}}


def thermal_from_dict(data: dict[str, Any] | None) -> ZoneThermal:
    """A stored zone, or a blank one if it cannot be read."""
    try:
        saa, sab, sbb, say, sby, n = (data or {}).get("libre", [0, 0, 0, 0, 0, 0])
        rates = {k: Rate(float(v[0]), int(v[1]))
                 for k, v in (data or {}).get("vitesse", {}).items()}
        return ZoneThermal(float(saa), float(sab), float(sbb), float(say), float(sby),
                           int(n), rates)
    except (TypeError, ValueError, AttributeError, IndexError, KeyError):
        return ZoneThermal()
