"""The decision brain for the Smart DHWP integration.

Pure function over a snapshot of inputs + thresholds; returns a Decision
that the coordinator turns into a `switch.turn_on/off` service call on the
configured contactor entity.

Priority chain (top wins):

1. Manual mode (off / hc_only / solar_only / boost) — sovereign.
2. Tempo Rouge HP — never start a cycle (ROUTEUR lock); a 2 h hold
   already under way runs out.
3. HC window — only at three checkpoints (22:30 rescue, 01:00 main,
   03:30 last-chance). On the eve of a Rouge day, 01:00 and 03:30 fill the
   tank with boost below `rouge_eve_floor_c`: nothing refills it before
   22:00. Otherwise 22:30 fires only on a depleted tank; 01:00 on
   tank-middle below the comfort floor, or below the main floor when
   tomorrow's sun is not guaranteed, OR poor tomorrow forecast OR very cold
   outdoor; 03:30 projects the tank to HC end with the same two floors. Outside the checkpoints, never
   start a HC cycle. A start that would pass the 12 kVA subscription
   (meter + heater > `subscription_limit_w`) is held back and retried until
   `hc_defer_latest` (04:00); a cycle under way is never cut for it.
4. HP window (sunny day, not Rouge) — ON if:
     - smoothed grid surplus covers heater consumption with margin, AND
     - forecast says today's PV will comfortably cover remaining need
       (so we don't waste cheap HC on something solar will do for free).
5. Otherwise — OFF (wait).

Auto mode never starts a cycle on HP grid: a tank below the floor after
HC ends waits for solar or the next HC window (2026-10-08 incident).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta

try:                                              # pragma: no cover — import shim
    # As part of the HA custom component package.
    from ..cost import CycleAccumulator
    from ..forecast import solar_can_cover, will_likely_cover_heating_need
    from ..tempo import is_rouge, maybe_rouge
    from ..thermo import energy_to_heat_kwh
except ImportError:                                # pragma: no cover
    # Direct import in the test suite (sys.path points at this dir).
    from cost import CycleAccumulator  # type: ignore[no-redef]
    from forecast import (  # type: ignore[no-redef]
        solar_can_cover,
        will_likely_cover_heating_need,
    )
    from tempo import is_rouge, maybe_rouge  # type: ignore[no-redef]
    from thermo import energy_to_heat_kwh  # type: ignore[no-redef]

MODE_AUTO = "auto"
MODE_OFF = "off"
MODE_BOOST = "boost"
MODE_HC_ONLY = "hc_only"
MODE_SOLAR_ONLY = "solar_only"
MODES: tuple[str, ...] = (MODE_AUTO, MODE_OFF, MODE_BOOST, MODE_HC_ONLY, MODE_SOLAR_ONLY)
MANUAL_MODES: frozenset[str] = frozenset({MODE_OFF, MODE_BOOST, MODE_HC_ONLY, MODE_SOLAR_ONLY})

# Heat-pump nominal consumption in W. Used as the fallback when no
# per-install value is configured; the real draw is a `Thresholds` field
# (`heater_nominal_w`) so it can be tuned to the actual appliance. The
# Atlantic DHWP heat pump typically draws ~650 W, not the 800 W nameplate.
HEATER_NOMINAL_W: float = 800.0
# ROUTEUR: figures shown in a reason are rounded to this.
REASON_STEP_W: float = 100.0


@dataclass(frozen=True)
class Inputs:
    now: datetime
    mode: str                                 # auto / off / boost / hc_only / solar_only
    tank_top_c: float                         # current top temperature
    tank_middle_c: float | None               # current "floor" sensor (None if unavailable)
    garage_c: float
    outdoor_c: float | None
    grid_smooth_w: float                      # negative = exporting
    pv_power_w: float                         # PV production right now
    heater_power_w: float                     # actual draw (0 if off)
    tempo_color: str | None                   # "Bleu" / "Blanc" / "Rouge", None if unread
    tempo_next_color: str | None              # tomorrow
    is_hc: bool                               # in HC window right now
    forecast_today_kwh: float | None          # Forecast.Solar today total
    forecast_tomorrow_kwh: float | None       # Forecast.Solar tomorrow
    energy_needed_kwh: float                  # from thermo.energy_budget_until_morning
    cycle: CycleAccumulator                   # current cycle so far
    signal_on_at: datetime | None             # when the signal switch was turned on, or None
    signal_currently_on: bool = False         # observed contactor state
    boost_currently_on: bool = False          # observed appliance target == boost target
    boosts_today: int = 0                     # boost engagements since local midnight
    boost_by_hand: bool = False               # a boost running that the router did not start
    abundant_surplus_minutes: float = 0.0     # how long boost-level surplus has held
    # ROUTEUR: read off the hourly curve (see logic.solar_curve), net of what
    # the house draws each hour. None without a curve: the totals above decide.
    solar_usable_hold_kwh: float | None = None      # sun for the heater over a 2 h hold from now
    solar_usable_tomorrow_kwh: float | None = None  # sun for the heater tomorrow
    # ROUTEUR: end of the short boost cycle the router started, if one runs.
    boost_until: datetime | None = None
    # ROUTEUR: what the grid meter draws right now (battery charge, car,
    # clim included), and a night start held back for lack of room under
    # the subscription. None: unread, or nothing held back.
    grid_import_w: float | None = None
    hc_deferred: "Decision | None" = None
    # ROUTEUR: a night cycle someone else cut inside its 2 h hold, to restart.
    hc_rearm: "Decision | None" = None
    # ROUTEUR: away on holiday — the sun's surplus only, battery first.
    vacation: bool = False
    # ROUTEUR: back from holiday today (or tomorrow, on the eve's night): hot
    # water by then — from the night, unless the sun alone can do it.
    returning: bool = False
    return_sun_fills: bool = False
    # ROUTEUR: the battery at its ceiling; None without a battery read.
    battery_full: bool | None = None
    # ROUTEUR: the cleaner comes this morning: the tank middle she needs by
    # then, filled at the night checkpoints. None: not her morning.
    cleaning_floor_c: float | None = None
    # ROUTEUR: someone cut the router's day boost today: no other day heat.
    day_heat_refused: bool = False
    # ROUTEUR: the house's draw less every named load, over the last minutes;
    # None when it cannot be computed.
    house_now_w: float | None = None


@dataclass(frozen=True)
class Thresholds:
    # Tank-middle floor projected at HC end (03:30 checkpoint). The router
    # had lowered it to 44 °C for a 04:00-07:00 morning force-on; upstream
    # v0.7.0 removed that rule (it heated on HP grid, 2026-10-08), so 48 °C
    # returns. Below `hc_comfort_floor_c` the sky no longer matters.
    hard_floor_c: float = 48.0
    target_top_c: float = 54.0
    # Actual heat-pump draw in W when heating. Sizes the surplus start gate:
    # to START solar heating we need grid export ≥ heater_nominal_w +
    # surplus_safety_margin_w. Default mirrors HEATER_NOMINAL_W (800 W
    # nameplate); the Atlantic DHWP heat pump commonly draws ~650 W.
    heater_nominal_w: float = HEATER_NOMINAL_W
    surplus_safety_margin_w: float = 200.0
    rouge_hp_blended_cap_eur_per_kwh: float = 0.118125  # 0.75 × Rouge HC
    sunny_forecast_safety_factor: float = 1.5
    # ROUTEUR: the share of a forecast day the house swallows before any
    # surplus appears. See forecast.DEFAULT_SELF_CONSUMPTION_KWH.
    pv_self_consumption_kwh: float = 12.0
    # Once signal_switch is turned ON, the Atlantic DHWP runs for at least
    # this many minutes regardless of what we'd prefer. The decision module
    # mirrors that commitment so we don't issue futile turn_off requests.
    signal_min_hold_minutes: int = 120
    # Boost mode (55°C target instead of 54°C) is opportunistic: applied
    # when surplus has exceeded the heater's draw by this much for
    # `boost_steady_minutes`. Once a day while the middle is at most
    # `boost_max_start_c`; again only if it drops below `boost_repeat_below_c`.
    boost_extra_surplus_w: float = 1000.0
    boost_target_c: float = 55.0
    boost_steady_minutes: float = 10.0
    boost_max_start_c: float = 54.0
    boost_repeat_below_c: float = 45.0
    # HC checkpoint times (local time of day). The decision module never
    # starts a new HC cycle outside these instants; it relies on the
    # coordinator running at least once near each. ±5 min tolerance.
    hc_rescue_time: time = time(22, 30)
    hc_main_time: time = time(1, 0)
    hc_last_chance_time: time = time(3, 30)
    hc_checkpoint_tolerance_min: int = 5
    # End of the Tempo HC window; the 03:30 checkpoint projects the tank
    # middle down to this instant at `overnight_cooldown_c_per_h`.
    hc_end_time: time = time(6, 0)
    # Observed passive loss of the tank middle overnight (0.5 °C/h on
    # 2026-10-07/08; ~0.4 °C/h in summer). Errs on the pessimistic side.
    overnight_cooldown_c_per_h: float = 0.5
    # Tank-middle floors used by the 22:30 and 01:00 checkpoints.
    hc_rescue_floor_c: float = 42.0       # 22:30: only if tank is depleted
    hc_main_floor_c: float = 48.0         # 01:00: main nightly top-up
    # ROUTEUR: a second, lower floor. Above it, a night top-up is an
    # *optimisation* and must yield to a sunny tomorrow; below it, it is
    # comfort and happens whatever the weather. Measured: five nights in 150
    # days heated at off-peak rates, and four of them were followed by days
    # producing 16-22 kWh — the sun would have done it for free. Worse, a tank
    # filled to 54.5 °C at dawn cannot absorb any of that solar, which then
    # leaves as export. At ~0.4 °C/h of drift a tank at 46 °C at midnight is
    # still at ~43 °C by morning, which is plenty for a shower on 270 L.
    hc_comfort_floor_c: float = 42.0
    # ROUTEUR: eve of a Rouge day. Peak hours are locked from 06:00 to 22:00,
    # so the tank must leave HC full: 51 °C at 01:00 fell to 39 °C after the
    # morning showers on 2026-11-26, with no way to reheat until night.
    rouge_eve_floor_c: float = 53.0
    # Outdoor coldness bonus — below this we lack data, so heat as a hedge.
    hc_cold_outdoor_c: float = 5.0
    # Heater self-idle detection. The Atlantic DHWP draws ~800 W when
    # actively heating and < 20 W in standby; 100 W is a comfortable
    # threshold. Used only past the 2 h hardware floor to decide whether
    # we can safely release the contactor (mirrors the legacy YAML
    # automation `Chauffe-eau : Extinction Fin de Cycle`).
    heater_idle_threshold_w: float = 100.0
    # Asymmetric grid threshold for "continue heating" vs "start heating":
    #
    # - To START: need clear surplus (delta-aware, via _surplus_covers_heater
    #   with `surplus_safety_margin_w`).
    # - To CONTINUE: only stop if we're clearly importing. Once the heater
    #   is already drawing, the question isn't "would adding 800W cause
    #   import" but "are we currently importing significantly?" — a much
    #   more lenient check.
    #
    # +200 W mirrors the legacy `Chauffe-eau : Extinction Solaire` rule
    # (import > 200 W for 15 min → off). The legacy YAML handles the
    # *sustained* part; we just need an instantaneous threshold that
    # doesn't flap on transients.
    surplus_continue_margin_w: float = 200.0
    # Tank is "essentially full" when the middle probe is within this
    # margin of `target_top_c`. Below the appliance setpoint by less
    # than 0.5 °C means the compressor has effectively reached target
    # and any further runtime is futile (refer to `reference_dhwp_*`
    # memories — middle probe is the Atlantic's actual control target).
    tank_full_margin_c: float = 0.5
    # ROUTEUR: a two-hour hold is committed on the sun only if the curve gives
    # at least this share of it — the same "half the cycle from the sun" the
    # washer's solar start settles for when nothing better is coming.
    hold_solar_share: float = 0.5
    # ROUTEUR: with a battery not yet full, the "surplus" is mostly what it
    # was storing, and the hold's shortfall comes back out of it: the curve
    # must then carry the whole hold, with a margin (09/12: started at 14:01
    # on 1.29 kWh for a 1.3 kWh hold, the battery finished it).
    hold_solar_share_charging: float = 1.3
    # ROUTEUR: the 12 kVA subscription. A night cycle does not start when the
    # meter plus the heater would pass this (real power, 1 kVA kept for the
    # power factor and the clim's starts); it is retried until
    # hc_defer_latest, so that its 2 h still end in off-peak hours.
    subscription_limit_w: float = 11000.0
    heater_start_w: float = 1200.0
    hc_defer_latest: time = time(4, 0)


@dataclass(frozen=True)
class Decision:
    signal_switch_on: bool       # the contactor — 2h committed once turned on
    boost_mode_on: bool           # 55°C target (True) vs 54°C eco (False); responsive
    reason: str
    action: str                  # "wait" / "heat_solar" / "heat_hc" / "boost" / "hard_floor"
    # ROUTEUR: set on a short cycle run on the boost alone (see day_heat).
    boost_until: datetime | None = None
    # ROUTEUR: a night start held back by the subscription, to retry.
    deferred: "Decision | None" = None


# Legacy alias for backwards compat in callers that only check on/off:
def heater_on(d: Decision) -> bool:
    return d.signal_switch_on


def _surplus_covers_heater(i: Inputs, thr: Thresholds) -> bool:
    """Solar surplus large enough to run the heater without pulling from grid?

    The heater is either off (heater_power_w ≈ 0) or running (~heater_nominal_w).
    Either way, the check is: "if we add heater_nominal_w of load, does the
    grid stay in export with the safety margin?"

    expected_grid_after = grid_smooth + (heater_nominal_w - heater_power_w)
                       < -safety_margin
    """
    delta = thr.heater_nominal_w - i.heater_power_w
    expected = i.grid_smooth_w + delta
    return expected < -thr.surplus_safety_margin_w


def _solar_share_now(i: Inputs) -> float:
    """0..1 — fraction of *current* heater draw covered by solar.

    Used by the coordinator to attribute kWh between solar and grid in the
    cycle accumulator; not part of the decision itself.
    """
    if i.heater_power_w <= 0:
        return 1.0 if i.grid_smooth_w <= 0 else 0.0
    if i.grid_smooth_w <= 0:
        return 1.0
    covered = max(0.0, i.heater_power_w - i.grid_smooth_w)
    return max(0.0, min(1.0, covered / i.heater_power_w))


def _in_signal_hold(i: Inputs, thr: Thresholds) -> bool:
    """True iff the contactor must remain closed right now.

    The 2 h `signal_min_hold_minutes` is a MINIMUM the Atlantic DHWP
    commits to running for; it is NOT a maximum we cap at. Heating a
    fully-charged tank (top + middle) reliably takes longer than 2 h —
    the appliance's top probe hits target first, then must idle while
    convection lets the middle catch up, then resumes briefly, and so on.
    Cutting the contactor at 2 h interrupts that pattern.

    Policy:
      - First 2 h after switch-on: must stay on (mirror the hardware floor).
      - Past 2 h, HC: stay on. The legacy YAML automation
        `Chauffe-eau : Extinction Fin de Cycle` (power < 100 W for 5 min)
        owns the off-decision — that's the correct end-of-cycle signal
        since the middle probe may still be charging via convection.
      - Past 2 h, HP: stay on unless `grid_smooth_w` exceeds the
        permissive *continue* threshold (default +200 W). This is the
        legacy "Extinction Solaire" instantaneous threshold; that YAML
        owns the *sustained* (15-min) cleanup. Asymmetric on purpose:
        starting a cycle requires clear surplus; continuing one only
        needs to not be actively importing. If HC ended with the
        appliance still drawing, this still releases when we're
        actually importing — Rouge HP cap is handled in the calling
        Rouge branch before reaching here.
    """
    if not i.signal_currently_on or i.signal_on_at is None:
        return False
    elapsed_min = (i.now - i.signal_on_at).total_seconds() / 60.0
    # Hardware floor — non-negotiable.
    if elapsed_min < thr.signal_min_hold_minutes:
        return True
    # Past the hardware floor.
    if i.is_hc:
        # During HC the legacy YAML automation (power < 100 W for 5 min)
        # owns the off-decision. Stay on regardless of appliance state —
        # the middle probe may still be charging via convection even
        # while the top probe pauses.
        return True
    # HP, past 2 h. Use the permissive *continue* threshold — once the
    # heater is already running, the question isn't "would adding 800 W
    # cause import?" but "are we currently importing significantly?".
    # Releasing on the strict start-check cuts the cycle off the moment
    # grid balances near zero (2026-05-18: heater 664 W, grid −10 W →
    # strict check thought we lacked surplus, dropped the contactor,
    # even though we were almost-perfectly solar-balanced). The legacy
    # YAML `Chauffe-eau : Extinction Solaire` (import > 200 W for 15 min)
    # handles sustained-import cleanup. If HC ends while the appliance
    # is still drawing AND we're now actually importing, this still
    # releases correctly, preventing HP-priced grid burn.
    return i.grid_smooth_w < thr.surplus_continue_margin_w


def _rouge_hp_locked(i: Inputs, thr: Thresholds) -> bool:
    """ROUTEUR: on a Tempo Rouge peak hour, never *start* a cycle.

    Closing the contactor commits the appliance for two hours. One cloud in
    those two hours and we draw at 0.706 €/kWh with no way to stop — so
    "solar only" cannot be guaranteed here, and we abstain rather than bound
    the damage. The original weighed it against a blended-cost cap; the rule
    now is simply that no automatic decision spends Rouge peak.

    A cycle already under way is not affected: the hardware hold is checked
    before this, and stopping it is impossible anyway. An explicit manual
    boost is not affected either — that is the user spending their own money
    knowingly.

    ROUTEUR: an unread colour locks too — it may be Rouge, and the sensor
    once defaulting to Bleu is how peak hours were unlocked.
    """
    return maybe_rouge(i.tempo_color) and not i.is_hc and not _in_signal_hold(i, thr)


def _tank_essentially_full(i: Inputs, thr: Thresholds) -> bool:
    """Middle probe is at (or past) the appliance setpoint within margin.

    The setpoint is `boost_target_c` while boost is active on the appliance.

    When True, the appliance is effectively done: its compressor stops
    when middle reaches setpoint, and any further runtime is futile.
    Used to prevent the integration from re-engaging the contactor after
    the legacy `Chauffe-eau : Extinction Fin de Cycle` YAML correctly
    opened it on power-low (5 min < 100 W).
    """
    if i.tank_middle_c is None:
        return False
    target = thr.boost_target_c if i.boost_currently_on else thr.target_top_c
    return i.tank_middle_c >= target - thr.tank_full_margin_c


def abundant_surplus_for_boost(
    grid_smooth_w: float, heater_power_w: float, thr: Thresholds,
) -> bool:
    """Surplus exceeds heater draw by *a lot* right now.

    If the heater is already on we know its draw exactly; if not, assume
    nominal. Need grid + delta < -(margin + boost_extra). The coordinator
    times how long this holds (`Inputs.abundant_surplus_minutes`).
    """
    expected = grid_smooth_w + thr.heater_nominal_w - heater_power_w
    return expected < -(thr.surplus_safety_margin_w + thr.boost_extra_surplus_w)


def _boost_wanted(i: Inputs, thr: Thresholds) -> bool:
    """Steady abundant surplus AND the daily boost budget allows it:
    first boost of the day while middle ≤ 54 °C, a repeat only below 45 °C."""
    if i.abundant_surplus_minutes < thr.boost_steady_minutes:
        return False
    if i.tank_middle_c is None:
        return False
    if i.boosts_today == 0:
        return i.tank_middle_c <= thr.boost_max_start_c
    return i.tank_middle_c < thr.boost_repeat_below_c


def _near(now_t: time, target: time, tol_min: int) -> bool:
    """now_t within ±tol_min of target (same-day, no wrap — checkpoints are
    well-separated and never near midnight in either direction by more than
    a few minutes)."""
    n = now_t.hour * 60 + now_t.minute
    t = target.hour * 60 + target.minute
    return abs(n - t) <= tol_min


def _projected_middle_at_hc_end(i: Inputs, thr: Thresholds) -> float | None:
    """Tank middle expected at `hc_end_time` from passive cooldown alone.

    None when the middle probe is unavailable — a missing reading must not
    be treated as 0 °C (bug B2).
    """
    if i.tank_middle_c is None:
        return None
    end = datetime.combine(i.now.date(), thr.hc_end_time, tzinfo=i.now.tzinfo)
    if end < i.now:
        end += timedelta(days=1)
    hours = (end - i.now).total_seconds() / 3600.0
    return i.tank_middle_c - thr.overnight_cooldown_c_per_h * hours


def _rouge_eve_fill(i: Inputs, thr: Thresholds, mid: float,
                    checkpoint: str) -> Decision | None:
    """Eve of a Rouge day: fill the tank, with boost, below the eve floor.

    Peak hours are locked tomorrow (`_rouge_hp_locked`), so whatever the
    tank lacks at 06:00 stays missing until 22:00, sun or not.
    """
    if not is_rouge(i.tempo_next_color) or mid >= thr.rouge_eve_floor_c:
        return None
    return Decision(
        True, True,
        f"HC {checkpoint} veille de Rouge · tank_middle {mid:.1f}°C < "
        f"{thr.rouge_eve_floor_c:.0f}°C — ballon plein avant la journée rouge, "
        f"boost {thr.boost_target_c:.0f}°C",
        "heat_hc",
    )


def _cleaning_fill(i: Inputs, mid: float, checkpoint: str) -> Decision | None:
    """The cleaner's morning: hot water by her arrival, sun or not — the
    forecast's sun comes after she starts. Holidays included."""
    floor = i.cleaning_floor_c
    if floor is None or mid >= floor:
        return None
    return Decision(
        True, False,
        f"HC {checkpoint} ménage ce matin · tank_middle {mid:.1f}°C < {floor:.0f}°C",
        "heat_hc",
    )


def _return_checkpoint(i: Inputs, thr: Thresholds, mid: float) -> Decision | None:
    """The night before the return from holiday: filled below the main floor,
    unless the day's sun alone does it (`day_heat` then starts at its earliest).

    Rouge or an unread colour: that sun is locked, the night fills. A tank
    down for days starts at 22:30: from 25 °C it takes over five hours.
    """
    now_t, tol = i.now.time(), thr.hc_checkpoint_tolerance_min
    if _near(now_t, thr.hc_rescue_time, tol):
        if mid >= thr.hc_rescue_floor_c:
            return None
        at, level = "22:30", mid
    elif _near(now_t, thr.hc_main_time, tol):
        at, level = "01:00", mid
    elif _near(now_t, thr.hc_last_chance_time, tol):
        projected = _projected_middle_at_hc_end(i, thr)
        at, level = "03:30", mid if projected is None else projected
    else:
        return None
    first = _rouge_eve_fill(i, thr, mid, at) or _cleaning_fill(i, level, at)
    if first is not None:
        return first
    if level >= thr.hc_main_floor_c or (i.return_sun_fills
                                        and not maybe_rouge(i.tempo_next_color)):
        return None
    return Decision(
        True, False,
        f"HC {at} retour de vacances · tank_middle {level:.1f}°C < "
        f"{thr.hc_main_floor_c:.0f}°C et soleil insuffisant avant le retour",
        "heat_hc")


def _cleaning_checkpoint(i: Inputs, thr: Thresholds) -> Decision | None:
    """Away, the cleaner's fill alone: no Rouge eve, no comfort floor."""
    if i.tank_middle_c is None:
        return None
    now_t, tol = i.now.time(), thr.hc_checkpoint_tolerance_min
    if _near(now_t, thr.hc_main_time, tol):
        return _cleaning_fill(i, i.tank_middle_c, "01:00")
    projected = _projected_middle_at_hc_end(i, thr)
    if _near(now_t, thr.hc_last_chance_time, tol) and projected is not None:
        return _cleaning_fill(i, projected, "03:30")
    return None


def _room_for_heater(i: Inputs, thr: Thresholds) -> bool:
    """Whether the heater fits under the subscription. Unread: it does."""
    return (i.grid_import_w is None
            or i.grid_import_w + thr.heater_start_w <= thr.subscription_limit_w)


# A night start the router may restart if someone cuts it inside its hold.
NIGHT_ACTIONS = frozenset({"heat_hc", "hard_floor"})


def night_start_open(now_t: time, thr: Thresholds) -> bool:
    """From the evening to hc_defer_latest, across midnight: a night start
    there still ends its 2 h in HC."""
    return now_t >= time(12, 0) or now_t < thr.hc_defer_latest



def _hc_start(i: Inputs, thr: Thresholds) -> Decision | None:
    """The HC checkpoint's decision, or the one held back earlier tonight,
    unless the subscription has no room for it yet."""
    action = _hc_checkpoint_action(i, thr)
    if action is None and i.hc_deferred is not None and night_start_open(i.now.time(), thr):
        action = i.hc_deferred
    if action is None:
        action = _hc_restart(i, thr)
    if (action is None or not action.signal_switch_on or i.signal_currently_on
            or _room_for_heater(i, thr)):
        return action
    return Decision(
        False, False,
        f"abonnement : réseau {i.grid_import_w:.0f} W + chauffe-eau "
        f"{thr.heater_start_w:.0f} W > {thr.subscription_limit_w:.0f} W — départ reporté "
        f"(au plus tard {thr.hc_defer_latest:%H:%M})",
        "wait", deferred=action)


def _hc_restart(i: Inputs, thr: Thresholds) -> Decision | None:
    """A night cycle cut before its 2 h hold, restarted while it can still
    end in HC (08/12: a lone 9 W reading made the end-of-cycle automation cut
    the veille-de-Rouge cycle after 40 min, and nothing restarted it)."""
    rearm = i.hc_rearm
    if (rearm is None or not night_start_open(i.now.time(), thr)
            or _tank_essentially_full(i, thr)):
        return None
    return replace(rearm, reason=f"relance · chauffe coupée avant 2 h · {rearm.reason}")


def _hc_checkpoint_action(i: Inputs, thr: Thresholds) -> Decision | None:
    """Return a heating Decision iff the current time matches one of the
    three HC checkpoints AND its condition is met. Otherwise None."""
    now_t = i.now.time()
    if i.tank_middle_c is not None:
        mid = i.tank_middle_c
    else:
        # Probe unavailable: let the top-based budget decide.
        mid = 0.0 if i.energy_needed_kwh > 0 else float("inf")
    # The 01:00 hedges below need a positive budget; the floor checks don't —
    # the budget comes from the top probe, which stays at target while the
    # middle cools below the floor (2026-10-08: budget 0, middle 47.9 °C).
    if i.returning:
        return _return_checkpoint(i, thr, mid)
    outdoor_cold = (
        i.energy_needed_kwh > 0
        and i.outdoor_c is not None
        and i.outdoor_c < thr.hc_cold_outdoor_c
    )
    # ROUTEUR: two different questions, two different tests, and mixing them
    # made the heater run *more* at night — the opposite of the intent.
    #
    # "Is tomorrow bad enough to preheat?" is the original one, unchanged: it
    # decides whether to spend cheap off-peak hours on a tank that is already
    # warm. Feeding it the stricter surplus model turned every ordinary
    # 13-16 kWh day into a "poor" one and heated a 50 °C tank at 01:00.
    forecast_poor = will_likely_cover_heating_need(
        i.forecast_tomorrow_kwh,
        i.energy_needed_kwh,
        thr.sunny_forecast_safety_factor,
    ) is False
    # "Can tomorrow's sun be trusted to refill a tank we chose not to?" is the
    # new one, and it is the only place the surplus model belongs.
    # The top-based budget reads 0 while the middle cools (2026-10-08), which
    # would call any day "enough": refilling the middle is the real need.
    sun_need_kwh = i.energy_needed_kwh
    if sun_need_kwh <= 0 and i.tank_middle_c is not None:
        sun_need_kwh = energy_to_heat_kwh(i.tank_middle_c, thr.target_top_c)
    if i.solar_usable_tomorrow_kwh is not None:
        # ROUTEUR: the curve, hour by hour, already net of the house: only the
        # hours whose surplus can carry the heater count.
        tomorrow_will_cover = (i.solar_usable_tomorrow_kwh
                               >= thr.sunny_forecast_safety_factor * sun_need_kwh)
    else:
        tomorrow_will_cover = solar_can_cover(
            i.forecast_tomorrow_kwh,
            sun_need_kwh,
            thr.pv_self_consumption_kwh,
            thr.sunny_forecast_safety_factor,
        )
    # ROUTEUR: can tomorrow's sun be relied on to do this for free? Not when
    # the forecast is poor or unknown. A Rouge tomorrow, where the sun is
    # there but unusable, is handled first by `_rouge_eve_fill`.
    solar_can_wait = tomorrow_will_cover is True

    if _near(now_t, thr.hc_rescue_time, thr.hc_checkpoint_tolerance_min):
        if mid < thr.hc_rescue_floor_c:
            return Decision(
                True, False,
                f"HC 22:30 rescue · tank_middle {mid:.1f}°C < "
                f"{thr.hc_rescue_floor_c:.0f}°C — depleted",
                "heat_hc",
            )
        return None

    if _near(now_t, thr.hc_main_time, thr.hc_checkpoint_tolerance_min):
        # ROUTEUR: the eve of a Rouge day first: it fills with boost, which
        # the comfort floor does not.
        rouge_eve = _rouge_eve_fill(i, thr, mid, "01:00")
        if rouge_eve is not None:
            return rouge_eve
        cleaning = _cleaning_fill(i, mid, "01:00")
        if cleaning is not None:
            return cleaning
        # ROUTEUR: comfort next — below this floor the weather is irrelevant.
        if mid < thr.hc_comfort_floor_c:
            return Decision(
                True, False,
                f"HC 01:00 · tank_middle {mid:.1f}°C < "
                f"{thr.hc_comfort_floor_c:.0f}°C — plancher de confort",
                "heat_hc",
            )
        # ROUTEUR: above it, a top-up is an optimisation and gives way to a
        # sunny tomorrow. The original tested this floor alone, before ever
        # consulting the forecast — which is what heated the tank on four
        # nights followed by 16-22 kWh days.
        if mid < thr.hc_main_floor_c and not solar_can_wait:
            return Decision(
                True, False,
                f"HC 01:00 main · tank_middle {mid:.1f}°C < "
                f"{thr.hc_main_floor_c:.0f}°C et prévision solaire "
                "insuffisante ou inconnue",
                "heat_hc",
            )
        if forecast_poor:
            return Decision(
                True, False,
                f"HC 01:00 main · tomorrow's PV "
                f"({i.forecast_tomorrow_kwh:.1f} kWh) won't cover need "
                f"({i.energy_needed_kwh:.2f} kWh × safety) — preheat",
                "heat_hc",
            )
        if outdoor_cold:
            return Decision(
                True, False,
                f"HC 01:00 main · outdoor {i.outdoor_c:.1f}°C "
                f"< {thr.hc_cold_outdoor_c:.0f}°C winter hedge",
                "heat_hc",
            )
        return None

    if _near(now_t, thr.hc_last_chance_time, thr.hc_checkpoint_tolerance_min):
        # Last start whose 2 h hold still ends inside HC. Anything the
        # tank lacks at 06:00 must be fixed now: auto never heats on HP.
        # ROUTEUR: comfort unconditional, the higher floor only when the sun
        # cannot be relied on to refill the tank tomorrow.
        projected = _projected_middle_at_hc_end(i, thr)
        if projected is None:
            return None
        at = f"{mid:.1f}°C → {projected:.1f}°C at {thr.hc_end_time:%H:%M}"
        # ROUTEUR: veille de Rouge before comfort, for its boost (08/12: the
        # 03:30 restart went without it, 48.5 °C at dawn).
        rouge_eve = _rouge_eve_fill(i, thr, mid, "03:30")
        if rouge_eve is not None:
            return rouge_eve
        cleaning = _cleaning_fill(i, projected, "03:30")
        if cleaning is not None:
            return cleaning
        if projected < thr.hc_comfort_floor_c:
            return Decision(
                True, False,
                f"HC 03:30 · tank_middle {at} < "
                f"{thr.hc_comfort_floor_c:.0f}°C — plancher de confort",
                "hard_floor",
            )
        if projected < thr.hard_floor_c and not solar_can_wait:
            return Decision(
                True, False,
                f"HC 03:30 last chance · tank_middle {at} < "
                f"{thr.hard_floor_c:.0f}°C et solaire non garanti",
                "hard_floor",
            )
        return None

    return None


def decide(i: Inputs, thr: Thresholds) -> Decision:
    """Public entrypoint. Wraps `_decide_impl` with a *boost freeze*:

    The Atlantic DHWP receives target-temperature changes via Cozytouch
    each time the integration calls `water_heater.set_temperature`.
    Toggling boost mid-cycle thrashes the appliance's setpoint (54↔55,
    or 50↔54.5 depending on user config) and observably causes the
    compressor to stop short of the middle-probe target (see
    2026-05-13 incident: 6 setpoint changes in 7 min → compressor
    stopped at middle 50.1 °C, well below the 54.5 °C target).

    Rule: while the signal switch is currently on, boost is whatever
    it currently is — never recomputed. Boost is only freshly decided
    at the transition signal off→on (i.e., when this function is called
    with `signal_currently_on=False` and decides `signal_switch_on=True`).
    """
    d = _decide_impl(i, thr)
    # ROUTEUR: a boost asked for by hand is sovereign, cycle or not.
    if (i.mode != MODE_BOOST and i.signal_currently_on and d.signal_switch_on
            and d.boost_mode_on != i.boost_currently_on):
        # Cycle in progress — freeze boost at its current value.
        return Decision(
            signal_switch_on=d.signal_switch_on,
            boost_mode_on=i.boost_currently_on,
            reason=f"{d.reason} · boost frozen for cycle (current={i.boost_currently_on})",
            action=d.action,
        )
    return d


def _vacation(i: Inputs, thr: Thresholds) -> Decision:
    """Away: the sun's surplus only, as `solar_only` — save the cleaner's
    morning, filled at night like any other."""
    if i.is_hc and not i.signal_currently_on:
        cleaning = _cleaning_checkpoint(i, thr)
        if cleaning is not None and _room_for_heater(i, thr):
            return cleaning
    d = _decide_impl(replace(i, mode=MODE_SOLAR_ONLY, vacation=False), thr)
    return replace(d, reason=d.reason.replace("manual=solar_only", "vacances · surplus seulement"))


def _decide_impl(i: Inputs, thr: Thresholds) -> Decision:
    # 1. Manual: off and boost are sovereign user overrides.
    if i.mode == MODE_OFF:
        return Decision(False, False, "manual=off", "wait")
    if i.mode == MODE_BOOST:
        # ROUTEUR: the Atlantic's boost heats on its own; the off-peak signal
        # is left as it is rather than closed for two hours on the grid.
        return Decision(i.signal_currently_on, True,
                        "manual=boost · boost seul, signal inchangé", "boost")
    # ROUTEUR: a boost started by hand (switch, app, button) heats on its own
    # by day: shown as such, and no solar cycle is stacked on it (12/12).
    # Off-peak checkpoints still run: the boost may end before the night.
    if i.boost_by_hand and not i.signal_currently_on and not i.is_hc:
        return Decision(False, True,
                        "boost manuel en cours · l'Atlantic chauffe seul, "
                        "le routeur n'y touche pas", "boost")

    # 1b. Universal "tank is essentially full + appliance has self-stopped"
    # gate. The appliance's middle probe is at (or past) target and it
    # has dropped below the heating power threshold (the legacy
    # `Chauffe-eau : Extinction Fin de Cycle` YAML's exact criterion).
    # There's nothing useful to do: keep the contactor open. Without
    # this gate, the integration re-engages 6 s after the legacy YAML
    # correctly turned it off (observed 2026-05-18 13:33:11) — fighting
    # the YAML and keeping a closed contactor in front of an idle
    # appliance for hours.
    # A wanted boost bypasses it: a 54 °C tank is "full" but can go to 55 °C.
    if (
        _tank_essentially_full(i, thr)
        and i.heater_power_w < thr.heater_idle_threshold_w
        and not _boost_wanted(i, thr)
    ):
        return Decision(
            False, False,
            f"tank middle {i.tank_middle_c:.1f}°C at target + appliance idle "
            f"({i.heater_power_w:.0f} W) — nothing to do",
            "wait",
        )


    # Rouge peak — above every remaining automatic branch.
    if _rouge_hp_locked(i, thr):
        # ROUTEUR: an unread colour is not announced as Rouge (seen for a
        # moment after every restart, on Bleu days too).
        why = ("Rouge HP" if is_rouge(i.tempo_color)
               else "couleur Tempo inconnue, traitée comme Rouge")
        return Decision(False, False, f"{why} · aucune charge pilotée sur le réseau", "wait")

    if i.mode == MODE_HC_ONLY:
        on = i.is_hc and i.energy_needed_kwh > 0
        # Honour 2h hold even in manual HC-only mode.
        if not on and _in_signal_hold(i, thr):
            return Decision(
                True, False, "manual=hc_only · honouring 2h signal hold", "heat_hc"
            )
        return Decision(
            on, False,
            "manual=hc_only · HC window + need" if on
            else "manual=hc_only · waiting for HC or full",
            "heat_hc" if on else "wait",
        )
    if i.mode == MODE_AUTO and i.vacation:
        return _vacation(i, thr)
    if i.mode == MODE_SOLAR_ONLY:
        has_surplus = _surplus_covers_heater(i, thr)
        # If we're holding the contactor due to the 2h commit, stay on but
        # let boost reflect current surplus.
        if _in_signal_hold(i, thr):
            return Decision(
                True,
                _boost_wanted(i, thr),
                "manual=solar_only · 2h signal hold",
                "heat_solar",
            )
        if has_surplus:
            return Decision(
                True,
                _boost_wanted(i, thr),
                "manual=solar_only · surplus covers heater",
                "heat_solar",
            )
        return Decision(False, False, "manual=solar_only · insufficient surplus", "wait")

    # If we're inside the 2h signal hold, we cannot turn off — but boost is
    # still freely toggleable. Pick the best surplus-aware action.
    if _in_signal_hold(i, thr):
        boost = _boost_wanted(i, thr)
        elapsed = (i.now - i.signal_on_at).total_seconds() / 60.0  # type: ignore[union-attr]
        # Pick an action label that doesn't lie about the heater being on:
        #   - solar if we have surplus to boost on,
        #   - heat_hc if we're in the HC window,
        #   - otherwise hold_signal (heater is running on grid HP because
        #     we committed earlier; this is rare but explicit).
        if boost:
            action = "heat_solar"
        elif i.is_hc:
            action = "heat_hc"
        else:
            action = "hold_signal"
        return Decision(
            True, boost,
            f"signal 2h hold (started {elapsed:.0f} min ago)",
            action,
        )

    # 3. ROUTEUR: the Rouge HP branch used to live here, allowing solar heating
    # while a worst-case blended-cost cap held. It is now a lock placed above,
    # so nothing reaches this point on a Rouge peak hour.

    # 3. HC window — three time-gated checkpoints, never else.
    #
    # Empirical cooldown rate (10 days, 267 quiet 3 h windows): ≈0.4 °C/h
    # almost flat across outdoor 9–38 °C. So a single middle-tank floor of
    # 48 °C buys ~6 °C of margin over 6 h overnight loss, which is enough
    # for morning comfort. Outdoor temp gets a tiny safety bonus below 5 °C
    # (deep winter, where we have no calibration data and want a hedge).
    #
    # Rationale for time gating: starting a 2 h HC cycle right at 22:00
    # finishes at 00:00 and leaves the tank to passively lose ~2.5 °C
    # before morning use. Pushing the main checkpoint to 01:00 puts the
    # cycle end at 03:00 — minimal cooldown before 06:00.
    if i.is_hc:
        action = _hc_start(i, thr)
        if action is not None:
            return action
        if i.energy_needed_kwh > 0:
            return Decision(
                False, False,
                "HC window · no checkpoint matched — let solar do it tomorrow",
                "wait",
            )
        return Decision(False, False, "HC window · tank already full", "wait")

    # 4. HP window, not Rouge. Solar-only candidate.
    if _surplus_covers_heater(i, thr):
        # ROUTEUR: deliberately still the original test here, not the
        # surplus-aware one. This branch decides whether to use surplus that
        # is *already measured*; the forecast only guards against committing
        # two hours into a collapsing day. Tightening it would push heating
        # back into the night, which is the very thing being fixed. The
        # surplus model belongs to the night checkpoints, where the whole
        # decision is a bet on tomorrow.
        if i.solar_usable_hold_kwh is not None:
            # ROUTEUR: the curve says whether the next two hours hold, rather
            # than whether the whole day's total covers the need.
            hold_kwh = thr.heater_nominal_w * thr.signal_min_hold_minutes / 60 / 1000
            share = (thr.hold_solar_share_charging if i.battery_full is False
                     else thr.hold_solar_share)
            forecast_says_cover = i.solar_usable_hold_kwh >= share * hold_kwh
        else:
            forecast_says_cover = will_likely_cover_heating_need(
                i.forecast_today_kwh,
                i.energy_needed_kwh,
                thr.sunny_forecast_safety_factor,
            )
        if forecast_says_cover is False and i.energy_needed_kwh > 0:
            # Surplus is here now but forecast says it won't last. Don't
            # commit the 2h contactor cycle — wait for HC tonight.
            return Decision(
                False, False,
                "HP · surplus exists but forecast too low — wait for HC",
                "wait",
            )
        boost = _boost_wanted(i, thr)
        return Decision(
            True, boost,
            "HP · solar surplus covers heater"
            + (f" · boost {thr.boost_target_c:.0f}°C (#{i.boosts_today + 1} today)" if boost else ""),
            "heat_solar",
        )

    wanted_w = thr.heater_nominal_w + thr.surplus_safety_margin_w
    # Rounded: a reason that moves with every watt is a recorder row a tick.
    surplus_w = round(max(0.0, -i.grid_smooth_w) / REASON_STEP_W) * REASON_STEP_W
    return Decision(False, False,
                    f"HP · surplus ~{surplus_w:.0f} W < {wanted_w:.0f} W — wait",
                    "wait")
