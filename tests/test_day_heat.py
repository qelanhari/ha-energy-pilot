"""Hot water by day with a battery: sun alone if it is coming, sun and
battery otherwise, never too late, never on a Rouge day."""

import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.day_heat import (  # noqa: E402
    DayHeat,
    SunSteadiness,
    decide,
    need_kwh,
    net_kwh,
    run_time,
    sun_alone_start,
)
from logic.loads import water_heater as water_load  # noqa: E402
from logic.solar_curve import POOL_BASELINE_W, Sky  # noqa: E402

TZ = timezone(timedelta(hours=1))
DAY = datetime(2026, 3, 10, tzinfo=TZ)
HOUSE_W = 340.0
# What the sky module takes off every hour: the house and the pump's v1.
BASE_W = HOUSE_W + POOL_BASELINE_W


def at(hour: int, minute: int = 0) -> datetime:
    return DAY.replace(hour=hour, minute=minute)


def sky(surplus_w: float = 0.0, hours=range(9, 17), **by_hour: float) -> Sky:
    """A day netting ``surplus_w`` over the house on ``hours``; ``h13=…`` overrides."""
    curve = {at(h): BASE_W + surplus_w for h in hours}
    curve.update({at(int(key[1:])): BASE_W + watts for key, watts in by_hour.items()})
    return Sky(curve=curve, house_w=tuple([HOUSE_W] * 24))


@pytest.fixture
def thr() -> water_load.Thresholds:
    return water_load.Thresholds(heater_nominal_w=650.0, target_top_c=54.5)


@pytest.fixture
def cold(base_inputs) -> water_load.Inputs:
    """11:00 on a Bleu day, the middle 9.5 °C short: 2.27 kWh, 3 h 29."""
    return replace(base_inputs, now=at(11), tank_middle_c=45.0, tempo_color="Bleu",
                   is_hc=False, mode=water_load.MODE_AUTO, heater_power_w=0.0,
                   signal_currently_on=False, signal_on_at=None)


WAIT = water_load.Decision(False, False, "HP · no surplus — wait", "wait")
SUN = water_load.Decision(True, False, "HP · solar surplus covers heater", "heat_solar")


def heat(**kw) -> DayHeat:
    base = dict(usable_kwh=3.0, full=False, producing=True, sun_steady=False)
    base.update(kw)
    return DayHeat(**base)


# ------------------------------------------------------------------ the need


def test_the_need_grows_with_the_distance_to_the_target():
    assert need_kwh(45.0, 54.5) == pytest.approx(1.6 + 0.07 * 9.5)


@pytest.mark.parametrize("middle", [None, 52.3])
def test_no_cycle_for_an_unread_or_nearly_full_tank(middle):
    assert need_kwh(middle, 54.5) is None


def test_a_cycle_lasts_its_energy_and_never_less_than_the_hold(thr):
    assert run_time(2.6, thr) == timedelta(hours=4)
    assert run_time(0.5, thr) == timedelta(hours=2)


def test_an_hour_in_deficit_counts_against():
    assert net_kwh(sky(-200.0), at(11), at(13)) == pytest.approx(-0.4)


# ----------------------------------------------------- sun and battery start


def test_sun_and_battery_together_start_the_heater(cold, thr):
    # 400 W of surplus never starts the brain; with 3 kWh stored it is enough.
    decision = decide(cold, thr, WAIT, heat(), sky(400.0))
    assert (decision.signal_switch_on, decision.action) == (True, "heat_solar")


def test_not_when_together_they_fall_short(cold, thr):
    decision = decide(cold, thr, WAIT, heat(usable_kwh=0.5), sky(400.0))
    assert not decision.signal_switch_on and "insuffisants" in decision.reason


def test_the_house_drawing_through_the_run_is_in_the_sum(cold, thr):
    # 3 kWh stored, but 3.5 h of a 300 W deficit take 1.05 of them first.
    assert not decide(cold, thr, WAIT, heat(usable_kwh=3.0), sky(-300.0)).signal_switch_on


def test_a_sky_that_lags_its_forecast_is_scaled_down(cold, thr):
    generous = sky(400.0)
    assert decide(cold, thr, WAIT, heat(usable_kwh=1.2), generous).signal_switch_on
    assert not decide(cold, thr, WAIT, heat(usable_kwh=1.2, sun_ratio=0.3),
                      generous).signal_switch_on


def test_never_in_the_dark(cold, thr):
    assert decide(cold, thr, WAIT, heat(producing=False), sky(400.0)) is WAIT


@pytest.mark.parametrize("ctx, the_sky", [(heat(usable_kwh=None), sky(400.0)), (heat(), None)])
def test_an_unread_battery_or_a_missing_curve_leaves_the_brain_alone(cold, thr, ctx, the_sky):
    assert decide(cold, thr, WAIT, ctx, the_sky) is WAIT


def test_without_a_driven_battery_nothing_changes(cold, thr):
    assert decide(cold, thr, WAIT, None, sky(400.0)) is WAIT


@pytest.mark.parametrize("colour", ["Rouge", None])
def test_never_on_a_rouge_or_unread_day(cold, thr, colour):
    rouge = replace(cold, tempo_color=colour)
    assert decide(rouge, thr, WAIT, heat(usable_kwh=10.0), sky(400.0)) is WAIT


def test_never_off_peak_nor_in_a_manual_mode(cold, thr):
    assert decide(replace(cold, is_hc=True), thr, WAIT, heat(), sky(400.0)) is WAIT
    manual = replace(cold, mode=water_load.MODE_HC_ONLY)
    assert decide(manual, thr, WAIT, heat(), sky(400.0)) is WAIT


def test_a_machine_still_to_heat_comes_first(cold, thr):
    decision = decide(cold, thr, WAIT, heat(), sky(400.0), reserve_w=1980.0)
    assert not decision.signal_switch_on and "machine" in decision.reason


# -------------------------------------------------------------- the deadline


def test_a_cycle_that_cannot_end_by_17h_does_not_start(cold, thr):
    late = replace(cold, now=at(14))            # 3 h 29 from 14:00 is 17:29
    decision = decide(late, thr, WAIT, heat(usable_kwh=10.0), sky(400.0))
    assert not decision.signal_switch_on and "heures creuses" in decision.reason


def test_the_last_start_is_the_deadline_less_the_run(cold, thr):
    just = replace(cold, now=at(13, 30))        # ends 16:59
    assert decide(just, thr, WAIT, heat(usable_kwh=10.0), sky(400.0)).signal_switch_on


def test_a_late_surplus_goes_to_the_battery_not_to_a_cycle_past_17h(cold, thr):
    late = replace(cold, now=at(15, 30))
    decision = decide(late, thr, SUN, heat(), sky(1500.0))
    assert not decision.signal_switch_on and "batterie" in decision.reason


def test_unless_the_battery_is_full_and_the_surplus_would_be_exported(cold, thr):
    late = replace(cold, now=at(15, 30))
    assert decide(late, thr, SUN, heat(full=True), sky(1500.0)) is SUN


def test_a_measured_surplus_in_time_starts_as_before(cold, thr):
    assert decide(cold, thr, SUN, heat(), sky(1500.0)) is SUN


# ----------------------------------------------------- waiting for sun alone


def test_a_steady_sun_about_to_carry_the_heater_is_waited_for(cold, thr):
    # 11:00, 400 W now; from 12:00 the curve nets 900 W until the evening.
    coming = sky(400.0, h12=900.0, h13=900.0, h14=900.0, h15=900.0, h16=900.0)
    decision = decide(cold, thr, WAIT, heat(sun_steady=True), coming)
    assert not decision.signal_switch_on and "12:00" in decision.reason


def test_an_unsteady_sun_is_not_waited_for(cold, thr):
    coming = sky(400.0, h12=900.0, h13=900.0, h14=900.0, h15=900.0, h16=900.0)
    assert decide(cold, thr, WAIT, heat(sun_steady=False), coming).signal_switch_on


def test_a_full_battery_has_nothing_to_store_while_waiting(cold, thr):
    coming = sky(400.0, h12=900.0, h13=900.0, h14=900.0, h15=900.0, h16=900.0)
    assert decide(cold, thr, WAIT, heat(sun_steady=True, full=True), coming).signal_switch_on


def test_a_sun_coming_too_late_to_finish_is_not_waited_for(cold, thr):
    # 900 W only from 14:00: 3 h 29 from there passes 17:00.
    late = sky(400.0, h14=900.0, h15=900.0, h16=900.0)
    assert sun_alone_start(late, at(11), timedelta(hours=3.5), at(17), thr) is None
    assert decide(cold, thr, WAIT, heat(sun_steady=True), late).signal_switch_on


def test_the_wait_ends_when_the_forecast_degrades(cold, thr):
    coming = sky(400.0, h12=900.0, h13=900.0, h14=900.0, h15=900.0, h16=900.0)
    # Half the forecast: 900 W of net becomes 200 W, no hour carries the heater.
    degraded = heat(sun_steady=True, sun_ratio=0.5, usable_kwh=6.0)
    assert decide(cold, thr, WAIT, degraded, coming).signal_switch_on


def test_the_sun_must_carry_every_hour_of_the_run(thr):
    gap = sky(900.0, h13=300.0)
    assert sun_alone_start(gap, at(11), timedelta(hours=3), at(17), thr) == at(14)


# ------------------------------------------------------ finishing the cycle


@pytest.fixture
def running(cold) -> water_load.Inputs:
    """Two and a half hours in, the heater still drawing."""
    return replace(cold, now=at(14), signal_currently_on=True,
                   signal_on_at=at(11, 30), heater_power_w=650.0)


STOP = water_load.Decision(False, False, "HP · no surplus — wait", "wait")


def test_past_its_hold_the_cycle_finishes_on_the_battery(running, thr):
    decision = decide(running, thr, STOP, heat(usable_kwh=1.5), None)
    assert decision.signal_switch_on and "batterie" in decision.reason


def test_it_stops_when_the_battery_is_down_to_its_reserve(running, thr):
    assert decide(running, thr, STOP, heat(usable_kwh=0.2), None) is STOP


def test_it_stops_at_the_deadline(running, thr):
    assert decide(replace(running, now=at(17)), thr, STOP, heat(usable_kwh=5.0), None) is STOP


def test_an_idle_heater_is_not_kept_closed(running, thr):
    idle = replace(running, heater_power_w=9.0)
    assert decide(idle, thr, STOP, heat(usable_kwh=5.0), None) is STOP


def test_a_cycle_the_brain_keeps_is_left_to_it(running, thr):
    assert decide(running, thr, SUN, heat(), None) is SUN


# --------------------------------------------------------------- steadiness


def watch(pv, expected, minutes=20) -> SunSteadiness:
    steadiness = SunSteadiness()
    for step in range(minutes * 2 + 1):
        value = pv(step) if callable(pv) else pv
        steadiness.feed(at(11) + timedelta(seconds=30 * step), value, expected)
    return steadiness


def test_a_sun_on_its_forecast_is_steady():
    assert watch(1400.0, 1500.0).steady


def test_it_must_be_watched_ten_minutes_first():
    assert not watch(1400.0, 1500.0, minutes=9).steady


def test_a_sun_well_under_its_forecast_is_not():
    steadiness = watch(800.0, 1500.0)
    assert not steadiness.steady and steadiness.ratio == pytest.approx(800 / 1500)


def test_passing_clouds_are_not_steady():
    assert not watch(lambda step: 1500.0 if step % 10 < 5 else 600.0, 1500.0).steady


def test_an_unread_meter_empties_the_window():
    steadiness = watch(1400.0, 1500.0)
    steadiness.feed(at(11, 21), None, 1500.0)
    assert not steadiness.steady


def test_without_a_forecast_there_is_no_ratio():
    assert watch(100.0, 0.0).ratio is None
