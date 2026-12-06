"""What the pilot asks of the ESS, and what the battery hides from the meter.

Pure — no `homeassistant` import.

Three small rules, each with its own failure mode in mind.

**The grid setpoint.** The owner's rule: never draw from the grid while the
panels produce, nor during the peak hours of a Rouge day; the rest of the
time a few watts either way are fine. The ESS regulates the meter to a
setpoint and swings ±70 W around it, so "never draw" is a setpoint a little
below zero (`strict_w`), and the rest of the time a little above
(`relaxed_w`), so that the battery is not exported by night. Every change
is a write to the GX's settings: the panels must hold their level before the
rule follows them, two writes are kept apart, and a day has a quota.

**The charge slot.** The GX's own scheduled charge, 22:00 for eight hours,
to a SoC: armed on the evening of a night the plan wants charged, left alone
through that night — charged, the battery must be *held* until the peak, and
the slot is what holds it — and disarmed by day. If Home Assistant dies the
GX ends the charge by itself, at its SoC or at 06:00.

**The meter the router reads.** The ESS pins the grid to the setpoint: what
the battery absorbs is surplus the router cannot see, and what it gives back
hides a draw. `router_grid_w` puts the battery's power back, by priority.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .day_heat import DayHeat
from .energy_plan import CHARGE_MODES, PEAK_END, PEAK_START
from .tempo import is_rouge, maybe_rouge

# The ESS regulates within ±70 W of its setpoint (measured, Dec 2026).
DEFAULT_STRICT_W: float = -50.0
# What the owner had set by hand on the GX.
DEFAULT_RELAXED_W: float = 30.0
# A setpoint is a trim, not a way to sell the battery: whatever is
# configured, nothing beyond this is ever written. Left behind by a dead
# Home Assistant, the worst it costs is this many watts for a night.
SETPOINT_BOUND_W: float = 100.0
# The GX's setpoint moves by tens.
SETPOINT_STEP_W: float = 10.0

# The slot is armed from the hour before off-peak, and lives until the peak.
ARM_FROM = time(21)
SLOT_START = PEAK_END
SLOT_MINUTES: float = 8 * 60.0


@dataclass(frozen=True)
class SetpointConfig:
    strict_w: float = DEFAULT_STRICT_W
    relaxed_w: float = DEFAULT_RELAXED_W
    # The panels "produce" above pv_on_w held for on_hold, and stop below
    # pv_off_w held for off_hold: dawn, dusk and a grey noon hover around
    # any single threshold.
    pv_on_w: float = 100.0
    pv_off_w: float = 50.0
    on_hold: timedelta = timedelta(minutes=10)
    off_hold: timedelta = timedelta(minutes=30)
    # Writes to the GX's settings: apart by this much, and no more per day.
    dwell: timedelta = timedelta(minutes=30)
    max_writes_per_day: int = 12


def bounded(watts: float) -> float:
    """A setpoint the GX accepts and the pilot allows itself."""
    capped = max(-SETPOINT_BOUND_W, min(SETPOINT_BOUND_W, watts))
    return round(capped / SETPOINT_STEP_W) * SETPOINT_STEP_W


def is_peak(now: datetime, is_hc: bool | None) -> bool:
    """Peak hours: by the tariff's own sensor, by the clock without it."""
    if is_hc is not None:
        return not is_hc
    return PEAK_START <= now.time() < PEAK_END


@dataclass
class SunWatch:
    """Whether the panels produce, once their level has held. Not persisted."""

    producing: bool = False
    since: datetime | None = None     # when the level first contradicted `producing`

    def feed(self, now: datetime, pv_w: float | None, cfg: SetpointConfig) -> bool:
        """An unread meter leaves things as they are, and restarts the clock."""
        if pv_w is None:
            self.since = None
            return self.producing
        contradicts = pv_w < cfg.pv_off_w if self.producing else pv_w >= cfg.pv_on_w
        if not contradicts:
            self.since = None
            return self.producing
        if self.since is None:
            self.since = now
        hold = cfg.off_hold if self.producing else cfg.on_hold
        if now - self.since >= hold:
            self.producing, self.since = not self.producing, None
        return self.producing


@dataclass(frozen=True)
class Setpoint:
    watts: float
    reason: str


def wanted_setpoint(now: datetime, *, healthy: bool, producing: bool,
                    colour: str | None, is_hc: bool | None, heating: bool = False,
                    cfg: SetpointConfig = SetpointConfig()) -> Setpoint:
    """The owner's rule. An unread colour is taken for Rouge: a few watts
    exported for nothing cost less than a peak hour bought at Rouge."""
    strict, relaxed = bounded(cfg.strict_w), bounded(cfg.relaxed_w)
    if not healthy:
        return Setpoint(relaxed, "batterie indisponible ou en alarme")
    if producing:
        return Setpoint(strict, "production solaire : aucun soutirage")
    if heating and is_peak(now, is_hc):
        return Setpoint(strict, "chauffe de jour sur la batterie : aucun soutirage")
    if is_peak(now, is_hc) and maybe_rouge(colour):
        known = "Rouge" if is_rouge(colour) else "couleur Tempo inconnue"
        return Setpoint(strict, f"heures pleines, {known} : aucun soutirage")
    return Setpoint(relaxed, "ni soleil ni heures pleines Rouge")


@dataclass
class WriteBudget:
    """How often the GX's settings may be written. Not persisted: a restart
    grants one write at once, which is the one that restores a setpoint."""

    last_at: datetime | None = None
    day: date | None = None
    count: int = 0

    def allows(self, now: datetime, cfg: SetpointConfig) -> bool:
        if self.last_at is not None and now - self.last_at < cfg.dwell:
            return False
        return self.day != now.date() or self.count < cfg.max_writes_per_day

    def spend(self, now: datetime) -> None:
        if self.day != now.date():
            self.day, self.count = now.date(), 0
        self.count += 1
        self.last_at = now


def needs_write(wanted: float, actual: float | None) -> bool:
    """Only a setpoint that was read and differs is written."""
    return actual is not None and abs(actual - wanted) >= SETPOINT_STEP_W / 2


def in_slot_window(now: datetime) -> bool:
    """From the hour before off-peak until the peak: the slot's own night."""
    return now.time() >= ARM_FROM or now.time() < PEAK_START


def slot_wanted(now: datetime, plan_mode: str | None, enabled: bool | None) -> bool | None:
    """Whether the charge slot should be enabled; None to leave it alone.

    By day it is off, whoever turned it on. On its night it is armed when the
    plan asks, and an armed slot stays: once the target is reached the plan
    says "enough", and disarming then would hand the charge back to the
    off-peak hours it was bought in.
    """
    if enabled is None:
        return None
    if not in_slot_window(now):
        return False
    return enabled or plan_mode in CHARGE_MODES


def battery_first(now: datetime, colour: str | None, is_hc: bool | None) -> bool:
    """Peak hours of a day *known* Rouge: a kWh stored is worth four routed.

    Unknown is not Rouge here: the heater and the pump would starve on every
    morning RTE is late.
    """
    return is_rouge(colour) and is_peak(now, is_hc)


def router_grid_w(grid_w: float, battery_ac_w: float | None, *, first: bool) -> float:
    """The grid as the router must see it. ``battery_ac_w`` > 0 charges.

    Loads first — the usual case: the meter without the battery. What it
    absorbs is surplus to route, and the battery takes what the loads leave.
    Battery first: its charge stays hidden, so the loads only see what it
    could not take. Either way a discharge counts as a draw: a load must
    never be kept running on the battery because the meter looks quiet.
    """
    if battery_ac_w is None:
        return grid_w
    if first:
        return grid_w - min(battery_ac_w, 0.0)
    return grid_w - battery_ac_w


@dataclass(frozen=True)
class BatteryView:
    """What the battery's side hands the router on each tick."""

    ac_w: float | None = None         # > 0 charging; None when unread
    first: bool = False               # the battery outranks heater and pump
    day_heat: DayHeat | None = None   # None: no battery-assisted heating


__all__ = [
    "BatteryView",
    "ARM_FROM",
    "SLOT_MINUTES",
    "SLOT_START",
    "Setpoint",
    "SetpointConfig",
    "SunWatch",
    "WriteBudget",
    "battery_first",
    "bounded",
    "in_slot_window",
    "is_peak",
    "needs_write",
    "router_grid_w",
    "slot_wanted",
    "wanted_setpoint",
]
