"""What the router must remember between ticks, and the small clocks it runs.

The two brains under :mod:`loads` are pure functions of a snapshot. Around
them, the integrations they came from kept state: a smoothed grid, the start
of the contactor's two-hour hold, the pump's v3 session, the learned daily
hot-water usage. This module holds that state and the arithmetic on it, so the
Home Assistant side only reads entities and calls services.

Pure module: no Home Assistant import, no I/O.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from .cost import CycleAccumulator, accumulate
from .fingerprints import Fingerprint
from .loads import pool as pool_load
from .loads import water_heater as water_load
from .pattern import PatternState, update_pattern
from .solar_curve import SkyMemory, memory_as_dict, memory_from_dict

# Grid EMA time constant, in seconds. `pool_pump` used alpha 0.2 per 30 s,
# i.e. tau = −30/ln(0.8) ≈ 134 s; the replay settled on the same 2.2 min.
GRID_TAU_S: float = 132.0
# The meter without the battery is only believed once fed this long without a
# gap: until then it is one reading, and one reading starts nothing.
BARE_WARM_UP_S: float = 2 * GRID_TAU_S
# Changes of the contactor faster than this are refused (dhwp_smart default).
CONTACTOR_DWELL_S: float = 60.0
# Speed changes of the pump faster than this are refused (pool_pump default).
PUMP_DWELL_S: float = 300.0
# A mean draw is only trusted once a few whole cycles have been watched.
MIN_CYCLES_FOR_DRAW: int = 3


def smooth(previous: float | None, reading: float, elapsed_s: float,
           tau_s: float = GRID_TAU_S) -> float:
    """Time-based EMA: the same smoothing however chatty the meter is."""
    if previous is None:
        return reading
    elapsed_s = min(max(elapsed_s, 0.0), 10 * tau_s)
    weight = 1.0 - math.exp(-elapsed_s / tau_s)
    return previous + weight * (reading - previous)


def dwell_elapsed(last_change: datetime | None, now: datetime,
                  dwell_s: float) -> bool:
    """True once enough time has passed since the last change."""
    return last_change is None or (now - last_change).total_seconds() >= dwell_s


def mean_draw_w(fingerprint: Fingerprint | None) -> float | None:
    """Average draw over a whole cycle: median energy over median duration."""
    if fingerprint is None or fingerprint.samples < MIN_CYCLES_FOR_DRAW:
        return None
    if not fingerprint.energies or not fingerprint.durations:
        return None
    energy = sorted(fingerprint.energies)[len(fingerprint.energies) // 2]
    minutes = sorted(fingerprint.durations)[len(fingerprint.durations) // 2]
    return energy * 60.0 / minutes if minutes > 0 else None


def solar_share(grid_w: float, heater_w: float) -> float:
    """Fraction of the heater's draw covered by the sun right now."""
    if heater_w <= 0:
        return 0.0
    if grid_w <= 0:
        return 1.0
    return max(0.0, min(1.0, (heater_w - grid_w) / heater_w))


@dataclass
class WaterMemory:
    """The water heater's side: the contactor hold, the cycle, the habits."""

    mode: str = water_load.MODE_AUTO
    pattern: PatternState = field(default_factory=PatternState)
    cycle: CycleAccumulator = field(default_factory=CycleAccumulator)
    signal_on_at: datetime | None = None
    last_switch_change_at: datetime | None = None
    switch_was_on: bool = False
    boost_requested: bool = False
    # Our boost, read back on at least once: off after that, someone cut it.
    boost_seen_on: bool = False
    # When we last turned our boost on: not cut again right after (13/12).
    boost_set_at: datetime | None = None
    # The day someone cut our boost: no other day heat that day (13/12).
    refused_on: date | None = None
    # End of the short boost cycle under way, decided once at its start.
    boost_until: datetime | None = None
    # A night start held back by the subscription; the night decision behind
    # the contactor now closed, and one cut by someone else inside its hold,
    # to restart. Persisted, for the night only (``NIGHT_KEPT``): a restart
    # at 03:00 must not forget a deferred or cut cycle.
    hc_deferred: water_load.Decision | None = None
    hc_cycle: water_load.Decision | None = None
    hc_rearm: water_load.Decision | None = None
    boosts_today: int = 0
    abundant_since: datetime | None = None
    last_meter_wh: float | None = None
    day: date | None = None
    day_kwh: float = 0.0
    outdoor_sum: float = 0.0
    outdoor_count: int = 0

    def roll_day(self, today: date) -> None:
        """Fold yesterday's usage into the weekday pattern, once per day."""
        if self.day is not None and self.day != today:
            outdoor = (self.outdoor_sum / self.outdoor_count
                       if self.outdoor_count else 15.0)
            self.pattern = update_pattern(
                self.pattern, weekday=self.day.weekday(),
                observed_kwh=self.day_kwh, outdoor_avg_c=outdoor)
            self.day_kwh = 0.0
            self.outdoor_sum, self.outdoor_count = 0.0, 0
            self.boosts_today = 0
        self.day = today

    def meter(self, meter_wh: float | None, grid_w: float, heater_w: float,
              tempo: str | None, is_hc: bool) -> None:
        """Book what the heater drew since the last reading, by source."""
        if (meter_wh is not None and self.last_meter_wh is not None
                and heater_w > 0):
            kwh = max(0.0, meter_wh - self.last_meter_wh) / 1000.0
            if kwh > 0:
                self.cycle = accumulate(self.cycle, kwh,
                                        solar_share(grid_w, heater_w), tempo, is_hc)
                self.day_kwh += kwh
        self.last_meter_wh = meter_wh

    def abundant_minutes(self, now: datetime, abundant: bool) -> float:
        """How long the boost-level surplus has held without a break."""
        if not abundant:
            self.abundant_since = None
            return 0.0
        if self.abundant_since is None:
            self.abundant_since = now
        return (now - self.abundant_since).total_seconds() / 60.0

    def boost_observed(self, today: date, value: float | None) -> bool:
        """Follow our boost as read back; True when someone else just cut it.

        13 Dec 2026: cut three times by hand during a short cycle, it was set
        again within seconds each time. A cut is the owner's answer: the
        cycle is dropped, and no day heat starts again that day.
        """
        if not self.boost_requested or value is None:
            return False
        if value > 0.5:
            self.boost_seen_on = True
            return False
        if not self.boost_seen_on:
            return False  # not read back on yet: our own write in flight
        self.boost_requested = self.boost_seen_on = False
        self.boost_until = None
        self.refused_on = today
        return True

    def contactor_observed(self, now: datetime, on: bool, hold_min: float) -> None:
        """A change we did not make: a night cycle cut inside its hold is
        marked for restart."""
        if (not on and self.hc_cycle is not None and self.signal_on_at is not None
                and now - self.signal_on_at < timedelta(minutes=hold_min)):
            self.hc_rearm = self.hc_cycle
        self.contactor_changed(now, on)

    def contactor_changed(self, now: datetime, on: bool) -> None:
        """A cycle starts on the rising edge: a fresh tally, a fresh hold."""
        if on and not self.switch_was_on:
            self.cycle = CycleAccumulator()
            self.signal_on_at = now
            self.hc_rearm = None
        elif not on:
            self.hc_cycle = None
            # The boost we set is kept track of until we cancel it ourselves:
            # it would otherwise outlive the cycle and heat on the grid.
            self.signal_on_at = None
        self.last_switch_change_at = now
        self.switch_was_on = on


@dataclass
class PoolMemory:
    """The pump's side: its v3 session, its season, its last step."""

    mode: str = pool_load.MODE_AUTO
    v3_started_at: datetime | None = None
    v3_last_ended_at: datetime | None = None
    last_speed_change_at: datetime | None = None
    season: str | None = None
    # One-shot: a v3 skim asked for by hand, cooldown waived.
    skim_requested: bool = False
    # Filtration since the filtration day began at 06:00, local time.
    filtration_day: date | None = None
    filtered_min: float = 0.0
    # Of which at v2 or v3: the winter stir.
    stirred_min: float = 0.0
    filtered_at: datetime | None = None
    was_running: bool = False
    was_stirring: bool = False

    def count_filtration(self, local: datetime, running: bool,
                         day_starts: int = 6, stirring: bool = False) -> float:
        """Count the minutes since the last tick if the pump was running then.

        A reading holds until the next one: the interval belongs to the state
        seen at its start. Resets when the filtration day begins, at 06:00.
        ``stirring`` (v2 or v3) is counted apart as well, in ``stirred_min``.
        """
        day = (local - timedelta(hours=day_starts)).date()
        if day != self.filtration_day:
            self.filtration_day, self.filtered_min, self.stirred_min = day, 0.0, 0.0
        elif self.was_running and self.filtered_at is not None:
            elapsed = min(max((local - self.filtered_at).total_seconds() / 60, 0.0), 10.0)
            self.filtered_min += elapsed
            if self.was_stirring:
                self.stirred_min += elapsed
        self.filtered_at, self.was_running = local, running
        self.was_stirring = running and stirring
        return self.filtered_min

    def speed_changed(self, now: datetime, decision: pool_load.Decision) -> None:
        if decision.enter_v3:
            self.v3_started_at = now
        if decision.leave_v3:
            self.v3_last_ended_at = now
            self.v3_started_at = None
        self.last_speed_change_at = now


@dataclass
class RouterMemory:
    """Everything that survives a restart. Off by default: watch first."""

    piloting: bool = False
    grid_smooth_w: float | None = None
    grid_at: datetime | None = None
    water: WaterMemory = field(default_factory=WaterMemory)
    pool: PoolMemory = field(default_factory=PoolMemory)
    # The forecast's learned bias and the house's hourly draw.
    sky: SkyMemory = field(default_factory=SkyMemory)
    # The panels, smoothed like the grid. Not persisted: minutes old at most.
    pv_smooth_w: float | None = None
    pv_at: datetime | None = None
    # The meter without the battery, whoever comes first, smoothed like the
    # grid: what the pump is judged on while a holiday serves the battery
    # first. `bare_since`: fed without a gap from then on.
    bare_smooth_w: float | None = None
    bare_at: datetime | None = None
    bare_since: datetime | None = None

    def feed_pv(self, now: datetime, pv_w: float | None) -> None:
        """A missing reading forgets the level rather than holding a stale one."""
        if pv_w is None:
            self.pv_smooth_w = self.pv_at = None
            return
        elapsed = (now - self.pv_at).total_seconds() if self.pv_at else 0.0
        self.pv_smooth_w = smooth(self.pv_smooth_w, max(0.0, pv_w), elapsed)
        self.pv_at = now

    def feed_grid(self, now: datetime, grid_w: float) -> float:
        elapsed = (now - self.grid_at).total_seconds() if self.grid_at else 0.0
        self.grid_smooth_w = smooth(self.grid_smooth_w, grid_w, elapsed)
        self.grid_at = now
        return self.grid_smooth_w

    def feed_bare(self, now: datetime, bare_w: float | None) -> None:
        """Unread, the level is kept — and not offered (see :meth:`bare_w`).
        After a gap the stored grid would not outlive, it starts over."""
        if bare_w is None:
            return
        elapsed = (now - self.bare_at).total_seconds() if self.bare_at else 0.0
        if self.bare_smooth_w is None or elapsed > GRID_KEPT.total_seconds():
            self.bare_smooth_w, self.bare_since = None, now
        self.bare_smooth_w = smooth(self.bare_smooth_w, bare_w, elapsed)
        self.bare_at = now

    def bare_w(self, now: datetime) -> float | None:
        """The smoothed bare meter; None unless read this tick and warmed up."""
        if self.bare_at != now or self.bare_since is None:
            return None
        if (now - self.bare_since).total_seconds() < BARE_WARM_UP_S:
            return None
        return self.bare_smooth_w

    def book_pump_step(self, before: int, after: int, *, hidden: bool = False) -> None:
        """Feed-forward: the meter lags the pump's own step by a minute.

        ``hidden``: the step comes off the battery's charge, which the grid
        the battery is first on never shows — booked there, it would hand
        the heater 680 W of surplus when the pump stops.
        """
        step = pool_load.PUMP_W[after] - pool_load.PUMP_W[before]
        if self.grid_smooth_w is not None and not hidden:
            self.grid_smooth_w += step
        if self.bare_smooth_w is not None:
            self.bare_smooth_w += step


# ------------------------------------------------------------- persistence


# How long the night's decisions and the smoothed grid outlive a stop.
NIGHT_KEPT = timedelta(hours=2)
GRID_KEPT = timedelta(minutes=5)


def _decision_as_dict(decision: water_load.Decision | None) -> dict[str, Any] | None:
    if decision is None:
        return None
    return {"on": decision.signal_switch_on, "boost": decision.boost_mode_on,
            "reason": decision.reason, "action": decision.action,
            "boost_until": _iso(decision.boost_until)}


def _decision(data: Any) -> water_load.Decision | None:
    if not isinstance(data, dict) or not isinstance(data.get("action"), str):
        return None
    return water_load.Decision(
        signal_switch_on=bool(data.get("on")), boost_mode_on=bool(data.get("boost")),
        reason=str(data.get("reason", "")), action=data["action"],
        boost_until=_when(data.get("boost_until")))


def _fresh(seen_at: datetime | None, now: datetime | None, kept: timedelta) -> bool:
    """Saved recently enough to be trusted; anything goes without a clock."""
    if now is None:
        return True
    return seen_at is not None and now - seen_at <= kept


def _iso(value: datetime | date | None) -> str | None:
    return value.isoformat() if value else None


def _when(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None
    # A naive timestamp cannot be compared with an aware clock: drop it.
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def pattern_from_dict(data: dict[str, Any] | None) -> PatternState:
    """The weekday habits, in the shape dhwp_smart stored them too."""
    if not data:
        return PatternState()
    base = PatternState()
    return PatternState(
        daily_kwh_ema=tuple(float(v) for v in data.get("daily_kwh_ema", base.daily_kwh_ema)),
        outdoor_coef=float(data.get("outdoor_coef", base.outdoor_coef)),
        samples_n=int(data.get("samples_n", base.samples_n)),
    )


def as_dict(memory: RouterMemory) -> dict[str, Any]:
    water, pool = memory.water, memory.pool
    return {
        "piloting": memory.piloting,
        "grid_smooth_w": memory.grid_smooth_w,
        "seen_at": _iso(memory.grid_at),
        # Only as fresh as the grid it is stored with.
        "bare_smooth_w": memory.bare_smooth_w if memory.bare_at == memory.grid_at else None,
        "bare_since": _iso(memory.bare_since),
        "water": {
            "mode": water.mode,
            "pattern": {"daily_kwh_ema": list(water.pattern.daily_kwh_ema),
                        "outdoor_coef": water.pattern.outdoor_coef,
                        "samples_n": water.pattern.samples_n},
            "cycle": asdict(water.cycle),
            "signal_on_at": _iso(water.signal_on_at),
            "last_switch_change_at": _iso(water.last_switch_change_at),
            "switch_was_on": water.switch_was_on,
            "boost_requested": water.boost_requested,
            "boost_until": _iso(water.boost_until),
            "refused_on": _iso(water.refused_on),
            "boosts_today": water.boosts_today,
            "last_meter_wh": water.last_meter_wh,
            "day": _iso(water.day),
            "day_kwh": water.day_kwh,
            "outdoor_sum": water.outdoor_sum,
            "outdoor_count": water.outdoor_count,
            "hc_deferred": _decision_as_dict(water.hc_deferred),
            "hc_cycle": _decision_as_dict(water.hc_cycle),
            "hc_rearm": _decision_as_dict(water.hc_rearm),
        },
        "pool": {
            "mode": pool.mode,
            "v3_started_at": _iso(pool.v3_started_at),
            "v3_last_ended_at": _iso(pool.v3_last_ended_at),
            "last_speed_change_at": _iso(pool.last_speed_change_at),
            "season": pool.season,
            "filtration_day": _iso(pool.filtration_day),
            "filtered_min": round(pool.filtered_min, 1),
            "stirred_min": round(pool.stirred_min, 1),
        },
        "sky": memory_as_dict(memory.sky),
    }


def from_dict(data: dict[str, Any] | None, now: datetime | None = None) -> RouterMemory:
    """Restore, tolerating anything missing: an empty store is a fresh start.

    Given ``now``, what describes the last minutes is dropped once stale: the
    smoothed grid, and the bare one, after ``GRID_KEPT`` (a −2.5 kW mean from before a long stop
    closed the contactor on an import), the night's decisions after
    ``NIGHT_KEPT``. Never restored: the start of an abundant-surplus streak.
    """
    data = data or {}
    water, pool = data.get("water") or {}, data.get("pool") or {}
    cycle = water.get("cycle") or {}
    seen_at = _when(data.get("seen_at"))
    night = _fresh(seen_at, now, NIGHT_KEPT)
    lately = _fresh(seen_at, now, GRID_KEPT)
    bare = data.get("bare_smooth_w") if lately else None
    return RouterMemory(
        piloting=bool(data.get("piloting", False)),
        grid_smooth_w=data.get("grid_smooth_w") if lately else None,
        # With its warm-up: a pump under way is judged again at once.
        bare_smooth_w=bare,
        bare_at=seen_at if bare is not None else None,
        bare_since=_when(data.get("bare_since")) if bare is not None else None,
        # Restored, so that a save before the first reading keeps the stamp
        # (an Options reload at 03:00 with the meter still unread).
        grid_at=seen_at,
        water=WaterMemory(
            mode=water.get("mode") if water.get("mode") in water_load.MODES
            else water_load.MODE_AUTO,
            pattern=pattern_from_dict(water.get("pattern")),
            cycle=replace(CycleAccumulator(), **{
                key: float(value) for key, value in cycle.items()
                if key in CycleAccumulator.__dataclass_fields__}),
            signal_on_at=_when(water.get("signal_on_at")),
            last_switch_change_at=_when(water.get("last_switch_change_at")),
            switch_was_on=bool(water.get("switch_was_on", False)),
            boost_requested=bool(water.get("boost_requested", False)),
            boost_until=_when(water.get("boost_until")),
            refused_on=_day(water.get("refused_on")),
            boosts_today=int(water.get("boosts_today", 0)),
            last_meter_wh=water.get("last_meter_wh"),
            day=_day(water.get("day")),
            day_kwh=float(water.get("day_kwh", 0.0)),
            outdoor_sum=float(water.get("outdoor_sum", 0.0)),
            outdoor_count=int(water.get("outdoor_count", 0)),
            hc_deferred=_decision(water.get("hc_deferred")) if night else None,
            hc_cycle=_decision(water.get("hc_cycle")) if night else None,
            hc_rearm=_decision(water.get("hc_rearm")) if night else None,
        ),
        pool=PoolMemory(
            mode=pool.get("mode") if pool.get("mode") in pool_load.MODES
            else pool_load.MODE_AUTO,
            v3_started_at=_when(pool.get("v3_started_at")),
            v3_last_ended_at=_when(pool.get("v3_last_ended_at")),
            last_speed_change_at=_when(pool.get("last_speed_change_at")),
            season=pool.get("season"),
            filtration_day=_day(pool.get("filtration_day")),
            filtered_min=float(pool.get("filtered_min", 0.0)),
            stirred_min=float(pool.get("stirred_min", 0.0)),
        ),
        sky=memory_from_dict(data.get("sky")),
    )


__all__ = [
    "BARE_WARM_UP_S",
    "CONTACTOR_DWELL_S",
    "PUMP_DWELL_S",
    "PoolMemory",
    "RouterMemory",
    "WaterMemory",
    "as_dict",
    "dwell_elapsed",
    "from_dict",
    "mean_draw_w",
    "pattern_from_dict",
    "smooth",
    "solar_share",
]
