"""Who gets the surplus, and in what order.

The two brains under :mod:`loads` each decide well on their own, and each one
already reasons in deltas — "if I add my draw to the grid, are we still
exporting?". What they cannot do is know about each other: run them on the same
meter reading and both claim the same watts, which is how a 650 W water heater
and a 340 W pump step get started against 700 W of surplus.

So this module does not re-implement affordability. It hands each load a grid
figure that already accounts for what the ones above it have taken:

    water heater   sees the real smoothed grid
    pool           sees it *plus* whatever the water heater just claimed

and the order of that list is the priority. For that order to hold, the pump's
draw above its baseline — all of it in winter, when v1 runs on the sun alone —
is handed back to the heater: it is surplus the pump borrowed and steps down
from, not consumption the heater must work around.

Above both come the machines humans start: dishwasher, washer, dryer. Until
their last heating they have priority, so the heating power they still owe is
reserved against the heater's start, which commits two hours — see
:class:`RunningAppliance`. The pump, which stops at once, is not held back:
it makes way when a machine heats.

One exception to the order, on holiday: the battery is served first, but the
pump's winter day still goes ahead of its charge — see :class:`PoolGrid`.

Pure module: no Home Assistant import, no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from . import day_heat, pool_need
from .loads import pool as pool_load
from .loads import water_heater as water_load
from .solar_curve import Sky
from .solar_start import WASHER_PROFILE

# Fallback average draw per appliance, used until enough cycles have been
# watched to know better. A dishwasher cycle measured here came to ~885 Wh over
# 63 minutes, so a little over 800 W spread across the hour — the heating
# phases are brutal but they are a minority of the cycle.
# Heating power of each machine, the step its element adds to the meter.
# Dishwasher: 1 940-2 015 W above the ambient base (README traces). Washer: its
# measured profile's heating. Dryer: 1 124.5 Wh over 35.3 min on 23/10, nearly
# all heating — replaced by the learned mean once cycles have been watched.
HEATING_W: dict[str, float] = {
    "lave_vaisselle": 1980.0,
    "lave_linge": max(watts for _, watts in WASHER_PROFILE),
    "seche_linge": 1900.0,
}
FALLBACK_HEATING_W: float = 2000.0
# Machines whose last heating cannot be told: the dryer heats until it stops.
HEATS_TO_THE_END: frozenset[str] = frozenset({"seche_linge"})
# Over its last minutes a cycle can barely overlap a two-hour hold: the reserve
# fades out over this span. Ten minutes at 2 kW is ~330 Wh, five cents at a
# blue peak-hour rate, against a heater start delayed until the machine stops.
TAPER_MINUTES: float = 10.0


@dataclass(frozen=True)
class RunningAppliance:
    """A machine a human started — or armed — and the heating it still owes.

    Until its last heating, a machine comes before the water heater and the
    pump: its next heating must find the surplus free. After it, what is left
    (tumbling, rinsing, drying on residual heat) is small and already on the
    meter, so nothing is reserved.
    """

    name: str
    # Learned mean draw over whole cycles; for the dryer, its heating power.
    mean_draw_w: float | None = None
    remaining_min: float | None = None
    # True once the last heating is over. Unknown is False: keep priority.
    heating_done: bool = False
    # What the meter already shows of it: reserving it again would count twice.
    drawing_w: float = 0.0
    # Armed for a solar start, not running yet: no end to fade towards.
    waiting: bool = False

    @property
    def heating_w(self) -> float:
        if (self.name in HEATS_TO_THE_END and self.mean_draw_w is not None
                and self.mean_draw_w > 0):
            return self.mean_draw_w
        return HEATING_W.get(self.name, FALLBACK_HEATING_W)

    @property
    def reserve_w(self) -> float:
        if self.heating_done:
            return 0.0
        owed = max(0.0, self.heating_w - self.drawing_w)
        left = self.remaining_min
        if self.waiting or left is None or left <= 0 or left >= TAPER_MINUTES:
            return owed
        return owed * left / TAPER_MINUTES


# The washer heats while it washes (or steams, or dries); from the rinse on,
# as ThinQ reports it, its heating is over.
WASHER_HEATING_OVER: frozenset[str] = frozenset(
    {"rincage", "essorage", "refroidissement", "attente_rincage"})


def has_priority(appliance: RunningAppliance) -> bool:
    """A machine under way that still has to heat: everything else makes way."""
    return not appliance.waiting and not appliance.heating_done


def heating_done(name: str, *, stage: str | None = None, heats: int = 0,
                 expected_heats: int | None = None, heating_now: bool = False) -> bool:
    """Whether a machine's last heating is behind it. Unknown is False."""
    if name == "lave_linge":
        return stage in WASHER_HEATING_OVER
    if name == "lave_vaisselle":
        return (expected_heats is not None and heats >= expected_heats
                and not heating_now)
    return False


@dataclass(frozen=True)
class PoolGrid:
    """The meter without the battery, for the pump's day on a holiday.

    Away, the battery comes first and its charge is hidden from the loads
    (``battery_control.router_grid_w``): the heater waits for a real export.
    The pump's winter need — two hours, of which the stir — is still judged
    as on any other day, the charge counted as surplus and a discharge as a
    draw: behind the battery it never ran at noon and fell to the off-peak
    top-up (measured: 1 250 W into the battery, −45 W shown to the pump).
    """

    smooth_w: float | None      # None: unread, or not fed for long enough
    now_w: float | None         # the same meter, unsmoothed


@dataclass(frozen=True)
class Allocation:
    """What the router decided, and enough of its reasoning to display it."""

    water: water_load.Decision
    pool: pool_load.Decision
    grid_smooth_w: float
    appliance_reserve_w: float
    grid_for_pool_w: float
    claimed_by_water_w: float
    # The pump's draw above v1 in automatic mode, counted as surplus for the
    # heater (and the armed washer): the pump yields it.
    pool_yield_w: float = 0.0
    # The pump runs, or would, off the battery's charge: the grid the battery
    # is first on does not show its draw (see ``PoolGrid``).
    pool_on_charge: bool = False
    # The pump's day: needed, done, what pays for it, why it waits.
    pool_status: pool_need.Status = pool_need.Status()


def appliance_reserve_w(running: list[RunningAppliance]) -> float:
    """Watts to keep out of reach of an irreversible decision."""
    return sum(appliance.reserve_w for appliance in running)


def on_charge(pool_inputs: pool_load.Inputs, pool_thr: pool_load.Thresholds,
              bare: PoolGrid | None) -> bool:
    """A holiday's winter day: the pump runs off the battery's charge.

    Stopped, its watts go back into the battery, not onto the meter the
    battery is first on: nothing the heater could claim.
    """
    return bare is not None and _solar_only(pool_inputs, pool_thr)


def pool_yield_w(pool_inputs: pool_load.Inputs,
                 pool_thr: pool_load.Thresholds | None = None,
                 bare: PoolGrid | None = None) -> float:
    """What the pump would give back to the heater, which comes first.

    Summer: everything above v1, the filtration floor. Winter: all of it —
    v1 then runs on the sun alone, so its watts are surplus too. A speed
    chosen by hand is the user's, and gives nothing. Neither does a pump
    run off the battery's charge (:func:`on_charge`).
    """
    pool_thr = pool_thr or pool_load.Thresholds()
    speed = pool_load._safe_speed(pool_inputs.pump_speed)
    if on_charge(pool_inputs, pool_thr, bare):
        return 0.0
    if _solar_only(pool_inputs, pool_thr):
        return float(pool_load.PUMP_W[speed])
    if pool_inputs.mode not in (pool_load.MODE_AUTO, pool_load.MODE_SUMMER):
        return 0.0
    return max(0.0, pool_load.PUMP_W[speed] - pool_load.PUMP_W[1])


def _solar_only(pool_inputs: pool_load.Inputs, pool_thr: pool_load.Thresholds) -> bool:
    """Winter by day: the pump runs only while the sun pays for it."""
    if pool_inputs.mode == pool_load.MODE_WINTER:
        winter = True
    elif pool_inputs.mode == pool_load.MODE_AUTO:
        winter = pool_load.season_for(pool_inputs, pool_thr) == pool_load.SEASON_WINTER
    else:
        return False
    return (winter and pool_inputs.daylight
            and pool_load.winter_top_up_due(pool_inputs, pool_thr) is None)


def route(
    grid_smooth_w: float,
    water_inputs: water_load.Inputs,
    water_thr: water_load.Thresholds,
    pool_inputs: pool_load.Inputs,
    pool_thr: pool_load.Thresholds,
    running: list[RunningAppliance] | None = None,
    *,
    heat: day_heat.DayHeat | None = None,
    sky: Sky | None = None,
    battery_full: bool | None = None,
    grid_now_w: float | None = None,
    bare: PoolGrid | None = None,
    away: bool = False,
) -> Allocation:
    """Decide for every load, in priority order.

    Machines still to heat come first, but only against what cannot be
    stopped at once: the heater, whose contactor commits two hours. Its reserve
    weighs on the heater's start only — a contactor already closed has nothing
    left to decide. The pump stops in seconds, so it may use the surplus while
    a machine waits or pauses between heats, and makes way the moment one
    heats (see ``SolarRouter``).

    With a battery, ``grid_smooth_w`` is the meter with the battery's power
    put back (``battery_control.router_grid_w``), and ``heat`` lets the
    heater's day cycle count on what the battery holds (:mod:`day_heat`).
    ``battery_full`` (None without a battery) holds the pump to its day's
    need while the battery still stores (:mod:`pool_need`).

    ``grid_now_w`` is the same meter, unsmoothed: the pump steps up only if
    it agrees (see :func:`_confirmed`).

    ``bare`` is given while a holiday serves the battery first (and it still
    stores): the pump's winter day is then judged on the meter without the
    battery, the heater still on ``grid_smooth_w`` (see :class:`PoolGrid`).
    ``away`` only names the holiday in the pump's reason.
    """
    running = running or []
    reserve = appliance_reserve_w(running)
    yielded = pool_yield_w(pool_inputs, pool_thr, bare)

    # A reserve makes the grid look *less* favourable: it is surplus already
    # spoken for. The pump's borrowed watts make it look *more* favourable:
    # they are the heater's by priority.
    already_engaged = water_inputs.signal_currently_on
    water_grid = grid_smooth_w - yielded
    if not already_engaged:
        water_grid += reserve
    seen = replace(water_inputs, grid_smooth_w=water_grid)
    water = day_heat.decide(seen, water_thr, water_load.decide(seen, water_thr),
                            heat, sky, reserve_w=reserve)

    # What the heater will actually add to the meter, if it runs. When it is
    # already drawing, it is in the reading and claims nothing more.
    claimed = 0.0
    if water.boost_until is not None:
        claimed = max(0.0, day_heat.BOOST_DRAW_W - water_inputs.heater_power_w)
    elif water.signal_switch_on:
        claimed = max(0.0, water_thr.heater_nominal_w - water_inputs.heater_power_w)

    seen_pool, brain = _pool_brain(replace(pool_inputs, grid_w=grid_smooth_w + claimed),
                                   pool_thr, grid_now_w, claimed, bare)
    pool, pool_status = pool_need.decide(
        seen_pool, pool_thr, brain,
        pool_need.Context(
            away=away, full=battery_full, heat=heat, sky=sky,
            heater_kwh=day_heat.owed_kwh(water_inputs, water_thr, heat) if heat else 0.0,
            heater_busy=(water.signal_switch_on or water_inputs.signal_currently_on
                         or water.boost_until is not None),
            machine_busy=reserve > 0 or any(has_priority(item) for item in running)))

    return Allocation(
        water=water,
        pool=pool,
        grid_smooth_w=grid_smooth_w,
        appliance_reserve_w=reserve,
        grid_for_pool_w=seen_pool.grid_w,
        claimed_by_water_w=claimed,
        pool_yield_w=yielded,
        pool_on_charge=on_charge(pool_inputs, pool_thr, bare),
        pool_status=pool_status,
    )


def _confirmed(seen: pool_load.Inputs, thr: pool_load.Thresholds,
               grid_now_w: float | None, claimed: float) -> pool_load.Decision:
    """The pump's brain, with a step up the live meter has to confirm.

    The smoothed grid trails a load that has just started by minutes. On
    6 Dec 2026 the heater began drawing at 11:19 and the pump, still shown
    670 W of surplus, went to v2 at 11:20: three minutes on the battery
    under the sun. Stepping down stays on the smoothed figure — a cloud is
    not a reason to stop.
    """
    brain = pool_load.decide(seen, thr)
    if grid_now_w is None or brain.target_speed <= seen.pump_speed:
        return brain
    live = pool_load.decide(replace(seen, grid_w=max(seen.grid_w, grid_now_w + claimed)), thr)
    if live.target_speed >= brain.target_speed:
        return brain
    if live.target_speed >= seen.pump_speed:
        return live
    return replace(brain, target_speed=seen.pump_speed, enter_v3=False, leave_v3=False,
                   reason="surplus pas encore confirmé par le compteur")


def _pool_brain(seen: pool_load.Inputs, thr: pool_load.Thresholds,
                grid_now_w: float | None, claimed: float, bare: PoolGrid | None
                ) -> tuple[pool_load.Inputs, pool_load.Decision]:
    """The pump's brain and the grid it was shown: the bare one on a holiday."""
    if bare is None or not on_charge(seen, thr, bare):
        return seen, _confirmed(seen, thr, grid_now_w, claimed)
    if bare.smooth_w is None:
        # Unread or just fed: it starts nothing, and stops nothing either.
        speed = pool_load._safe_speed(seen.pump_speed)
        held = replace(pool_load.decide(seen, thr), target_speed=speed, enter_v3=False,
                       leave_v3=False,
                       reason="vacances : compteur hors batterie en attente, vitesse tenue")
        return seen, held
    seen = replace(seen, grid_w=bare.smooth_w + claimed)
    return seen, _confirmed(seen, thr, bare.now_w, claimed)


def summary(allocation: Allocation) -> str:
    """One line for a log or a sensor attribute."""
    parts = [f"réseau {allocation.grid_smooth_w:.0f} W"]
    if allocation.appliance_reserve_w:
        parts.append(f"réservé aux appareils {allocation.appliance_reserve_w:.0f} W")
    if allocation.claimed_by_water_w:
        parts.append(f"chauffe-eau {allocation.claimed_by_water_w:.0f} W")
    parts.append(f"piscine v{allocation.pool.target_speed}")
    return " · ".join(parts)


__all__ = [
    "WASHER_HEATING_OVER",
    "Allocation",
    "RunningAppliance",
    "PoolGrid",
    "appliance_reserve_w",
    "has_priority",
    "heating_done",
    "on_charge",
    "pool_yield_w",
    "route",
    "summary",
]
