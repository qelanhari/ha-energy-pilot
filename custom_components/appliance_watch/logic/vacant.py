"""What the empty house draws, for the battery's night away on holiday.

Pure — no `homeassistant` import.

The learned profiles are the routine's: planned on them, an empty 28 Dec 2026
asked for 7 kWh of house and 3.6 kWh of clim, while the meter read 160-190 W
and the clim nothing. Away:

* the house draws at most what it draws asleep (23:00-06:00 of the learned
  profile, 188 W that day);
* the clim draws its learned hours only where the plan warms a room above its
  holiday setpoint (the cleaner's morning, preheat included), and what its
  meter read on the other hours of the stay (`feed_idle`) the rest of the
  time — nothing until the rooms are down to it.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta

from .clim_profile import ClimDraw, ClimProfile, hour_start
from .climate_model import smooth
from .climate_plan import HORIZON, ZonePlan
from .solar_curve import Sky

# Holding a setpoint cycles over an hour: a shorter mean would swing the target.
IDLE_TAU_S: float = 6 * 3600.0
ASLEEP_HOURS: tuple[int, ...] = (23, 0, 1, 2, 3, 4, 5)


def vacant_house_w(house_w: Sequence[float]) -> tuple[float, ...]:
    """The learned profile, no hour above the mean of the sleeping ones."""
    asleep = sum(house_w[h] for h in ASLEEP_HOURS) / len(ASLEEP_HOURS)
    return tuple(min(w, asleep) for w in house_w)


def vacant_sky(sky: Sky | None) -> Sky | None:
    return None if sky is None else replace(sky, house_w=vacant_house_w(sky.house_w))


def warmed_hours(plans: Iterable[tuple[ZonePlan, float]]) -> frozenset[datetime]:
    """The hours any room is wanted above what it holds away (its plan, that)."""
    out: set[datetime] = set()
    for plan, held_c in plans:
        ends = [step.start for step in plan.steps[1:]]
        ends.append(plan.steps[0].start + HORIZON)
        for step, end in zip(plan.steps, ends):
            target = step.want.target_c
            if target is None or target <= held_c:
                continue
            at = hour_start(step.start)
            while at < end:
                out.add(at)
                at += timedelta(hours=1)
    return frozenset(out)


def feed_idle(idle_w: float, at: datetime, watts: float | None, elapsed_s: float,
              *, away: bool, warmed: frozenset[datetime]) -> float:
    """The clim's mean draw with no room warmed. At home it fades to 0: a stay
    starts with warm rooms, and someone passing by does not wipe it."""
    if not away:
        watts = 0.0
    elif hour_start(at) in warmed:
        return idle_w
    return smooth(idle_w, watts, elapsed_s, IDLE_TAU_S) or 0.0


def vacant_clim(draw: ClimDraw | None, warmed: frozenset[datetime],
                idle_w: float) -> ClimDraw | None:
    """The learned draw on the warmed hours, the idle one on the others.
    Unknown stays unknown; a constant (no clim, 0) stays as it is."""
    if not isinstance(draw, ClimProfile):
        return draw
    return replace(draw, only=warmed, idle_w=max(idle_w, 0.0))
