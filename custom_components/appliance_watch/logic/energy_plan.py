"""The battery's plan for the night: charge from the grid off-peak, or not.

Pure — no `homeassistant` import.

One rule, by the prices: a kWh bought tonight off-peak and given back
tomorrow on peak is worth ``round_trip × HP(tomorrow) − HC(tonight)``.
With 0.86 round trip, the eve of a Rouge day gives +0.47 €/kWh, a Blanc
+0.03, a Bleu nothing. Only what clears ``min_gain_eur_kwh`` is charged —
Rouge, as the prices stand — and only as much as tomorrow's peak hours will
need beyond the sun: house profile and clim, hour by hour, 06:00-22:00.

Short of a charge, the battery may be *held*: a kWh already stored and kept
for tomorrow's peak is worth ``HP(tomorrow) − HC(tonight)`` — no round trip,
it is spent once either way — but costs ``HC(tonight)`` if tomorrow's sun
refills the battery anyway. Held only where the gap clears
``min_keep_eur_kwh`` (eve of a Blanc, Bleu after Bleu), and only what
tomorrow's sun will not give back, rounded down: a wasted kWh costs four
times what a kept one earns.

The night belongs to today's colour: the Tempo day runs 06:00 to 06:00.

Nothing here touches the battery: `battery_control` turns the order into
the GX's charge slot, and only while « Pilotage batterie » is on.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo

from .battery import FULL_PCT, FULL_SEEN_PCT, BatterySpec, Efficiency, effective_spec
from .clim_profile import ClimDraw, draw_w
from .cost import TEMPO_PRICE
from .solar_curve import Sky
from .tempo import is_rouge, normalise

AUTO = "auto"
GRID_CHARGE = "grid_charge"
# A full charge for the cells' sake, finished off-peak when the sun did not:
# not an economic order, and never mixed with one.
BALANCE_CHARGE = "balance_charge"
# Kept for tomorrow's peak: never charged, not discharged below its target.
HOLD = "hold"
MODES: tuple[str, ...] = (AUTO, GRID_CHARGE, BALANCE_CHARGE, HOLD)
# The orders the GX's off-peak charge slot serves by charging.
CHARGE_MODES: frozenset[str] = frozenset({GRID_CHARGE, BALANCE_CHARGE})
# Every order the slot serves, holding included.
SLOT_MODES: frozenset[str] = CHARGE_MODES | {HOLD}
PEAK_START, PEAK_END = time(6), time(22)
SOC_STEP: float = 5.0           # the GX's min-SoC and schedule step


@dataclass(frozen=True)
class PlanInputs:
    now: datetime                     # local time
    soc_pct: float | None
    healthy: bool
    today: str | None                 # Tempo colour of the day under way
    tomorrow: str | None
    clim_day_w: ClimDraw | None       # the clim's expected draw, hour by hour
    sky: Sky | None                  # None: no forecast, the ceiling is aimed at
    balance_due: bool = False         # no full charge for too long
    away: bool = False                # empty house: Rouge's eve to the need only
    export_w: float = 0.0             # what the strict setpoint gives the grid at Rouge's peak


@dataclass(frozen=True)
class PlanThresholds:
    min_gain_eur_kwh: float = 0.10
    # HP(tomorrow) − HC(tonight): Bleu→Bleu 0.029, Bleu→Blanc 0.055,
    # Blanc→Blanc 0.037, Rouge→Blanc 0.030 held; Blanc→Bleu 0.011,
    # Rouge→Bleu 0.004 not.
    min_keep_eur_kwh: float = 0.025


@dataclass(frozen=True)
class BatteryOrder:
    mode: str
    reason: str
    soc_pct: float | None = None      # target, multiple of SOC_STEP
    gain_eur: float | None = None     # expected, on what is charged


def gain_per_kwh(today: str | None, tomorrow: str | None, eff: Efficiency) -> float | None:
    """€ per kWh bought tonight off-peak and spent tomorrow on peak."""
    tonight, peak = normalise(today), normalise(tomorrow)
    if tonight is None or peak is None:
        return None
    return eff.round_trip * TEMPO_PRICE[(peak, "HP")] - TEMPO_PRICE[(tonight, "HC")]


def keep_gain_per_kwh(today: str | None, tomorrow: str | None) -> float | None:
    """€ per stored kWh spent tomorrow on peak rather than tonight off-peak."""
    tonight, peak = normalise(today), normalise(tomorrow)
    if tonight is None or peak is None:
        return None
    return TEMPO_PRICE[(peak, "HP")] - TEMPO_PRICE[(tonight, "HC")]


def peak_need_kwh(sky: Sky, day: date, clim: ClimDraw) -> float:
    """AC energy the peak hours of ``day`` ask for beyond the sun."""
    start = datetime.combine(day, PEAK_START, tzinfo=_tz(sky))
    total, hour = 0.0, start
    while hour.time() < PEAK_END and hour.date() == day:
        total += max(0.0, sky.house_w[hour.hour] + draw_w(clim, hour) - sky.pv_w(hour))
        hour += timedelta(hours=1)
    return total / 1000


def hold_need_kwh(sky: Sky, day: date, clim: ClimDraw, cap_kwh: float,
                  round_trip: float) -> float:
    """The deepest shortfall of ``day``'s peak hours for a battery starting
    at its floor, the sun's surplus stored as it comes (up to ``cap_kwh``)."""
    level = lowest = 0.0
    hour = datetime.combine(day, PEAK_START, tzinfo=_tz(sky))
    while hour.time() < PEAK_END and hour.date() == day:
        net = (sky.pv_w(hour) - sky.house_w[hour.hour] - draw_w(clim, hour)) / 1000
        level = min(level + net * round_trip, cap_kwh) if net > 0 else level + net
        lowest = min(lowest, level)
        hour += timedelta(hours=1)
    return -lowest


def _tz(sky: Sky) -> tzinfo | None:
    """The curve's time zone: tomorrow's hours are built in it."""
    return next(iter(sky.curve)).tzinfo if sky.curve else None


def target_soc(need_kwh: float, spec: BatterySpec, eff: Efficiency) -> float:
    """The SoC that covers ``need_kwh`` above the floor, up to the ceiling."""
    ceiling = math.floor(spec.ceiling_pct / SOC_STEP) * SOC_STEP
    pct = spec.floor_pct + need_kwh / (spec.capacity_kwh * eff.discharge) * 100
    return min(math.ceil(pct / SOC_STEP) * SOC_STEP, ceiling)


def hold_soc(need_kwh: float, spec: BatterySpec, eff: Efficiency) -> float:
    """The SoC that covers ``need_kwh`` above the floor, rounded down."""
    ceiling = math.floor(spec.ceiling_pct / SOC_STEP) * SOC_STEP
    pct = spec.floor_pct + need_kwh / (spec.capacity_kwh * eff.discharge) * 100
    return min(math.floor(pct / SOC_STEP) * SOC_STEP, ceiling)


def plan(i: PlanInputs, spec: BatterySpec, eff: Efficiency,
         thr: PlanThresholds = PlanThresholds()) -> BatteryOrder:
    """Tonight's order. Any unknown that matters gives auto, with its reason."""
    soc = i.soc_pct
    if not i.healthy or soc is None:
        return BatteryOrder(AUTO, "batterie indisponible ou en alarme")
    order = _charge_order(i, soc, spec, eff, thr)
    if order is not None:
        return order
    gain = gain_per_kwh(i.today, i.tomorrow, eff)
    if gain is None:
        return BatteryOrder(AUTO, "couleur Tempo de demain inconnue")
    keep = keep_gain_per_kwh(i.today, i.tomorrow)
    if keep is not None and keep >= thr.min_keep_eur_kwh:
        return _hold(i, soc, spec, eff, keep)
    return BatteryOrder(AUTO, f"charge réseau non rentable ({gain:+.2f} €/kWh)")


def _charge_order(i: PlanInputs, soc: float, spec: BatterySpec, eff: Efficiency,
                  thr: PlanThresholds) -> BatteryOrder | None:
    """A paying grid charge, else a due balancing; None for neither."""
    gain = gain_per_kwh(i.today, i.tomorrow, eff)
    if gain is not None and gain >= thr.min_gain_eur_kwh:
        # The eve of a Rouge day aims as high as 100 %: emptied by the evening.
        eve = effective_spec(spec, rouge=is_rouge(i.tomorrow), balancing=False)
        order = _grid_charge(i, soc, eve, eff, gain)
        if order.mode == GRID_CHARGE or not i.balance_due:
            return order
    if i.balance_due and soc < FULL_SEEN_PCT:
        return BatteryOrder(BALANCE_CHARGE, "équilibrage : charge complète due, "
                            "finie en heures creuses si le soleil n'a pas suffi", FULL_PCT)
    return None


def _hold(i: PlanInputs, soc: float, spec: BatterySpec, eff: Efficiency,
          keep: float) -> BatteryOrder:
    """Kept for tomorrow's peak: what its sun will not give back."""
    if i.sky is None:
        return BatteryOrder(AUTO, "pas de prévision solaire : batterie non tenue")
    if i.clim_day_w is None:
        return BatteryOrder(AUTO, "clim non apprise : batterie non tenue")
    tomorrow = (i.now - timedelta(hours=6)).date() + timedelta(days=1)
    need = hold_need_kwh(i.sky, tomorrow, i.clim_day_w,
                         spec.capacity_kwh * eff.discharge * (spec.ceiling_pct - spec.floor_pct) / 100,
                         eff.round_trip)
    target = hold_soc(need, spec, eff)
    if target <= spec.floor_pct or soc <= spec.floor_pct:
        return BatteryOrder(AUTO, "rien à tenir pour demain : le soleil suffira")
    kwh = (min(soc, target) - spec.floor_pct) / 100 * spec.capacity_kwh * eff.discharge
    return BatteryOrder(HOLD, f"veille de {normalise(i.tomorrow)} : tenue à {target:.0f} % "
                        f"({need:.1f} kWh en heures pleines au-delà du soleil)",
                        target, round(kwh * keep, 2))


def _away_margin_kwh(i: PlanInputs, spec: BatterySpec, eff: Efficiency) -> float:
    """Before a Rouge day, on top of the empty house's need: what the strict
    setpoint exports over the peak, and one step. A kWh too many costs its
    round trip off-peak (0.04 €), a kWh short 0.71 €."""
    if not (i.away and is_rouge(i.tomorrow)):
        return 0.0
    peak_h = PEAK_END.hour - PEAK_START.hour
    return i.export_w * peak_h / 1000 + SOC_STEP / 100 * spec.capacity_kwh * eff.discharge


def _grid_charge(i: PlanInputs, soc: float, spec: BatterySpec, eff: Efficiency,
                 gain: float) -> BatteryOrder:
    tomorrow = (i.now - timedelta(hours=6)).date() + timedelta(days=1)
    if is_rouge(i.tomorrow) and not i.away:
        # The owner's rule: always full before Rouge, whatever the forecast.
        # Away, the need (28 Dec 2026): an empty house does not spend 100 %.
        target = target_soc(spec.capacity_kwh, spec, eff)
        why = "toujours pleine avant un Rouge"
    elif i.sky is None:
        target = target_soc(spec.capacity_kwh, spec, eff)
        why = "pas de prévision solaire : plafond"
    elif i.clim_day_w is None:
        target = target_soc(spec.capacity_kwh, spec, eff)
        why = "clim non apprise : plafond"
    else:
        need = peak_need_kwh(i.sky, tomorrow, i.clim_day_w)
        if need > 0:
            need += _away_margin_kwh(i, spec, eff)
        target = target_soc(need, spec, eff)
        why = f"{need:.1f} kWh en heures pleines au-delà du soleil"
    if target <= soc and i.away and target > spec.floor_pct:
        # More than asked: all of it is kept, the peak pays four times tonight.
        target = min(math.ceil(soc / SOC_STEP) * SOC_STEP, FULL_PCT)
        kept = (soc - spec.floor_pct) / 100 * spec.capacity_kwh * eff.discharge
        keep = keep_gain_per_kwh(i.today, i.tomorrow) or 0.0
        return BatteryOrder(HOLD, f"veille de {normalise(i.tomorrow)} : tenue à {target:.0f} % ({why})",
                            target, round(kept * keep, 2))
    if target <= soc:
        return BatteryOrder(AUTO, f"déjà assez chargée pour demain ({why})", target)
    kwh = (target - soc) / 100 * spec.capacity_kwh / eff.charge
    return BatteryOrder(GRID_CHARGE, f"veille de {normalise(i.tomorrow)} : {why}",
                        target, round(kwh * gain, 2))
