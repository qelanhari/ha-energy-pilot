"""The pool with a battery: what the day needs, and no more.

Pure — no `homeassistant` import.

The pump's brain (`loads.pool`) runs in winter whenever a surplus shows.
Without a battery that surplus left for the grid, so every minute was free.
With one, the "surplus" is what charges the battery: the brain would filter
all day on energy the evening counts on. This module sits after the brain,
in winter only, and holds the pump to the day's need
(`winter_daily_minutes`, of which `winter_stir_minutes` at v2 or v3):

* **Need covered: stop.** What the panels still give goes to the battery.
  A battery at its ceiling stores nothing: the brain's surplus rules stand,
  the watts would be exported otherwise.
* **Stir at v2, not v3.** Both count as a stir since 0.15.0; v2 draws 500 W
  against 1 100 W. v3 is kept for a full battery.
* **Sun first, battery if it can spare it.** When the measured surplus does
  not carry the pump, a driven battery may: by day, off a Rouge day, with no
  machine still to heat and the heater idle, and only if what is left still
  covers the heat the tank is owed today *and* the house until 22:00
  (`day_heat.lasts_the_peak`). The pump never makes the house buy a peak hour.
* **Filtered, the stir waiting: stop.** v1 adds nothing once the filtration
  is done; the surplus goes to the battery until v2 can run (0.28.5).
* **On holiday, the sun only.** The battery is kept for the empty house and
  lends the pump nothing; the router still shows the pump the sun that
  charges it (`router.PoolGrid`), as on any other day.
* **Otherwise, as before.** What the day did not run is topped up at the end
  of the off-peak window (the brain's `winter_top_up_due`).

Summer is left to the brain: it has no daily target to hold the pump to
(v1 is its round-the-clock baseline).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta

from .day_heat import DayHeat, lasts_the_peak
from .energy_plan import PEAK_END
from .loads import pool as pool_load
from .solar_curve import POOL_BASELINE_W, Sky
from .tempo import maybe_rouge

SOLAR = "solaire"
BATTERY = "batterie"
OFF_PEAK = "heures creuses"
# The stir, with a battery: the lowest speed that counts as one.
STIR_SPEED: int = 2
# Away, the battery is driven but lends the pump nothing: the day's need
# runs on the sun alone (ahead of the charge, see ``router.PoolGrid``).
HOLIDAY = "vacances — la batterie est gardée pour la maison"


@dataclass(frozen=True)
class Context:
    """What the pump has to know about the battery and those ahead of it."""

    full: bool | None = None          # None: no battery read — the brain decides
    heat: DayHeat | None = None       # set when the battery is driven and well
    sky: Sky | None = None
    heater_kwh: float | None = 0.0    # the tank's due today; None when unread
    heater_busy: bool = False         # the heater runs or starts
    machine_busy: bool = False        # a machine still has to heat
    away: bool = False                # holiday: a driven battery kept for the house


@dataclass(frozen=True)
class Status:
    """The day's account, for display."""

    needed_min: float | None = None   # None in summer: no daily target
    done_min: float = 0.0
    stir_needed_min: float | None = None
    stir_done_min: float = 0.0
    source: str | None = None         # what pays for the pump now; None stopped
    waiting: str | None = None        # why it is not running on the battery


def _account(i: pool_load.Inputs, thr: pool_load.Thresholds) -> Status:
    return Status(needed_min=max(thr.winter_daily_minutes, thr.winter_stir_minutes),
                  done_min=i.filtered_today_min,
                  stir_needed_min=thr.winter_stir_minutes,
                  stir_done_min=i.stirred_today_min)


def owed_min(i: pool_load.Inputs, thr: pool_load.Thresholds) -> float:
    """Minutes the day still needs, the stir included."""
    return max(thr.winter_daily_minutes - i.filtered_today_min,
               pool_load.winter_stir_owed(i, thr), 0.0)


def mean_draw_w(i: pool_load.Inputs, thr: pool_load.Thresholds) -> float:
    """The pump's mean draw over what is owed: the stir at v2, the rest at v1."""
    owed, stir = owed_min(i, thr), pool_load.winter_stir_owed(i, thr)
    if owed <= 0:
        return 0.0
    wh_min = stir * pool_load.PUMP_W[STIR_SPEED] + (owed - stir) * pool_load.PUMP_W[1]
    return wh_min / owed


def _refusal(i: pool_load.Inputs, thr: pool_load.Thresholds, ctx: Context) -> str | None:
    """Why the battery does not run the pump now; None when it may."""
    if maybe_rouge(i.tempo_color):
        return "jour Rouge ou couleur inconnue"
    if not i.daylight:
        return "nuit — complément en heures creuses"
    if ctx.heat is None:
        return HOLIDAY if ctx.away else "batterie non pilotée"
    if ctx.machine_busy:
        return "une machine doit encore chauffer"
    if ctx.heater_busy:
        return "le chauffe-eau chauffe"
    if ctx.sky is None or ctx.heat.usable_kwh is None or ctx.heater_kwh is None:
        return "prévision, batterie ou cuve illisible"
    return _short(i, thr, ctx.heat, ctx.sky, ctx.heater_kwh)


def _short(i: pool_load.Inputs, thr: pool_load.Thresholds, heat: DayHeat, sky: Sky,
           heater_kwh: float) -> str | None:
    """The battery, once the tank's due is set aside, must last until 22:00."""
    run = timedelta(minutes=owed_min(i, thr))
    # The sky's hourly net already carries the pump's v1.
    extra_w = max(mean_draw_w(i, thr) - POOL_BASELINE_W, 0.0)
    if lasts_the_peak(sky, i.now, run, heat, extra_w, held_kwh=heater_kwh):
        return None
    return (f"la batterie ({heat.usable_kwh:.1f} kWh) doit couvrir le chauffe-eau "
            f"({heater_kwh:.1f} kWh) et la maison jusqu'à {PEAK_END:%H:%M}")


def _run(i: pool_load.Inputs, brain: pool_load.Decision, speed: int,
         reason: str) -> pool_load.Decision:
    return replace(brain, target_speed=speed, reason=reason, enter_v3=False,
                   leave_v3=i.pump_speed == 3 and speed != 3)


def _covered(i: pool_load.Inputs, brain: pool_load.Decision, ctx: Context,
             status: Status) -> tuple[pool_load.Decision, Status]:
    """Nothing owed: only a full battery leaves the surplus to the pump."""
    if ctx.full:
        return brain, replace(status, source=SOLAR if brain.target_speed else None)
    reason = (f"hiver : besoin du jour couvert ({status.done_min:.0f} min sur "
              f"{status.needed_min:.0f}) — le surplus va à la batterie")
    return _run(i, brain, 0, reason), status


def _on_sun(i: pool_load.Inputs, brain: pool_load.Decision, ctx: Context, wanted: int,
            status: Status) -> tuple[pool_load.Decision, Status]:
    """The surplus pays: the brain's speed, held to the need unless full."""
    status = replace(status, source=SOLAR)
    if ctx.full or brain.target_speed <= wanted:
        return brain, status
    reason = (f"hiver : brassage v{wanted} au soleil — v{brain.target_speed} "
              "seulement batterie pleine")
    return _run(i, brain, wanted, reason), status


def _owed(i: pool_load.Inputs, thr: pool_load.Thresholds, brain: pool_load.Decision,
          ctx: Context, status: Status) -> tuple[pool_load.Decision, Status]:
    stir = pool_load.winter_stir_owed(i, thr)
    wanted = STIR_SPEED if stir > 0 else 1
    if brain.target_speed >= wanted:
        return _on_sun(i, brain, ctx, wanted, status)
    refusal = _refusal(i, thr, ctx)
    if refusal is None and ctx.heat is not None:
        what = f"brassage v{wanted}" if stir > 0 else "filtration v1"
        reason = (f"hiver : {what} sur soleil + batterie ({owed_min(i, thr):.0f} min "
                  f"restantes, batterie {ctx.heat.usable_kwh:.1f} kWh)")
        return _run(i, brain, wanted, reason), replace(status, source=BATTERY)
    if _stir_only(i, thr) and not ctx.full:
        # v1 counts for nothing once filtered: the surplus goes to the battery.
        reason = (f"hiver : filtration faite, brassage v{wanted} en attente "
                  f"(batterie : {refusal}) — le surplus va à la batterie")
        return _run(i, brain, 0, reason), replace(status, waiting=refusal)
    waiting = replace(brain, reason=f"{brain.reason} · batterie : {refusal}")
    return waiting, replace(status, waiting=refusal,
                            source=SOLAR if brain.target_speed else None)


def _stir_only(i: pool_load.Inputs, thr: pool_load.Thresholds) -> bool:
    """The filtration is done: only the stir, at v2 or more, is still owed."""
    return i.filtered_today_min >= thr.winter_daily_minutes


def decide(i: pool_load.Inputs, thr: pool_load.Thresholds, brain: pool_load.Decision,
           ctx: Context | None = None) -> tuple[pool_load.Decision, Status]:
    """The brain's decision, held to the day's need when a battery stores."""
    ctx = ctx or Context()
    running = SOLAR if brain.target_speed and i.daylight else None
    if not pool_load.winter_regime(i, brain.season):
        return brain, Status(done_min=i.filtered_today_min,
                             stir_done_min=i.stirred_today_min, source=running)
    status = _account(i, thr)
    if pool_load.winter_top_up_due(i, thr) is not None:
        return brain, replace(status, source=OFF_PEAK)
    if ctx.full is None:
        return brain, replace(status, source=running)
    if owed_min(i, thr) <= 0:
        return _covered(i, brain, ctx, status)
    return _owed(i, thr, brain, ctx, status)


__all__ = [
    "BATTERY",
    "HOLIDAY",
    "OFF_PEAK",
    "SOLAR",
    "Context",
    "Status",
    "decide",
    "mean_draw_w",
    "owed_min",
]
