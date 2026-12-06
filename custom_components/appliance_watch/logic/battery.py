"""The home battery: what it really holds, and what it can still take.

Pure — no `homeassistant` import.

The MultiPlus enforces the hard limits; the pilot needs the *usable* energy:
what lies between the floor and the state of charge, as the house will get it
in AC — the inverter takes its share on the way out, and on the way in.

The efficiencies start as hypotheses and are learned from the meters: the
GX's DC counters (what entered and left the cells) against the MultiPlus's AC
counters (what the house gave and received). Neither is trusted on a short
window: a ratio is taken only once a few kWh have flowed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import Any

# YP07 16S: 16 cells × 3.2 V × 314 Ah.
DEFAULT_CAPACITY_KWH: float = 16.08
# Chosen by the user: LFP, kept out of its two ends.
DEFAULT_FLOOR_PCT: float = 20.0
DEFAULT_CEILING_PCT: float = 95.0
# Hypotheses until the counters say otherwise (MultiPlus-II datasheet ~94 %).
DEFAULT_CHARGE_EFF: float = 0.94
DEFAULT_DISCHARGE_EFF: float = 0.92
# What a ratio is learned on, and how far a learned value may wander.
LEARN_MIN_KWH: float = 2.0
EFF_BOUNDS: tuple[float, float] = (0.70, 1.0)
EFF_ALPHA: float = 0.2
# Rouge days, and the night before: the peak hours empty the battery within
# hours of sunset, so the top of the cells is not dwelt in.
FULL_PCT: float = 100.0
# A full charge now and then: the BMS balances the cells near the top, and
# LFP's flat curve lets the SoC drift without that landmark.
# Asked for by the cells, not the calendar: when their spread, read near the
# top where LFP cells show it, passes BALANCE_SPREAD_MV (13 mV at rest on
# 6 Dec 2026; the BMS only balances near the top). The days are the fallback,
# for the SoC's sake: a coulomb counter with no landmark drifts.
DEFAULT_BALANCE_DAYS: float = 30.0
BALANCE_SPREAD_MV: float = 30.0
# Where the spread is read: high enough to mean something, below full, where
# the cells part for a moment whatever their balance.
SPREAD_FROM_PCT: float = 95.0
# A spread the BMS cannot close must not call a full charge every night.
SPREAD_MIN_GAP_DAYS: int = 7
# The GX reads 100 at the end of absorption; a rounding below still counts.
FULL_SEEN_PCT: float = 99.5
# Alarm sensors read this when all is well.
NO_ALARM = "no_alarm"


@dataclass(frozen=True)
class BatterySpec:
    """The battery as configured."""

    capacity_kwh: float = DEFAULT_CAPACITY_KWH
    floor_pct: float = DEFAULT_FLOOR_PCT
    ceiling_pct: float = DEFAULT_CEILING_PCT


@dataclass(frozen=True)
class Efficiency:
    """AC→DC on the way in, DC→AC on the way out."""

    charge: float = DEFAULT_CHARGE_EFF
    discharge: float = DEFAULT_DISCHARGE_EFF

    @property
    def round_trip(self) -> float:
        return self.charge * self.discharge


@dataclass(frozen=True)
class Health:
    """Whatever may forbid touching the battery. None = not read."""

    connected: bool | None
    alarms: tuple[str | None, ...] = ()


def healthy(health: Health) -> bool:
    """Connected, and every alarm read and quiet. Anything unread is not health."""
    return health.connected is True and all(a == NO_ALARM for a in health.alarms)


def balance_due(since: date | None, today: date, days: float,
                top_spread_mv: float | None = None) -> bool:
    """A full charge is due: the cells ask for it, or none was seen for
    ``days`` (0: the calendar never asks). ``since`` is the last full charge,
    or the first day watched; unknown, nothing is due."""
    if since is None:
        return False
    elapsed = (today - since).days
    if (top_spread_mv is not None and top_spread_mv > BALANCE_SPREAD_MV
            and elapsed >= SPREAD_MIN_GAP_DAYS):
        return True
    return days > 0 and elapsed >= days


def effective_spec(spec: BatterySpec, *, rouge: bool, balancing: bool) -> BatterySpec:
    """The ceiling of the day: 100 % on Rouge or when a full charge is due.

    The ceiling is the pilot's own — where it stops asking for charge and
    calls the battery full. The ESS itself charges on any surplus no load
    takes, whatever this says.
    """
    if rouge or balancing:
        return replace(spec, ceiling_pct=FULL_PCT)
    return spec


def is_full(soc_pct: float | None, spec: BatterySpec) -> bool:
    """At its ceiling: nothing more to store. Unread is not full."""
    return soc_pct is not None and soc_pct >= min(spec.ceiling_pct, FULL_SEEN_PCT)


def cell_spread_mv(volts: list[float | None]) -> float | None:
    """Highest cell less lowest, in mV; None unless every cell was read."""
    if not volts or any(v is None for v in volts):
        return None
    return round((max(volts) - min(volts)) * 1000, 1)  # type: ignore[type-var,operator]


def usable_kwh(soc_pct: float | None, spec: BatterySpec, eff: Efficiency) -> float | None:
    """AC energy the house can still draw before the floor."""
    if soc_pct is None:
        return None
    above_floor = max(0.0, min(soc_pct, spec.ceiling_pct) - spec.floor_pct)
    return above_floor / 100 * spec.capacity_kwh * eff.discharge


def headroom_kwh(soc_pct: float | None, spec: BatterySpec, eff: Efficiency) -> float | None:
    """AC energy it takes to bring the battery to its ceiling."""
    if soc_pct is None:
        return None
    below_ceiling = max(0.0, spec.ceiling_pct - soc_pct)
    return below_ceiling / 100 * spec.capacity_kwh / eff.charge


def ac_power_w(dc_w: float | None, eff: Efficiency) -> float | None:
    """The battery's DC power seen from the AC side. Positive = charging."""
    if dc_w is None:
        return None
    return dc_w / eff.charge if dc_w > 0 else dc_w * eff.discharge


@dataclass(frozen=True)
class Counters:
    """Cumulative kWh. DC from the GX, AC from the MultiPlus."""

    dc_in: float
    dc_out: float
    ac_in: float
    ac_out: float


def counters(dc_in: float | None, dc_out: float | None,
             ac_in: float | None, ac_out: float | None) -> Counters | None:
    """The four counters, only if all four were read."""
    if dc_in is None or dc_out is None or ac_in is None or ac_out is None:
        return None
    return Counters(dc_in, dc_out, ac_in, ac_out)


@dataclass
class BatteryMemory:
    """Learned efficiencies, and where each ratio's window began. Persisted."""

    eff: Efficiency = Efficiency()
    anchor: Counters | None = None
    charge_samples: int = 0
    discharge_samples: int = 0
    # The last day the SoC was seen at 100 %.
    last_full: date | None = None
    # The first day the battery was watched: the clock starts there, so that
    # a new install does not call for a full charge on its first night.
    watched_from: date | None = None
    # The cells' spread the last time the SoC was near the top, since then.
    top_spread_mv: float | None = None

    @property
    def since(self) -> date | None:
        """What the balancing clock counts from."""
        return self.last_full or self.watched_from

    def saw(self, soc_pct: float | None, today: date,
            spread_mv: float | None = None) -> None:
        """A full charge closes the question; near the top, the spread is kept."""
        if soc_pct is None:
            return
        if self.watched_from is None:
            self.watched_from = today
        if soc_pct >= FULL_SEEN_PCT:
            self.last_full, self.top_spread_mv = today, None
        elif soc_pct >= SPREAD_FROM_PCT and spread_mv is not None:
            self.top_spread_mv = spread_mv

    def feed(self, now: Counters | None) -> None:
        """Take a reading of the four counters; learn once enough has flowed."""
        if now is None:
            return
        if self.anchor is None or _went_back(self.anchor, now):
            self.anchor = now
            return
        self._learn_charge(self.anchor, now)
        self._learn_discharge(self.anchor, now)

    def _learn_charge(self, anchor: Counters, now: Counters) -> None:
        ac = now.ac_in - anchor.ac_in
        if ac < LEARN_MIN_KWH:
            return
        ratio = (now.dc_in - anchor.dc_in) / ac
        self.eff = replace(self.eff, charge=_blend(self.eff.charge, ratio))
        self.charge_samples += 1
        self.anchor = replace(anchor, dc_in=now.dc_in, ac_in=now.ac_in)

    def _learn_discharge(self, anchor: Counters, now: Counters) -> None:
        dc = now.dc_out - anchor.dc_out
        if dc < LEARN_MIN_KWH:
            return
        ratio = (now.ac_out - anchor.ac_out) / dc
        self.eff = replace(self.eff, discharge=_blend(self.eff.discharge, ratio))
        self.discharge_samples += 1
        self.anchor = replace(anchor, dc_out=now.dc_out, ac_out=now.ac_out)


def _went_back(anchor: Counters, now: Counters) -> bool:
    """A counter that decreased was reset: start the windows again."""
    return (now.dc_in < anchor.dc_in or now.dc_out < anchor.dc_out
            or now.ac_in < anchor.ac_in or now.ac_out < anchor.ac_out)


def _blend(current: float, ratio: float) -> float:
    low, high = EFF_BOUNDS
    sample = max(low, min(high, ratio))
    return current + EFF_ALPHA * (sample - current)


def memory_as_dict(memory: BatteryMemory) -> dict[str, Any]:
    anchor = memory.anchor
    return {
        "charge_eff": memory.eff.charge,
        "discharge_eff": memory.eff.discharge,
        "charge_samples": memory.charge_samples,
        "discharge_samples": memory.discharge_samples,
        "anchor": None if anchor is None else [anchor.dc_in, anchor.dc_out,
                                               anchor.ac_in, anchor.ac_out],
        "last_full": memory.last_full.isoformat() if memory.last_full else None,
        "watched_from": memory.watched_from.isoformat() if memory.watched_from else None,
        "top_spread_mv": memory.top_spread_mv,
    }


def memory_from_dict(data: dict[str, Any] | None) -> BatteryMemory:
    """A stored memory, or a fresh one if it cannot be read."""
    if not data:
        return BatteryMemory()
    try:
        anchor = data.get("anchor")
        return BatteryMemory(
            eff=Efficiency(float(data["charge_eff"]), float(data["discharge_eff"])),
            anchor=Counters(*anchor) if anchor else None,
            charge_samples=int(data.get("charge_samples", 0)),
            discharge_samples=int(data.get("discharge_samples", 0)),
            last_full=date.fromisoformat(full) if (full := data.get("last_full")) else None,
            watched_from=date.fromisoformat(seen) if (seen := data.get("watched_from")) else None,
            top_spread_mv=data.get("top_spread_mv"),
        )
    except (KeyError, TypeError, ValueError):
        return BatteryMemory()
