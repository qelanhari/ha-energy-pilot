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
* **Not too late.** A cycle that cannot end by the deadline does not start —
  half a heat would empty the battery for a lukewarm tank. The night's
  checkpoints stay the fallback. A full battery lifts this for the brain's
  own start: that surplus would otherwise leave for the grid.

No reserve is held in the battery for the heater (no min-SoC lever): the
house drawing on it by day is the owner's first rule — no grid while the
panels produce — and energy the house took is energy it did not buy.

Never on a Rouge or unread day: the brain's peak-hour lock stands, a stored
kWh is worth four times a heated one there. Never while a machine still has
to heat: its draw is not in the sum.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from .loads import water_heater as water_load
from .solar_curve import POOL_BASELINE_W, Sky
from .tempo import maybe_rouge

# The owner's deadline: the evening's hot water is ready, the battery kept
# for the night.
DEADLINE = time(17)
# Electricity a cycle takes, from the middle probe's distance to its target.
# 101 cycles, Sept-Dec 2026: 1.0-2.3 kWh for 3-6 °C, 2.0-2.9 for 13-17 °C,
# 2.7-3.6 for 24-36 °C. Their upper edge, so that a start is not short.
NEED_BASE_KWH: float = 1.6
NEED_PER_C_KWH: float = 0.07
# Closer to the target than this, there is no cycle worth a two-hour hold.
MIN_DELTA_C: float = 3.0
# Sun and battery must cover the heat by this much.
SAFETY: float = 1.1
# A cycle kept going on the battery stops when this little is left.
RESERVE_KWH: float = 0.3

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
             thr: water_load.Thresholds, scale: float) -> bool:
    """Every hour of the run nets the heater's draw; the first, its start margin."""
    if _net_w(sky, start, scale) < thr.heater_nominal_w + thr.surplus_safety_margin_w:
        return False
    at = start + timedelta(hours=1)
    while at < start + run:
        if _net_w(sky, at, scale) < thr.heater_nominal_w:
            return False
        at += timedelta(hours=1)
    return True


def _wait(reason: str) -> water_load.Decision:
    return water_load.Decision(False, False, reason, "wait")


def decide(i: water_load.Inputs, thr: water_load.Thresholds, brain: water_load.Decision,
           ctx: DayHeat | None, sky: Sky | None, *, reserve_w: float = 0.0
           ) -> water_load.Decision:
    """The brain's decision, with the battery taken into account by day."""
    if ctx is None or i.mode != water_load.MODE_AUTO or i.is_hc:
        return brain
    if maybe_rouge(i.tempo_color):
        return brain
    if i.signal_currently_on:
        return _keep_going(i, thr, brain, ctx)
    if brain.signal_switch_on:
        return _sun_start(i, thr, brain, ctx)
    return _assisted_start(i, thr, brain, ctx, sky, reserve_w)


def _sun_start(i: water_load.Inputs, thr: water_load.Thresholds,
               brain: water_load.Decision, ctx: DayHeat) -> water_load.Decision:
    """The brain starts on a measured surplus: only the deadline can object."""
    hold = timedelta(minutes=thr.signal_min_hold_minutes)
    if ctx.full or i.now + hold <= _deadline(i.now, ctx.deadline):
        return brain
    return _wait(f"surplus trop tardif pour finir avant {ctx.deadline:%H:%M} — "
                 "il va à la batterie")


def _assisted_start(i: water_load.Inputs, thr: water_load.Thresholds,
                    brain: water_load.Decision, ctx: DayHeat, sky: Sky | None,
                    reserve_w: float) -> water_load.Decision:
    need = need_kwh(i.tank_middle_c, thr.target_top_c)
    if need is None or not ctx.producing or ctx.usable_kwh is None or sky is None:
        return brain
    run, deadline = run_time(need, thr), _deadline(i.now, ctx.deadline)
    if i.now + run > deadline:
        return _wait(f"plus le temps de chauffer avant {ctx.deadline:%H:%M} "
                     f"({run.total_seconds() / 3600:.1f} h) — heures creuses")
    if reserve_w > 0:
        return _wait("une machine doit encore chauffer — pas d'appoint batterie")
    scale = _scale(ctx)
    if ctx.sun_steady and not ctx.full:
        alone = sun_alone_start(sky, i.now, run, deadline, thr, scale)
        if alone is not None:
            return _wait(f"soleil seul attendu vers {alone:%H:%M} — la batterie stocke")
    sun = net_kwh(sky, i.now, i.now + run, scale)
    if ctx.usable_kwh + sun < need * SAFETY:
        return _wait(f"soleil + batterie insuffisants ({ctx.usable_kwh:.1f} {sun:+.1f} kWh "
                     f"pour {need:.1f}) — la batterie stocke")
    return water_load.Decision(
        True, False,
        f"soleil + batterie : {need:.1f} kWh, fin vers {i.now + run:%H:%M} "
        f"(batterie {ctx.usable_kwh:.1f} kWh, ciel {sun:+.1f} kWh)", "heat_solar")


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


__all__ = [
    "DEADLINE",
    "DayHeat",
    "SunSteadiness",
    "decide",
    "need_kwh",
    "net_kwh",
    "run_time",
    "sun_alone_start",
]
