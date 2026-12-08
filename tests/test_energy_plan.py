"""Tonight's battery plan: charge off-peak only where the prices say so."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.battery import BatterySpec, Efficiency  # noqa: E402
from logic.energy_plan import (  # noqa: E402
    AUTO,
    BALANCE_CHARGE,
    GRID_CHARGE,
    HOLD,
    PlanInputs,
    PlanThresholds,
    gain_per_kwh,
    hold_need_kwh,
    hold_soc,
    keep_gain_per_kwh,
    peak_need_kwh,
    plan,
    target_soc,
)
from logic.solar_curve import Sky  # noqa: E402

TZ = timezone(timedelta(hours=1))
SPEC = BatterySpec(capacity_kwh=16.0, floor_pct=20.0, ceiling_pct=95.0)
EFF = Efficiency(charge=0.93, discharge=0.925)
HOUSE = tuple([250.0] * 24)
EVE = datetime(2026, 12, 2, 23, 0, tzinfo=TZ)


def _sky(pv_w: float = 0.0) -> Sky:
    curve = {datetime(2026, 12, 3, h, tzinfo=TZ): pv_w for h in range(24)}
    return Sky(curve=curve, house_w=HOUSE)


def _inputs(**kw) -> PlanInputs:
    base = dict(now=EVE, soc_pct=30.0, healthy=True, today="Bleu",
                tomorrow="Rouge", clim_day_w=0.0, sky=_sky())
    base.update(kw)
    return PlanInputs(**base)


def test_the_eve_of_rouge_pays():
    assert gain_per_kwh("Bleu", "Rouge", EFF) == pytest.approx(0.86 * 0.706 - 0.1325, abs=1e-3)


@pytest.mark.parametrize("tomorrow", ["Bleu", "Blanc"])
def test_the_eve_of_a_cheaper_day_does_not(tomorrow):
    assert gain_per_kwh("Bleu", tomorrow, EFF) < 0.10


def test_an_unknown_colour_has_no_gain():
    assert gain_per_kwh("Bleu", "inconnu", EFF) is None


def test_the_peak_needs_the_house_beyond_the_sun():
    assert peak_need_kwh(_sky(), EVE.date() + timedelta(days=1), 500.0) == pytest.approx(16 * 0.75)


def test_a_sunny_peak_needs_nothing():
    assert peak_need_kwh(_sky(5000.0), EVE.date() + timedelta(days=1), 500.0) == 0.0


def test_the_target_covers_the_need_above_the_floor():
    # 4 kWh / (16 × 0.925) = 27 % → 47 % → 50 %
    assert target_soc(4.0, SPEC, EFF) == 50.0


def test_the_target_never_passes_the_ceiling():
    assert target_soc(100.0, SPEC, EFF) == 95.0


def test_eve_of_rouge_charges_from_the_grid():
    assert plan(_inputs(), SPEC, EFF).mode == GRID_CHARGE


def test_after_midnight_it_is_still_the_eve():
    order = plan(_inputs(now=EVE + timedelta(hours=3)), SPEC, EFF)
    assert order.mode == GRID_CHARGE


def test_eve_of_bleu_after_blanc_does_nothing():
    assert plan(_inputs(today="Blanc", tomorrow="Bleu"), SPEC, EFF).mode == AUTO


def test_unknown_tomorrow_does_nothing():
    assert plan(_inputs(tomorrow=None), SPEC, EFF).mode == AUTO


@pytest.mark.parametrize("kw", [{"healthy": False}, {"soc_pct": None}])
def test_an_unhealthy_or_unread_battery_does_nothing(kw):
    assert plan(_inputs(**kw), SPEC, EFF).mode == AUTO


def test_already_full_does_nothing():
    assert plan(_inputs(soc_pct=100.0), SPEC, EFF).mode == AUTO


def test_before_rouge_it_is_always_full_even_with_a_small_need():
    """06/12: the owner wants 100 % on every Rouge eve, forecast or not."""
    order = plan(_inputs(sky=_sky(5000.0)), SPEC, EFF)
    assert (order.mode, order.soc_pct) == (GRID_CHARGE, 100.0)


def test_an_unlearned_clim_aims_at_the_ceiling_which_is_full_before_rouge():
    assert plan(_inputs(clim_day_w=None), SPEC, EFF).soc_pct == 100.0


def test_without_a_forecast_the_eve_of_rouge_still_charges_to_the_ceiling():
    order = plan(_inputs(sky=None), SPEC, EFF)
    assert (order.mode, order.soc_pct) == (GRID_CHARGE, 100.0)


def test_before_rouge_95_percent_is_not_enough():
    assert plan(_inputs(soc_pct=95.0, clim_day_w=None), SPEC, EFF).mode == GRID_CHARGE


def test_a_due_balancing_is_finished_off_peak_whatever_the_colour():
    order = plan(_inputs(tomorrow="Bleu", balance_due=True), SPEC, EFF)
    assert (order.mode, order.soc_pct) == (BALANCE_CHARGE, 100.0)


def test_a_balancing_is_not_an_economic_order():
    assert plan(_inputs(tomorrow="Bleu", balance_due=True), SPEC, EFF).gain_eur is None


def test_the_eve_of_rouge_keeps_its_own_order_when_a_balancing_is_due():
    assert plan(_inputs(balance_due=True), SPEC, EFF).mode == GRID_CHARGE


def test_a_balancing_is_not_asked_of_a_battery_in_alarm():
    assert plan(_inputs(tomorrow="Bleu", balance_due=True, healthy=False), SPEC, EFF).mode == AUTO


def test_a_full_battery_has_no_balancing_left():
    assert plan(_inputs(today="Blanc", tomorrow="Bleu", balance_due=True, soc_pct=100.0),
                SPEC, EFF).mode == AUTO


def test_the_gain_is_counted_on_what_is_charged():
    order = plan(_inputs(clim_day_w=None), SPEC, EFF)
    kwh = (100 - 30) / 100 * 16 / 0.93
    assert order.gain_eur == pytest.approx(kwh * gain_per_kwh("Bleu", "Rouge", EFF), abs=0.01)


# ------------------------------------------------------------- the hold

TOMORROW = EVE.date() + timedelta(days=1)


def _sky_hours(pv: dict[int, float]) -> Sky:
    curve = {datetime(2026, 12, 3, h, tzinfo=TZ): pv.get(h, 0.0) for h in range(24)}
    return Sky(curve=curve, house_w=HOUSE)


@pytest.mark.parametrize(("today", "tomorrow"), [
    ("Bleu", "Bleu"), ("Bleu", "Blanc"), ("Blanc", "Blanc"), ("Rouge", "Blanc")])
def test_a_paying_gap_holds(today, tomorrow):
    order = plan(_inputs(soc_pct=80.0, today=today, tomorrow=tomorrow), SPEC, EFF)
    assert order.mode == HOLD


@pytest.mark.parametrize(("today", "tomorrow"), [("Blanc", "Bleu"), ("Rouge", "Bleu")])
def test_a_thin_gap_does_not_hold(today, tomorrow):
    order = plan(_inputs(soc_pct=80.0, today=today, tomorrow=tomorrow), SPEC, EFF)
    assert order.mode == AUTO


def test_the_keep_gain_has_no_round_trip():
    assert keep_gain_per_kwh("Bleu", "Blanc") == pytest.approx(0.1871 - 0.1325)


def test_the_keep_gain_of_an_unknown_colour_is_none():
    assert keep_gain_per_kwh("Bleu", None) is None


def test_a_gap_exactly_at_the_bar_holds():
    thr = PlanThresholds(min_keep_eur_kwh=keep_gain_per_kwh("Bleu", "Bleu"))
    assert plan(_inputs(soc_pct=80.0, tomorrow="Bleu"), SPEC, EFF, thr).mode == HOLD


def test_a_gap_just_under_the_bar_does_not():
    thr = PlanThresholds(min_keep_eur_kwh=keep_gain_per_kwh("Bleu", "Bleu") + 1e-6)
    assert plan(_inputs(soc_pct=80.0, tomorrow="Bleu"), SPEC, EFF, thr).mode == AUTO


def test_the_hold_target_covers_a_sunless_peak():
    # 16 h × 250 W = 4 kWh → 47 % → 45 % rounded down
    order = plan(_inputs(soc_pct=80.0, tomorrow="Blanc"), SPEC, EFF)
    assert order.soc_pct == 45.0


def test_a_battery_below_its_target_is_held_with_the_same_target():
    order = plan(_inputs(soc_pct=30.0, tomorrow="Blanc"), SPEC, EFF)
    assert (order.mode, order.soc_pct) == (HOLD, 45.0)


def test_the_gain_counts_only_what_the_battery_has():
    order = plan(_inputs(soc_pct=30.0, tomorrow="Blanc"), SPEC, EFF)
    kwh = 0.10 * 16.0 * 0.925
    assert order.gain_eur == pytest.approx(round(kwh * keep_gain_per_kwh("Bleu", "Blanc"), 2))


@pytest.mark.parametrize("kw", [{"sky": None}, {"clim_day_w": None}])
def test_an_unknown_tomorrow_is_not_held(kw):
    assert plan(_inputs(soc_pct=80.0, tomorrow="Blanc", **kw), SPEC, EFF).mode == AUTO


def test_a_sunny_tomorrow_holds_nothing():
    order = plan(_inputs(soc_pct=80.0, tomorrow="Blanc", sky=_sky(5000.0)), SPEC, EFF)
    assert order.mode == AUTO


def test_a_battery_at_its_floor_holds_nothing():
    assert plan(_inputs(soc_pct=20.0, tomorrow="Blanc"), SPEC, EFF).mode == AUTO


def test_the_rouge_eve_still_charges_to_full():
    order = plan(_inputs(soc_pct=80.0, today="Blanc", tomorrow="Rouge"), SPEC, EFF)
    assert (order.mode, order.soc_pct) == (GRID_CHARGE, 100.0)


def test_a_due_balance_beats_the_hold():
    order = plan(_inputs(soc_pct=80.0, tomorrow="Bleu", balance_due=True), SPEC, EFF)
    assert order.mode == BALANCE_CHARGE


def test_without_sun_the_hold_need_is_the_peak_need():
    assert hold_need_kwh(_sky(), TOMORROW, 500.0, 12.0, 0.86) == pytest.approx(
        peak_need_kwh(_sky(), TOMORROW, 500.0))


def test_the_midday_sun_leaves_only_the_morning_to_hold():
    # 06-09 deficit 1 kWh; 10-15 surplus refills more than the evening asks.
    sky = _sky_hours({h: 2250.0 for h in range(10, 16)})
    assert hold_need_kwh(sky, TOMORROW, 0.0, 12.0, 0.86) == pytest.approx(1.0)


def test_stored_sun_is_capped_by_the_battery():
    # 6 × 2 kWh of morning surplus capped at 1 kWh; 12-22 asks 2.5 kWh.
    sky = _sky_hours({h: 2250.0 for h in range(6, 12)})
    assert hold_need_kwh(sky, TOMORROW, 0.0, 1.0, 1.0) == pytest.approx(2.5 - 1.0)


def test_the_hold_soc_rounds_down():
    assert hold_soc(4.0, SPEC, EFF) == 45.0


def test_the_hold_soc_never_passes_the_ceiling():
    assert hold_soc(100.0, SPEC, EFF) == 95.0
