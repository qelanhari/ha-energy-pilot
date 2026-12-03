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
        )
    except (KeyError, TypeError, ValueError):
        return BatteryMemory()
