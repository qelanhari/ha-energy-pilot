"""Hot water by day, with the battery's help: free in the evening, done by 17:00.

Pure — no `homeassistant` import.

The heater's own brain (`loads.water_heater`) starts by day only on a
*measured* surplus that covers its whole draw. With a battery that surplus
rarely shows: 400 W for five hours is 2 kWh in the cells and never the
850 W the brain waits for. This module sits after the brain and adds what a
battery makes possible, in the owner's order — the evening's hot water
before the night's reserve:

* **Sun alone, if it is coming.** While the panels track the forecast and the
  curve shows an hour whose surplus carries the heater, soon enough to finish
  by the deadline, nothing starts: the battery stores, and the brain will
  start on the sun. A full battery has nothing to store: the brain's start is
  left as it is, and the assisted one below is not held back.
* **Sun and battery otherwise.** As soon as what the battery holds, plus what
  the sky will net over the run (the house keeps drawing; an hour in deficit
  counts against), covers the heat, the heater starts and the battery makes
  up the difference. Past its two-hour hold the cycle is kept going on the
  battery until the tank is done, the battery is down to its reserve, or the
  deadline.
* **At the best of the sun, not at its first glimmer.** A surplus that has
  just crossed the heater's draw at 11:18 (6 Dec 2026) is a cloud away from
  a deficit the battery pays. While the sky is not lagging its forecast, a
  start waits for a window in which the sun alone carries the whole run and
  still ends half an hour before the deadline: the **latest** one when the
  day's sun will fill the battery anyway (the battery stores first, the
  heater takes what would leave for the grid), the **earliest** one when it
  will not — a winter's day, where the order changes nothing to the sun
  caught but a late start ends on the battery as the sun fades (9 Dec 2026:
  planned 14:45, sun 1.65 kW from 12:30, battery at 49 % by 16:00). If the
  curve shows no such window, the one that nets the most, the battery
  making up the rest. This holds for the brain's own
  start on a measured surplus too. A full battery starts at once.
* **Short cycles on the boost.** The signal commits the Atlantic to two
  hours; its boost heats with no signal and stops within minutes of being
  cut (3 Dec 2026: 6 min). For a top-up — the middle less than 3 °C short —
  or when a signal cycle no longer fits before the deadline, the cycle runs
  on the boost alone, for a length decided once at the start (30 min per
  degree, 45 min at least), and the boost is cut once at its end or when
  the tank is done. Never toggled in between: that aborts the compressor.
  On this unit the boost runs the heat pump harder, not the element
  (28 boosts, Oct-Dec 2026: element 0 W, heat pump 800-1 150 W on average,
  1 320 W at most, against 600-700 W on the signal).
* **Not too late.** A cycle that cannot end by the deadline does not start —
  half a heat would empty the battery for a lukewarm tank. The night's
  checkpoints stay the fallback. A full battery lifts this for the brain's
  own start: that surplus would otherwise leave for the grid.

No reserve is held in the battery for the heater (no min-SoC lever): the
house drawing on it by day is the owner's first rule — no grid while the
panels produce — and energy the house took is energy it did not buy.

On a Rouge day the brain's peak-hour lock stands, and the day heat is left
to the owner (« manuel », 08/12): the sun fills the battery for the evening
peak, the tank is filled off-peak. One exception: a full battery with the
sun alone carrying the run — that surplus would otherwise leave for the
grid. A cycle already on goes on only while the evening stays covered
until 22:00 (`covers_the_peak`). An unread colour is not Rouge known:
nothing starts.

Never while a machine still has to heat: its draw is not in the sum. Nor
while the house draws well above its usual hour (an oven, 13 Dec 2026: the
curve counts the house's habits, not what it draws now). And a boost of
ours cut by someone else is the owner's answer: no other day heat that day.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from .battery import DEFAULT_CHARGE_EFF, DEFAULT_DISCHARGE_EFF
from .clim_profile import ClimDraw, draw_w
from .energy_plan import PEAK_END
from .loads import water_heater as water_load
from .solar_curve import POOL_BASELINE_W, Sky
from .tempo import is_rouge, maybe_rouge

# The owner's deadline: the evening's hot water is ready, the battery kept
# for the night.
DEADLINE = time(17)
# Electricity a cycle takes, from the middle probe's distance to its target.
# 101 cycles, Sept-Dec 2026: 1.0-2.3 kWh for 3-6 °C, 2.0-2.9 for 13-17 °C,
# 2.7-3.6 for 24-36 °C. Their upper edge, so that a start is not short.
NEED_BASE_KWH: float = 1.6
NEED_PER_C_KWH: float = 0.07
# Closer to the target than this, the heat pump has nothing to do. Was 3 °C:
# a tank at 52 °C for 54 then never got battery-assisted heat on a sunny
# afternoon (6 Dec 2026); the base cost of a cycle already prices the hold.
MIN_DELTA_C: float = 1.0
# A planned start ends this long before the deadline, is searched on this
# step, and is "now" within this slack.
PLAN_MARGIN = timedelta(minutes=30)
PLAN_STEP = timedelta(minutes=15)
PLAN_SLACK = timedelta(minutes=15)
# Short cycles on the boost. Below this distance to the target a signal
# cycle would hold two hours for a top-up. Length: boosts watched Oct-Dec
# 2026 gained 3 °C in 80-90 min, 5 °C in 60-130; shorter than 45 min they
# moved the middle probe by 0.2-0.7 °C for 0.15-0.24 kWh — not worth a
# compressor start. 45 min at the boost's draw is ~0.75 kWh.
SHORT_BELOW_C: float = 3.0
SHORT_PER_C = timedelta(minutes=30)
SHORT_MIN = timedelta(minutes=45)
# What the heat pump draws on the boost, on average over a cycle.
BOOST_DRAW_W: float = 1000.0
# Sun and battery must cover the heat by this much.
SAFETY: float = 1.1
# A cycle kept going on the battery stops when this little is left.
RESERVE_KWH: float = 0.3
# The house drawing this much above its usual hour runs something big (an
# oven cycles 0-3 kW: 13 Dec 2026): no battery-assisted start meanwhile.
UNPLANNED_W: float = 1000.0

# The panels "track the forecast" when, over the window, they gave at least
# this share of the curve and did not swing more than this around their mean.
STEADY_WINDOW = timedelta(minutes=20)
STEADY_MIN_SPAN = timedelta(minutes=10)
STEADY_MIN_RATIO: float = 0.7
STEADY_MAX_SWING: float = 0.4


@dataclass
class SunSteadiness:
    """Measured production against the curve, over the last minutes.

    Not persisted: after a restart the sun has to earn its trust again, and
    until then the sun-and-battery rule decides.
    """

    samples: deque[tuple[datetime, float, float]] = field(default_factory=deque)

    def feed(self, now: datetime, pv_w: float | None, expected_w: float | None) -> None:
        """An unread meter or curve empties the window: no trust on a gap."""
        if pv_w is None or expected_w is None:
            self.samples.clear()
            return
        self.samples.append((now, pv_w, expected_w))
        while self.samples and now - self.samples[0][0] > STEADY_WINDOW:
            self.samples.popleft()

    @property
    def ratio(self) -> float | None:
        """Production over forecast on the window; None without a forecast."""
        expected = sum(sample[2] for sample in self.samples)
        if not self.samples or expected <= 0:
            return None
        return sum(sample[1] for sample in self.samples) / expected

    @property
    def steady(self) -> bool:
        if not self.samples or self.samples[-1][0] - self.samples[0][0] < STEADY_MIN_SPAN:
            return False
        ratio = self.ratio
        if ratio is None or ratio < STEADY_MIN_RATIO:
            return False
        watts = [sample[1] for sample in self.samples]
        mean = sum(watts) / len(watts)
        return mean > 0 and (max(watts) - min(watts)) / mean <= STEADY_MAX_SWING


@dataclass(frozen=True)
class DayHeat:
    """What the battery's side tells the router about the day."""

    usable_kwh: float | None          # AC, above the floor
    full: bool                        # at its ceiling: nothing more to store
    producing: bool                   # the panels produce (held, see SunWatch)
    sun_steady: bool                  # and track the forecast
    sun_ratio: float | None = None    # production over forecast, lately
    deadline: time = DEADLINE
    # For a Rouge day: what the battery takes now (AC, ≥ 0, hidden from the
    # router's grid there), what it can hold above the floor, what a stored
    # kWh gives back, and the clim's expected draw, hour by hour; None while
    # it is unknown — never read as a clim that draws nothing.
    charging_w: float = 0.0
    capacity_kwh: float | None = None
    round_trip: float = DEFAULT_CHARGE_EFF * DEFAULT_DISCHARGE_EFF
    clim_w: ClimDraw | None = 0.0
    # The Atlantic's boost can be driven: short cycles are possible.
    boost: bool = False
    # Back from holiday today: as soon as the sun carries the cycle.
    asap: bool = False


def need_kwh(middle_c: float | None, target_c: float) -> float | None:
    """Electricity for a full cycle; None when unread or too close to bother."""
    if middle_c is None or target_c - middle_c < MIN_DELTA_C:
        return None
    return NEED_BASE_KWH + NEED_PER_C_KWH * (target_c - middle_c)


def run_time(need: float, thr: water_load.Thresholds) -> timedelta:
    """How long the cycle lasts: its energy at the heater's draw, the hold at least."""
    hours = need / (thr.heater_nominal_w / 1000)
    return max(timedelta(hours=hours), timedelta(minutes=thr.signal_min_hold_minutes))


def _deadline(now: datetime, deadline: time) -> datetime:
    return now.replace(hour=deadline.hour, minute=deadline.minute, second=0, microsecond=0)


def _scale(ctx: DayHeat) -> float:
    """The curve is never trusted above itself, and below when the sky lags."""
    return 1.0 if ctx.sun_ratio is None else min(1.0, ctx.sun_ratio)


def _net_w(sky: Sky, at: datetime, scale: float) -> float:
    """What the sky leaves once the house is served; negative in deficit."""
    return sky.pv_w(at) * scale - sky.house_w[at.hour] - POOL_BASELINE_W


def net_kwh(sky: Sky, start: datetime, end: datetime, scale: float = 1.0) -> float:
    """Sun less house over [start, end): deficits count, the battery pays them."""
    total, at = 0.0, start
    while at < end:
        stop = min(at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1), end)
        total += _net_w(sky, at, scale) * (stop - at).total_seconds() / 3600
        at = stop
    return total / 1000


def sun_alone_start(sky: Sky, now: datetime, run: timedelta, deadline: datetime,
                    thr: water_load.Thresholds, scale: float = 1.0) -> datetime | None:
    """The first hour from which the sun alone carries the whole cycle and
    still ends by the deadline; None if the curve shows none."""
    start = now.replace(minute=0, second=0, microsecond=0)
    while start + run <= deadline:
        if start + timedelta(hours=1) > now and _carries(sky, start, run, thr, scale):
            return max(start, now)
        start += timedelta(hours=1)
    return None


def _carries(sky: Sky, start: datetime, run: timedelta,
             thr: water_load.Thresholds, scale: float, draw_w: float | None = None,
             margin: float = 1.0) -> bool:
    """Every hour of the run nets the cycle's draw (the signal's unless
    given) times ``margin``; the first, its start margin too."""
    need_w = (draw_w or thr.heater_nominal_w) * margin
    if _net_w(sky, start, scale) < need_w + thr.surplus_safety_margin_w:
        return False
    at = start + timedelta(hours=1)
    while at < start + run:
        if _net_w(sky, at, scale) < need_w:
            return False
        at += timedelta(hours=1)
    return True


def _wait(reason: str) -> water_load.Decision:
    return water_load.Decision(False, False, reason, "wait")


def _tracking(ctx: DayHeat) -> bool:
    """The sky is not known to lag its forecast: the curve may be waited for."""
    return ctx.sun_ratio is None or ctx.sun_ratio >= STEADY_MIN_RATIO


# A window is waited for only if every hour nets the cycle's real draw by
# this much more: a wait bets on the forecast (9 Dec 2026: a boost cycle,
# 1 kW, was planned on hours checked against the signal's 650 W).
WAIT_MARGIN: float = 1.2

# The day's sun is counted until this hour.
SUN_END = time(19)


def fills_today(sky: Sky, now: datetime, ctx: DayHeat, heat_kwh: float,
                scale: float = 1.0) -> bool | None:
    """Whether the sun left today, less the heat, tops the battery up to
    100 %; None when the battery's room is unknown."""
    if ctx.usable_kwh is None or ctx.capacity_kwh is None:
        return None
    room = max(0.0, ctx.capacity_kwh - ctx.usable_kwh)
    spare, at = 0.0, now
    end = now.replace(hour=SUN_END.hour, minute=0, second=0, microsecond=0)
    while at < end:
        stop = min(at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1), end)
        spare += max(0.0, _net_w(sky, at, scale)) * (stop - at).total_seconds() / 3600 / 1000
        at = stop
    return spare - heat_kwh >= room


def planned_start(sky: Sky, now: datetime, run: timedelta, deadline: datetime,
                  thr: water_load.Thresholds, scale: float = 1.0, *, earliest: bool = False,
                  draw_w: float | None = None, margin: float = 1.0
                  ) -> tuple[datetime, bool] | None:
    """When to start, and whether the sun alone carries the run from there.

    A start whose every hour nets the heater's draw — the latest, or the
    ``earliest`` when the battery will not fill anyway; failing that, the one
    that nets the most (the latest of equals). None when no run ends
    ``PLAN_MARGIN`` before the deadline.
    """
    # Now, then every quarter of the clock: a start that does not drift with
    # the minute it is computed at.
    starts, at = [], now
    while at + run <= deadline - PLAN_MARGIN:
        starts.append(at)
        at = datetime.min.replace(tzinfo=at.tzinfo) + (
            (at - datetime.min.replace(tzinfo=at.tzinfo)) // PLAN_STEP + 1) * PLAN_STEP
    if not starts:
        return None
    alone = [at for at in starts if _carries(sky, at, run, thr, scale, draw_w, margin)]
    if alone:
        return (alone[0] if earliest else alone[-1]), True
    return max(starts, key=lambda at: (round(net_kwh(sky, at, at + run, scale), 2), at)), False


def sun_fills(sky: Sky, dawn: datetime, middle_c: float | None,
              thr: water_load.Thresholds, deadline: time = DEADLINE) -> bool:
    """Whether that day's sun alone fills the tank by the deadline, with the
    margin a wait asks for. Unread probe: no."""
    if middle_c is None:
        return False
    need = need_kwh(middle_c, thr.target_top_c)
    if need is None:
        return True
    plan = planned_start(sky, dawn, run_time(need, thr), _deadline(dawn, deadline), thr,
                         earliest=True, margin=WAIT_MARGIN)
    return plan is not None and plan[1]


def _too_early(i: water_load.Inputs, thr: water_load.Thresholds, ctx: DayHeat,
               sky: Sky | None, run: timedelta,
               draw_w: float | None = None, *, sun_now: bool = False
               ) -> water_load.Decision | None:
    """A wait while a better window is coming; None when now is the time."""
    if ctx.full or sky is None or not _tracking(ctx):
        return None
    scale = _scale(ctx)
    heat = ((draw_w or thr.heater_nominal_w) / 1000) * run.total_seconds() / 3600
    earliest = ctx.asap or fills_today(sky, i.now, ctx, heat, scale) is False
    plan = planned_start(sky, i.now, run, _deadline(i.now, ctx.deadline), thr, scale,
                         earliest=earliest, draw_w=draw_w, margin=WAIT_MARGIN)
    if plan is None or plan[0] - i.now <= PLAN_SLACK:
        return None
    best, alone = plan
    # The sun covers the heat now and the curve carries the cycle from here:
    # wait only for a window it surely carries. A surplus the curve does not
    # follow is a glimmer (6 Dec 2026, 11:18): the best window is waited for.
    if sun_now and not alone and _carries(sky, i.now, run, thr, _scale(ctx), draw_w):
        return None
    what = "soleil seul attendu" if alone else "meilleur du soleil attendu"
    return _wait(f"{what} vers {best:%H:%M} — la batterie stocke")


def short_run(i: water_load.Inputs, thr: water_load.Thresholds,
              ctx: DayHeat) -> timedelta | None:
    """Length of a short cycle on the boost, decided once; None when the
    boost is not ours to drive, the tank asks too little, or 45 min no longer
    fit before the deadline."""
    if not ctx.boost or i.boost_currently_on or i.tank_middle_c is None:
        return None
    delta = thr.target_top_c - i.tank_middle_c
    if delta < MIN_DELTA_C:
        return None
    run = min(max(SHORT_MIN, SHORT_PER_C * delta), _deadline(i.now, ctx.deadline) - i.now)
    return run if run >= SHORT_MIN else None


def _lever(i: water_load.Inputs, thr: water_load.Thresholds, ctx: DayHeat,
           full_run: timedelta) -> tuple[bool, timedelta] | None:
    """Short cycle on the boost, or the signal's full one; None if neither fits."""
    fits = i.now + full_run <= _deadline(i.now, ctx.deadline)
    short = short_run(i, thr, ctx)
    small = (i.tank_middle_c is not None
             and thr.target_top_c - i.tank_middle_c < SHORT_BELOW_C)
    if short is not None and (small or not fits):
        return True, short
    return (False, full_run) if fits else None


def _short(i: water_load.Inputs, run: timedelta, how: str) -> water_load.Decision:
    end = i.now + run
    return water_load.Decision(
        i.signal_currently_on, True,
        f"cycle court sur le boost jusqu'à {end:%H:%M} — {how}", "heat_solar",
        boost_until=end)


def _short_running(i: water_load.Inputs, thr: water_load.Thresholds) -> water_load.Decision:
    """Our short cycle: held to its planned end or the target, then cut once."""
    done = (i.tank_middle_c is not None and i.tank_middle_c >= thr.target_top_c
            and i.heater_power_w < thr.heater_idle_threshold_w)
    if i.boost_until is None or i.now >= i.boost_until or done:
        return water_load.Decision(i.signal_currently_on, False,
                                   "cycle court terminé — boost coupé", "wait")
    return water_load.Decision(
        i.signal_currently_on, True,
        f"cycle court sur le boost jusqu'à {i.boost_until:%H:%M}", "heat_solar",
        boost_until=i.boost_until)


def decide(i: water_load.Inputs, thr: water_load.Thresholds, brain: water_load.Decision,
           ctx: DayHeat | None, sky: Sky | None, *, reserve_w: float = 0.0
           ) -> water_load.Decision:
    """The brain's decision, with the battery taken into account by day."""
    if i.boost_until is not None and i.mode == water_load.MODE_AUTO:
        return _short_running(i, thr)
    if ctx is None or i.mode != water_load.MODE_AUTO or i.is_hc:
        return brain
    if i.boost_by_hand and not i.signal_currently_on:
        return brain  # the owner's boost heats on its own: no cycle on top (12/12)
    if i.day_heat_refused and not i.signal_currently_on and brain.action != "hard_floor":
        return _wait("boost coupé à la main — plus de chauffe de jour aujourd'hui")
    if maybe_rouge(i.tempo_color):
        if not is_rouge(i.tempo_color) or sky is None:
            return brain
        return _rouge(i, thr, brain, ctx, sky, reserve_w)
    if i.signal_currently_on:
        return _keep_going(i, thr, brain, ctx)
    if brain.signal_switch_on:
        return _sun_start(i, thr, brain, ctx, sky)
    return _assisted_start(i, thr, brain, ctx, sky, reserve_w)


def _sun_start(i: water_load.Inputs, thr: water_load.Thresholds,
               brain: water_load.Decision, ctx: DayHeat,
               sky: Sky | None = None) -> water_load.Decision:
    """The brain starts on a measured surplus: the deadline can object, and
    a better window still to come."""
    if ctx.full:
        return brain
    lever = _lever(i, thr, ctx, timedelta(minutes=thr.signal_min_hold_minutes))
    if lever is None:
        return _wait(f"surplus trop tardif pour finir avant {ctx.deadline:%H:%M} — "
                     "il va à la batterie")
    short, run = lever
    need = need_kwh(i.tank_middle_c, thr.target_top_c)
    # Planned on the whole cycle, not on the hold: it ends on the sun too.
    whole = run if short or need is None else run_time(need, thr)
    early = _too_early(i, thr, ctx, sky, whole, BOOST_DRAW_W if short else None, sun_now=True)
    if early is not None:
        return early
    return _short(i, run, "surplus mesuré") if short else brain


def _assisted_start(i: water_load.Inputs, thr: water_load.Thresholds,
                    brain: water_load.Decision, ctx: DayHeat, sky: Sky | None,
                    reserve_w: float) -> water_load.Decision:
    need = need_kwh(i.tank_middle_c, thr.target_top_c)
    if need is None or not ctx.producing or ctx.usable_kwh is None or sky is None:
        return brain
    lever = _lever(i, thr, ctx, run_time(need, thr))
    if lever is None:
        hours = run_time(need, thr).total_seconds() / 3600
        return _wait(f"plus le temps de chauffer avant {ctx.deadline:%H:%M} "
                     f"({hours:.1f} h) — heures creuses")
    if reserve_w > 0:
        return _wait("une machine doit encore chauffer — pas d'appoint batterie")
    extra = unplanned_w(i, sky)
    if extra >= UNPLANNED_W:
        return _wait(f"la maison tire {extra:.0f} W de plus que d'habitude "
                     "(four, plaques ?) — pas d'appoint batterie")
    short, run = lever
    early = _too_early(i, thr, ctx, sky, run, BOOST_DRAW_W if short else None)
    if early is not None:
        return early
    if short:
        need = BOOST_DRAW_W / 1000 * run.total_seconds() / 3600
    sun = net_kwh(sky, i.now, i.now + run, _scale(ctx))
    if ctx.usable_kwh + sun < need * SAFETY:
        return _wait(f"soleil + batterie insuffisants ({ctx.usable_kwh:.1f} {sun:+.1f} kWh "
                     f"pour {need:.1f}) — la batterie stocke")
    how = (f"soleil + batterie : {need:.1f} kWh "
           f"(batterie {ctx.usable_kwh:.1f} kWh, ciel {sun:+.1f} kWh)")
    if short:
        return _short(i, run, how)
    return water_load.Decision(True, False, f"{how}, fin vers {i.now + run:%H:%M}",
                               "heat_solar")


def unplanned_w(i: water_load.Inputs, sky: Sky) -> float:
    """What the house draws now above its usual hour, rounded; 0 unread."""
    if i.house_now_w is None:
        return 0.0
    extra = i.house_now_w - sky.house_w[i.now.hour]
    return max(0.0, round(extra / water_load.REASON_STEP_W) * water_load.REASON_STEP_W)


def _keep_going(i: water_load.Inputs, thr: water_load.Thresholds,
                brain: water_load.Decision, ctx: DayHeat) -> water_load.Decision:
    """Past the hold the brain stops a cycle that draws: with a battery, the
    draw is the battery's, and the cycle finishes on it."""
    if brain.signal_switch_on:
        return brain
    heating = i.heater_power_w >= thr.heater_idle_threshold_w
    stored = ctx.usable_kwh is not None and ctx.usable_kwh > RESERVE_KWH
    if not heating or not stored or i.now >= _deadline(i.now, ctx.deadline):
        return brain
    return water_load.Decision(
        True, i.boost_currently_on,
        f"la chauffe se termine sur la batterie ({ctx.usable_kwh:.1f} kWh, "
        f"jusqu'à {ctx.deadline:%H:%M} au plus)", "heat_solar")


# ------------------------------------------------------------------ Rouge


def lasts_the_peak(sky: Sky, now: datetime, run: timedelta, ctx: DayHeat,
                   load_w: float, held_kwh: float = 0.0) -> bool:
    """With ``load_w`` on for ``run``, does the battery last until 22:00?

    Hour by hour from what it holds, less ``held_kwh`` already promised
    elsewhere: the sky less the house and the clim, less the load while it
    runs. A surplus is stored at the round trip, up to what the battery can
    hold; a draw is taken with the safety margin. Below the floor at any
    hour is a peak hour bought: no.
    """
    if ctx.usable_kwh is None or ctx.clim_w is None:
        return False
    level, scale, at = ctx.usable_kwh - held_kwh * SAFETY, _scale(ctx), now
    if level < 0:
        return False
    end = now.replace(hour=PEAK_END.hour, minute=0, second=0, microsecond=0)
    while at < end:
        stop = min(at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1), end)
        if at < now + run:
            stop = min(stop, now + run)
        watts = _net_w(sky, at, scale) - draw_w(ctx.clim_w, at)
        if at < now + run:
            watts -= load_w
        kwh = watts * (stop - at).total_seconds() / 3600 / 1000
        level += kwh * ctx.round_trip if kwh > 0 else kwh * SAFETY
        if ctx.capacity_kwh is not None:
            level = min(level, ctx.capacity_kwh)
        if level < 0:
            return False
        at = stop
    return True


def covers_the_peak(sky: Sky, now: datetime, run: timedelta, ctx: DayHeat,
                    thr: water_load.Thresholds) -> bool:
    """With the heater on for ``run``, does the battery last until 22:00?"""
    return lasts_the_peak(sky, now, run, ctx, thr.heater_nominal_w)


def owed_kwh(i: water_load.Inputs, thr: water_load.Thresholds,
             ctx: DayHeat) -> float | None:
    """What today's day heat may still take from the battery: nothing else
    may count on it. 0 once the deadline has passed with the heater off, or
    out of automatic mode; None when the tank is unread."""
    if i.mode != water_load.MODE_AUTO:
        return 0.0
    if not i.signal_currently_on and i.now >= _deadline(i.now, ctx.deadline):
        return 0.0
    if i.tank_middle_c is None:
        return None
    return need_kwh(i.tank_middle_c, thr.target_top_c) or 0.0


def _sun_alone_now(i: water_load.Inputs, thr: water_load.Thresholds, ctx: DayHeat,
                   sky: Sky, run: timedelta) -> bool:
    """100 % solar: steady, on the curve for the whole run, and measured —
    what the meter exports plus what the battery is taking."""
    hour = i.now.replace(minute=0, second=0, microsecond=0)
    surplus = ctx.charging_w - i.grid_smooth_w
    return (ctx.sun_steady and _carries(sky, hour, run, thr, _scale(ctx))
            and surplus >= thr.heater_nominal_w + thr.surplus_safety_margin_w)


def _rouge(i: water_load.Inputs, thr: water_load.Thresholds, brain: water_load.Decision,
           ctx: DayHeat, sky: Sky, reserve_w: float) -> water_load.Decision:
    """A Rouge day: heat only if no peak hour is bought for it, now or tonight."""
    need = need_kwh(i.tank_middle_c, thr.target_top_c)
    if brain.signal_switch_on or need is None or ctx.usable_kwh is None:
        return brain
    run, deadline = run_time(need, thr), _deadline(i.now, ctx.deadline)
    if i.signal_currently_on:
        left = min(run, max(deadline - i.now, timedelta()))
        heating = i.heater_power_w >= thr.heater_idle_threshold_w
        if heating and left > timedelta() and covers_the_peak(sky, i.now, left, ctx, thr):
            return water_load.Decision(
                True, i.boost_currently_on,
                "Rouge · la chauffe se termine, la soirée reste couverte", "heat_solar")
        return brain
    if not ctx.producing:
        return brain
    if i.now + run > deadline:
        return _wait(f"Rouge · plus le temps de chauffer avant {ctx.deadline:%H:%M}")
    if reserve_w > 0:
        return _wait("Rouge · une machine doit encore chauffer")
    # 08/12, the owner: on Rouge the sun goes to the battery, for the evening;
    # a day heat is started by hand (boost). Only what it cannot hold is routed.
    if ctx.full and _sun_alone_now(i, thr, ctx, sky, run):
        return water_load.Decision(
            True, False, f"Rouge · batterie pleine, 100 % solaire, fin vers {i.now + run:%H:%M}",
            "heat_solar")
    return _wait("Rouge · chauffe de jour manuelle : le soleil remplit la batterie pour la soirée")


__all__ = [
    "covers_the_peak",
    "DEADLINE",
    "DayHeat",
    "SunSteadiness",
    "decide",
    "lasts_the_peak",
    "need_kwh",
    "planned_start",
    "short_run",
    "sun_fills",
    "net_kwh",
    "owed_kwh",
    "run_time",
    "sun_alone_start",
]
