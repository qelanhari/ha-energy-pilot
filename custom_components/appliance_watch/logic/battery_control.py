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

**The charge slot.** The GX's own scheduled charge, to a SoC, ending at
05:55. Below its target the battery is first *held*: from 22:00 the slot is
armed at the SoC it has, so the house runs on the grid — a kWh it gave first
would be bought back off-peak at the same price, minus the round trip
(07/12). The charge itself starts as late as the missing energy allows (the
SoC still moves until then, so the start is not written in advance), by
raising the slot's SoC to the target. Armed, the slot is left alone
through the rest of the night — charged, the battery must be *held* until
the peak, and the slot is what holds it — and disarmed by day. If Home
Assistant dies once it is armed, the GX ends the charge by itself, at its
SoC or at 05:55; if it dies before, that night is not charged.
A *hold* (eve of a Blanc, Bleu after Bleu) uses the same slot without ever
charging: armed only once the SoC has come down to the target — an armed
slot does not discharge the battery — at the SoC it has then.

**The meter the router reads.** The ESS pins the grid to the setpoint: what
the battery absorbs is surplus the router cannot see, and what it gives back
hides a draw. `router_grid_w` puts the battery's power back, by priority.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .battery import BatterySpec, Efficiency
from .day_heat import DayHeat
from .energy_plan import PEAK_END, PEAK_START, SLOT_MODES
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

# The slot lives in the off-peak night and ends just before the peak.
SLOT_END = time(5, 55)
# A charge to 100 % must reach it this long before the slot ends: the BMS
# balances the cells while the charger holds the top. Unmeasured; 12 mV of
# spread on 6 Dec 2026 needs far less, a drifted pack more.
BALANCE_HOLD = timedelta(hours=1)


@dataclass(frozen=True)
class ChargeRate:
    """How fast the slot is trusted to charge — on the slow side, so that
    the target is reached. Not learned yet: no grid charge has been watched.

    The MultiPlus-II 48/5000 charges at 70 A, ~3.6 kW; the BMS tapers an LFP
    pack near the top, taken here from 95 %.
    """

    bulk_w: float = 3000.0
    top_w: float = 1000.0
    top_from_pct: float = 95.0
    margin: float = 0.15
    slack: timedelta = timedelta(minutes=15)


def charge_time(soc_pct: float, target_pct: float, spec: BatterySpec, eff: Efficiency,
                rate: ChargeRate = ChargeRate()) -> timedelta:
    """Time the slot needs from ``soc_pct`` to ``target_pct``, margins in."""
    def ac_kwh(low: float, high: float) -> float:
        return max(0.0, high - low) / 100 * spec.capacity_kwh / eff.charge

    knee = min(max(soc_pct, rate.top_from_pct), target_pct)
    hours = (ac_kwh(soc_pct, min(target_pct, knee)) / (rate.bulk_w / 1000)
             + ac_kwh(knee, target_pct) / (min(rate.top_w, rate.bulk_w) / 1000))
    if hours <= 0:
        return timedelta()
    return timedelta(hours=hours * (1 + rate.margin)) + rate.slack


def slot_end(now: datetime) -> datetime:
    """The 05:55 this night ends at."""
    end = now.replace(hour=SLOT_END.hour, minute=SLOT_END.minute, second=0, microsecond=0)
    return end if now < end else end + timedelta(days=1)


def off_peak_start(now: datetime) -> datetime:
    """The 22:00 this night begins at."""
    return (slot_end(now) - timedelta(days=1)).replace(hour=PEAK_END.hour, minute=0)


def hold_start(now: datetime, soc_pct: float, target_pct: float) -> datetime | None:
    """From off-peak on, a battery below tonight's target is held, not
    discharged into the house and bought back; None when above it."""
    return off_peak_start(now) if soc_pct < target_pct else None


def keep_start(now: datetime, soc_pct: float, target_pct: float) -> datetime | None:
    """A battery kept for tomorrow is held from off-peak once it has come
    down to its target; None while above it, discharging into the night."""
    return off_peak_start(now) if soc_pct <= target_pct else None


def held_soc(soc_pct: float, target_pct: float) -> float:
    """The slot's SoC for a hold: the SoC it has, never above the target."""
    return min(float(math.floor(soc_pct)), target_pct)


def slot_soc(now: datetime, soc_pct: float, target_pct: float, charge_from: datetime) -> float:
    """The slot's SoC: the target once the charge must begin, before that
    the SoC the battery has — held, neither charged nor discharged."""
    return target_pct if now >= charge_from else float(math.floor(soc_pct))


def latest_start(now: datetime, soc_pct: float, target_pct: float, spec: BatterySpec,
                 eff: Efficiency, rate: ChargeRate = ChargeRate()) -> datetime:
    """When the charge must begin to end at 05:55; never before off-peak.

    A target of 100 % ends ``BALANCE_HOLD`` earlier, so the balancing
    happens inside the slot rather than on peak-hour power.
    """
    end = slot_end(now)
    if target_pct >= 100:
        end -= BALANCE_HOLD
    return max(end - charge_time(soc_pct, target_pct, spec, eff, rate), off_peak_start(now))


@dataclass(frozen=True)
class SetpointConfig:
    strict_w: float = DEFAULT_STRICT_W
    relaxed_w: float = DEFAULT_RELAXED_W
    # The panels "produce" above pv_on_w held for on_hold, and stop below
    # pv_off_w held for off_hold. pv_off_w stays above the strict export
    # (+ the meters' gap): below it, the watts exported come from the
    # battery, which the owner's rule forbids. Hence the short off_hold.
    pv_on_w: float = 150.0
    pv_off_w: float = 100.0
    on_hold: timedelta = timedelta(minutes=10)
    off_hold: timedelta = timedelta(minutes=5)
    # Writes to the GX's settings (its flash): apart by this much, and no
    # more per day; the last one is kept for the night's (relaxed) value.
    dwell: timedelta = timedelta(minutes=5)
    max_writes_per_day: int = 6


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
    """Whether the panels produce, once their level has held. Not persisted:
    the first reading is taken as it is, so a restart in full sun does not
    wait the on-hold relaxed."""

    producing: bool = False
    since: datetime | None = None     # when the level first contradicted `producing`
    read: bool = False                # a level has been seen since the start

    def feed(self, now: datetime, pv_w: float | None, cfg: SetpointConfig) -> bool:
        """An unread meter leaves things as they are, and restarts the clock."""
        if pv_w is None:
            self.since = None
            return self.producing
        if not self.read:
            self.read, self.producing = True, pv_w >= cfg.pv_on_w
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
    """How often the GX's settings may be written. Persisted, so that a
    restart grants nothing more. The day's last write is reserved for the
    relaxed value: whatever the clouds did, the GX can always be put back
    to the night's setpoint, and never stays exporting the battery."""

    last_at: datetime | None = None
    day: date | None = None
    count: int = 0

    def left(self, now: datetime, cfg: SetpointConfig) -> int:
        return cfg.max_writes_per_day - (self.count if self.day == now.date() else 0)

    def allows(self, now: datetime, cfg: SetpointConfig, wanted: float) -> bool:
        if self.last_at is not None and now - self.last_at < cfg.dwell:
            return False
        left = self.left(now, cfg)
        return left > 1 or (left == 1 and wanted == bounded(cfg.relaxed_w))

    def spend(self, now: datetime) -> None:
        if self.day != now.date():
            self.day, self.count = now.date(), 0
        self.count += 1
        self.last_at = now

    def as_dict(self) -> dict:
        return {"last_at": self.last_at.isoformat() if self.last_at else None,
                "day": self.day.isoformat() if self.day else None, "count": self.count}

    @classmethod
    def from_dict(cls, data: dict | None) -> "WriteBudget":
        """Anything unreadable starts afresh."""
        try:
            return cls(last_at=datetime.fromisoformat(data["last_at"]) if data["last_at"] else None,
                       day=date.fromisoformat(data["day"]) if data["day"] else None,
                       count=int(data["count"]))
        except (TypeError, KeyError, ValueError):
            return cls()


def needs_write(wanted: float, actual: float | None) -> bool:
    """Only a setpoint that was read and differs is written."""
    return actual is not None and abs(actual - wanted) >= SETPOINT_STEP_W / 2


def slot_wanted(now: datetime, plan_mode: str | None, enabled: bool | None,
                start: datetime | None = None) -> bool | None:
    """Whether the charge slot should be enabled; None to leave it alone.

    By day it is off, whoever turned it on. At night it is armed once the
    plan asks *and* ``start`` (see ``latest_start``) has come, and an armed
    slot stays: once the target is reached the plan says "enough", and
    disarming then would hand the charge back to the off-peak hours it was
    bought in.
    """
    if enabled is None:
        return None
    if PEAK_START <= now.time() < PEAK_END:
        return False
    if enabled:
        return True
    return (plan_mode in SLOT_MODES and start is not None
            and start <= now)


def slot_minutes(now: datetime) -> float:
    """From this minute to 05:55: the duration the slot is given."""
    start = now.replace(second=0, microsecond=0)
    return max(1.0, (slot_end(now) - start).total_seconds() / 60)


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
    # First for a holiday alone, and still storing: the pump's winter day
    # still goes ahead of it (``router.PoolGrid``).
    pool_ahead: bool = False
    day_heat: DayHeat | None = None   # None: no battery-assisted heating
    # Driven and well, its energy kept for the empty house: not "undriven".
    away: bool = False
    full: bool | None = None          # at its ceiling; None: no battery read


__all__ = [
    "BatteryView",
    "ChargeRate",
    "BALANCE_HOLD",
    "SLOT_END",
    "charge_time",
    "held_soc",
    "hold_start",
    "keep_start",
    "off_peak_start",
    "latest_start",
    "slot_end",
    "slot_minutes",
    "slot_soc",
    "Setpoint",
    "SetpointConfig",
    "SunWatch",
    "WriteBudget",
    "battery_first",
    "bounded",
    "is_peak",
    "needs_write",
    "router_grid_w",
    "slot_wanted",
    "wanted_setpoint",
]
