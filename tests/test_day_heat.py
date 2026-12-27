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
    covers_the_peak,
    decide,
    fills_today,
    need_kwh,
    planned_start,
    short_run,
    net_kwh,
    run_time,
    sun_alone_start,
    sun_fills,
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


@pytest.fixture
def due(cold) -> water_load.Inputs:
    """13:00: the last start whose 3 h 29 end half an hour before 17:00."""
    return replace(cold, now=at(13))


WAIT = water_load.Decision(False, False, "HP · no surplus — wait", "wait")
SUN = water_load.Decision(True, False, "HP · solar surplus covers heater", "heat_solar")


def heat(**kw) -> DayHeat:
    base = dict(usable_kwh=3.0, full=False, producing=True, sun_steady=False)
    base.update(kw)
    return DayHeat(**base)


# ------------------------------------------------------------------ the need


def test_the_need_grows_with_the_distance_to_the_target():
    assert need_kwh(45.0, 54.5) == pytest.approx(1.6 + 0.07 * 9.5)


@pytest.mark.parametrize("middle", [None, 53.8])
def test_no_cycle_for_an_unread_or_nearly_full_tank(middle):
    assert need_kwh(middle, 54.5) is None


def test_a_cycle_lasts_its_energy_and_never_less_than_the_hold(thr):
    assert run_time(2.6, thr) == timedelta(hours=4)
    assert run_time(0.5, thr) == timedelta(hours=2)


def test_an_hour_in_deficit_counts_against():
    assert net_kwh(sky(-200.0), at(11), at(13)) == pytest.approx(-0.4)


# ----------------------------------------------------- sun and battery start


def test_sun_and_battery_together_start_the_heater(due, thr):
    # 400 W of surplus never starts the brain; with 3 kWh stored it is enough.
    decision = decide(due, thr, WAIT, heat(), sky(400.0))
    assert (decision.signal_switch_on, decision.action) == (True, "heat_solar")


def test_not_when_together_they_fall_short(due, thr):
    decision = decide(due, thr, WAIT, heat(usable_kwh=0.5), sky(400.0))
    assert not decision.signal_switch_on and "insuffisants" in decision.reason


def test_the_house_drawing_through_the_run_is_in_the_sum(cold, thr):
    # 3 kWh stored, but 3.5 h of a 300 W deficit take 1.05 of them first.
    assert not decide(cold, thr, WAIT, heat(usable_kwh=3.0), sky(-300.0)).signal_switch_on


def test_a_sky_that_lags_its_forecast_is_scaled_down(due, thr):
    generous = sky(400.0)
    assert decide(due, thr, WAIT, heat(usable_kwh=1.2), generous).signal_switch_on
    assert not decide(due, thr, WAIT, heat(usable_kwh=1.2, sun_ratio=0.3),
                      generous).signal_switch_on


def test_never_in_the_dark(cold, thr):
    assert decide(cold, thr, WAIT, heat(producing=False), sky(400.0)) is WAIT


@pytest.mark.parametrize("ctx, the_sky", [(heat(usable_kwh=None), sky(400.0)), (heat(), None)])
def test_an_unread_battery_or_a_missing_curve_leaves_the_brain_alone(cold, thr, ctx, the_sky):
    assert decide(cold, thr, WAIT, ctx, the_sky) is WAIT


def test_without_a_driven_battery_nothing_changes(cold, thr):
    assert decide(cold, thr, WAIT, None, sky(400.0)) is WAIT


def test_never_on_an_unread_day(cold, thr):
    unread = replace(cold, tempo_color=None)
    assert decide(unread, thr, WAIT, heat(usable_kwh=10.0), sky(400.0)) is WAIT


def test_never_off_peak_nor_in_a_manual_mode(cold, thr):
    assert decide(replace(cold, is_hc=True), thr, WAIT, heat(), sky(400.0)) is WAIT
    manual = replace(cold, mode=water_load.MODE_HC_ONLY)
    assert decide(manual, thr, WAIT, heat(), sky(400.0)) is WAIT


def test_13_12_an_oven_on_holds_the_battery_assisted_start(due, thr):
    # 13/12, 13:15: a short cycle on sun and battery while the oven drew 3 kW.
    oven = replace(due, house_now_w=HOUSE_W + 1500.0)
    decision = decide(oven, thr, WAIT, heat(), sky(400.0))
    assert not decision.signal_switch_on and "1500 W de plus" in decision.reason


def test_a_house_a_little_above_its_habit_still_starts(due, thr):
    busy = replace(due, house_now_w=HOUSE_W + 600.0)
    assert decide(busy, thr, WAIT, heat(), sky(400.0)).signal_switch_on


def test_13_12_a_boost_cut_by_hand_ends_the_day_heat(due, thr):
    refused = replace(due, day_heat_refused=True)
    decision = decide(refused, thr, SUN, heat(), sky(400.0))
    assert not decision.signal_switch_on and "coupé à la main" in decision.reason


def test_a_refused_day_still_heats_off_peak(due, thr):
    night = replace(due, day_heat_refused=True, is_hc=True)
    assert decide(night, thr, SUN, heat(), sky(400.0)) is SUN


def test_12_12_a_boost_started_by_hand_gets_no_cycle_on_top(due, thr):
    # 12/12: a boost for a bath at 10:43, then sun and battery started the
    # signal at 11:45 on top of it.
    by_hand = replace(due, boost_by_hand=True, boost_currently_on=True)
    brain = water_load.Decision(False, True, "boost manuel en cours", "boost")
    assert decide(by_hand, thr, brain, heat(), sky(400.0)) is brain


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


def test_a_measured_surplus_in_time_starts_as_before(due, thr):
    assert decide(due, thr, SUN, heat(), sky(1500.0)) is SUN


def test_06_12_a_surplus_that_just_crossed_the_threshold_waits_for_the_peak(cold, thr):
    """11:18, 850 W for a 650 W heater; the curve peaks at 13:00 and 14:00."""
    bell = sky(300.0, h11=250.0, h12=600.0, h13=900.0, h14=900.0, h15=500.0)
    morning = replace(cold, now=at(11, 18), tank_middle_c=52.0)
    decision = decide(morning, thr, SUN, heat(), bell)
    # No window carries 2 h 44 alone: the one that nets the most, on the quarter.
    assert not decision.signal_switch_on
    assert "meilleur du soleil attendu vers 12:15" in decision.reason


def test_a_sky_lagging_its_forecast_is_not_waited_for(cold, thr):
    bell = sky(300.0, h13=900.0, h14=900.0)
    assert decide(cold, thr, SUN, heat(sun_ratio=0.5), bell) is SUN


def test_with_no_hour_carrying_the_heater_the_start_is_where_the_sky_nets_most(thr):
    low = sky(100.0, h12=500.0, h13=500.0)
    start, alone = planned_start(low, at(10), timedelta(hours=2), at(17), thr)
    assert (start, alone) == (at(12), False)


# ----------------------------------------------------- waiting for sun alone


def test_a_steady_sun_about_to_carry_the_heater_is_waited_for(cold, thr):
    # 11:00, 400 W now; from 12:00 the curve nets 900 W until the evening.
    coming = sky(400.0, h12=1000.0, h13=1000.0, h14=1000.0, h15=1000.0, h16=1000.0)
    decision = decide(cold, thr, WAIT, heat(sun_steady=True), coming)
    # As late as it still ends half an hour before 17:00.
    assert not decision.signal_switch_on and "soleil seul attendu vers 13:00" in decision.reason


def test_a_sun_not_yet_watched_after_a_restart_is_waited_for_too(cold, thr):
    coming = sky(400.0, h12=1000.0, h13=1000.0, h14=1000.0, h15=1000.0, h16=1000.0)
    assert not decide(cold, thr, WAIT, heat(sun_steady=False), coming).signal_switch_on


def test_a_full_battery_has_nothing_to_store_while_waiting(cold, thr):
    coming = sky(400.0, h12=1000.0, h13=1000.0, h14=1000.0, h15=1000.0, h16=1000.0)
    assert decide(cold, thr, WAIT, heat(sun_steady=True, full=True), coming).signal_switch_on


def test_a_sun_coming_too_late_to_finish_is_not_waited_for(cold, thr):
    # 900 W only from 14:00: 3 h 29 from there passes 17:00.
    late = sky(400.0, h14=900.0, h15=900.0, h16=900.0)
    assert sun_alone_start(late, at(11), timedelta(hours=3.5), at(17), thr) is None
    decision = decide(cold, thr, WAIT, heat(sun_steady=True), late)
    # Then the start that nets the most: the latest that still fits.
    assert "meilleur du soleil attendu vers 13:00" in decision.reason
    assert decide(replace(cold, now=at(13)), thr, WAIT, heat(sun_steady=True),
                  late).signal_switch_on


def test_the_wait_ends_when_the_forecast_degrades(cold, thr):
    coming = sky(400.0, h12=1000.0, h13=1000.0, h14=1000.0, h15=1000.0, h16=1000.0)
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


# -------------------------------------------------------------------- Rouge

LOCKED = water_load.Decision(False, False, "Rouge HP · aucune charge pilotée", "wait")


@pytest.fixture
def rouge(cold) -> water_load.Inputs:
    """11:00 on a Rouge day; the run is 3 h 29, the evening lasts until 22:00."""
    return replace(cold, tempo_color="Rouge", grid_smooth_w=-50.0)


def test_on_rouge_the_day_heat_is_left_to_the_owner(rouge, thr):
    # 08/12: even a battery that would cover both keeps the sun for the evening.
    decision = decide(replace(rouge, now=at(13)), thr, LOCKED, heat(usable_kwh=12.0),
                      sky(400.0))
    assert not decision.signal_switch_on and "manuelle" in decision.reason


def test_the_evening_is_counted_with_the_same_margin(rouge, thr):
    # The run takes 0.25 kW × 3.48 h × 1.1 = 0.96 kWh; the afternoon gives
    # back 0.4 kW × 2.52 h × 86 % = 0.87; the evening owes 2.5 kWh × 1.1 =
    # 2.75. 2.84 kWh in all: 2.7 is short, 2.9 is enough.
    assert not covers_the_peak(sky(400.0), at(11), timedelta(hours=3.48),
                               heat(usable_kwh=2.7), thr)
    assert covers_the_peak(sky(400.0), at(11), timedelta(hours=3.48),
                           heat(usable_kwh=2.9), thr)


def test_a_surplus_the_battery_cannot_hold_is_not_counted_for_the_evening(thr):
    # 5 kWh of afternoon surplus, but only 1 kWh of room: the evening's
    # 2.75 kWh cannot come out of it.
    big = sky(1650.0)
    assert covers_the_peak(big, at(11), timedelta(hours=2), heat(usable_kwh=1.0), thr)
    assert not covers_the_peak(big, at(11), timedelta(hours=2),
                               heat(usable_kwh=1.0, capacity_kwh=1.0), thr)


def test_on_rouge_a_full_battery_lets_the_sun_alone_heat(rouge, thr):
    # Full, steady, 900 W on the curve for the whole run, and measured: the
    # meter exports 900 W.
    ctx = heat(usable_kwh=12.0, full=True, sun_steady=True)
    decision = decide(replace(rouge, grid_smooth_w=-900.0), thr, LOCKED, ctx, sky(900.0))
    assert decision.signal_switch_on and "batterie pleine" in decision.reason


def test_on_rouge_the_sun_alone_goes_to_a_battery_not_full(rouge, thr):
    ctx = heat(usable_kwh=0.0, sun_steady=True, charging_w=850.0)
    assert not decide(rouge, thr, LOCKED, ctx, sky(900.0)).signal_switch_on


@pytest.mark.parametrize("ctx", [
    heat(usable_kwh=12.0, full=True, sun_steady=False, charging_w=850.0),  # not steady
    heat(usable_kwh=12.0, full=True, sun_steady=True, charging_w=300.0),   # not measured
])
def test_on_rouge_a_sun_that_is_not_sure_does_not(rouge, thr, ctx):
    assert not decide(rouge, thr, LOCKED, ctx, sky(900.0)).signal_switch_on


def test_on_rouge_the_curve_must_carry_the_whole_run(rouge, thr):
    ctx = heat(usable_kwh=12.0, full=True, sun_steady=True, charging_w=850.0)
    assert not decide(rouge, thr, LOCKED, ctx, sky(900.0, h13=300.0)).signal_switch_on


def test_on_rouge_too_late_is_too_late(rouge, thr):
    late = replace(rouge, now=at(14))
    decision = decide(late, thr, LOCKED, heat(usable_kwh=12.0), sky(400.0))
    assert not decision.signal_switch_on and "17:00" in decision.reason


def test_on_rouge_never_in_the_dark_nor_before_a_machine(rouge, thr):
    assert decide(rouge, thr, LOCKED, heat(usable_kwh=12.0, producing=False),
                  sky(400.0)) is LOCKED
    assert not decide(rouge, thr, LOCKED, heat(usable_kwh=12.0), sky(400.0),
                      reserve_w=1980.0).signal_switch_on


def test_on_rouge_a_cycle_past_its_hold_goes_on_only_if_the_evening_holds(rouge, thr):
    going = replace(rouge, now=at(14), signal_currently_on=True, signal_on_at=at(11, 30),
                    heater_power_w=650.0, tank_middle_c=50.0)
    assert decide(going, thr, LOCKED, heat(usable_kwh=8.0), sky(400.0)).signal_switch_on
    assert decide(going, thr, LOCKED, heat(usable_kwh=2.0), sky(400.0)) is LOCKED


def test_a_tank_two_degrees_short_is_worth_a_cycle():
    assert need_kwh(52.3, 54.5) == pytest.approx(1.6 + 0.07 * 2.2)


# ------------------------------------------------- short cycles on the boost


@pytest.fixture
def nearly(cold) -> water_load.Inputs:
    """15:30, the middle 2 °C short: a top-up, an hour on the boost — the
    last that ends half an hour before 17:00."""
    return replace(cold, now=at(15, 30), tank_middle_c=52.5)


def boosted(**kw) -> DayHeat:
    return heat(boost=True, **kw)


def test_a_short_cycle_lasts_half_an_hour_per_degree_45_min_at_least(nearly, thr):
    assert short_run(nearly, thr, boosted()) == timedelta(hours=1)
    assert short_run(replace(nearly, tank_middle_c=53.4), thr, boosted()) == timedelta(minutes=45)


def test_a_top_up_runs_on_the_boost_alone_for_a_length_decided_at_the_start(nearly, thr):
    decision = decide(nearly, thr, WAIT, boosted(), sky(400.0))
    assert (decision.signal_switch_on, decision.boost_mode_on) == (False, True)
    assert decision.boost_until == at(16, 30)


def test_a_measured_surplus_starts_a_top_up_on_the_boost_too(nearly, thr):
    decision = decide(nearly, thr, SUN, boosted(), sky(1500.0))
    assert (decision.signal_switch_on, decision.boost_until) == (False, at(16, 30))


def test_without_a_boost_to_drive_the_signal_cycle_stands(cold, thr):
    early = replace(cold, now=at(14), tank_middle_c=52.5)       # 2 h 32 end by 16:32
    assert decide(early, thr, SUN, heat(), sky(1500.0)) is SUN


def test_a_boost_somebody_else_set_is_not_taken_over(nearly, thr):
    assert short_run(replace(nearly, boost_currently_on=True), thr, boosted()) is None


def test_a_cold_tank_keeps_the_signal_cycle(due, thr):
    decision = decide(due, thr, WAIT, boosted(), sky(400.0))
    assert decision.signal_switch_on and decision.boost_until is None


def test_too_late_for_a_signal_cycle_the_boost_heats_until_the_deadline(cold, thr):
    late = replace(cold, now=at(15, 30))
    decision = decide(late, thr, WAIT, boosted(usable_kwh=6.0), sky(400.0))
    assert (decision.signal_switch_on, decision.boost_until) == (False, at(17))


def test_less_than_45_minutes_before_the_deadline_nothing_starts(cold, thr):
    decision = decide(replace(cold, now=at(16, 30)), thr, WAIT, boosted(), sky(400.0))
    assert not decision.boost_mode_on and "plus le temps" in decision.reason


def test_the_battery_must_cover_the_boost_s_draw(nearly, thr):
    # An hour at 1 kW with the margin, a 300 W deficit: 1.4 kWh wanted.
    decision = decide(nearly, thr, WAIT, boosted(usable_kwh=1.0), sky(-300.0))
    assert not decision.boost_mode_on and "insuffisants" in decision.reason


def test_a_short_cycle_is_held_to_its_end_whatever_the_brain_or_the_sky_say(nearly, thr):
    running = replace(nearly, now=at(15, 40), boost_until=at(16), boost_currently_on=True,
                      heater_power_w=1100.0)
    decision = decide(running, thr, WAIT, boosted(usable_kwh=0.0, sun_ratio=0.1), sky(-500.0))
    assert (decision.boost_mode_on, decision.boost_until) == (True, at(16))


def test_it_is_held_without_the_battery_s_side_too(nearly, thr):
    running = replace(nearly, now=at(15, 40), boost_until=at(16), boost_currently_on=True)
    assert decide(running, thr, WAIT, None, None).boost_mode_on


def test_the_boost_is_cut_at_the_planned_end(nearly, thr):
    over = replace(nearly, now=at(16), boost_until=at(16), boost_currently_on=True,
                   heater_power_w=1100.0)
    decision = decide(over, thr, WAIT, boosted(), sky(400.0))
    assert (decision.boost_mode_on, decision.boost_until) == (False, None)


def test_or_as_soon_as_the_tank_is_done_and_the_heat_pump_idle(nearly, thr):
    done = replace(nearly, now=at(15, 30), boost_until=at(16), boost_currently_on=True,
                   tank_middle_c=54.6, heater_power_w=5.0)
    assert not decide(done, thr, WAIT, boosted(), sky(400.0)).boost_mode_on


def test_a_tank_at_target_still_drawing_is_left_to_finish(nearly, thr):
    hot = replace(nearly, now=at(15, 30), boost_until=at(16), boost_currently_on=True,
                  tank_middle_c=54.6, heater_power_w=900.0)
    assert decide(hot, thr, WAIT, boosted(), sky(400.0)).boost_mode_on


def test_a_top_up_waits_for_its_window_like_any_start(nearly, thr):
    decision = decide(replace(nearly, now=at(11)), thr, WAIT, boosted(), sky(400.0))
    assert not decision.boost_mode_on and "15:30" in decision.reason


# ------------------------------------------- earliest when the battery won't fill


def test_a_winter_day_starts_at_the_first_window_the_sun_carries(cold, thr):
    """9 Dec 2026: the sun could not fill the battery; planned 14:45, it ended
    on the battery. The first window the sun carries alone is taken."""
    coming = sky(400.0, h12=1000.0, h13=1000.0, h14=1000.0, h15=1000.0, h16=1000.0)
    winter = heat(sun_steady=True, usable_kwh=3.0, capacity_kwh=12.9)
    decision = decide(cold, thr, WAIT, winter, coming)
    assert not decision.signal_switch_on and "soleil seul attendu vers 12:00" in decision.reason


def test_a_winter_day_starts_now_when_the_sun_carries_now(due, thr):
    now_on = sky(900.0)
    winter = heat(sun_steady=True, usable_kwh=3.0, capacity_kwh=12.9)
    assert decide(replace(due, now=at(10)), thr, SUN, winter, now_on) is SUN


def test_a_battery_the_sun_will_fill_still_stores_first(cold, thr):
    coming = sky(400.0, h12=1000.0, h13=1000.0, h14=1000.0, h15=1000.0, h16=1000.0)
    nearly = heat(sun_steady=True, usable_kwh=12.0, capacity_kwh=12.9)
    decision = decide(cold, thr, WAIT, nearly, coming)
    assert "soleil seul attendu vers 13:00" in decision.reason


def test_fills_today_unknown_without_the_battery_room():
    assert fills_today(sky(900.0), at(10), heat(capacity_kwh=None), 2.0) is None


def test_fills_today_counts_only_the_hours_in_surplus():
    deficit_evening = sky(1000.0, hours=range(10, 14))  # 4 kWh spare, then nothing
    assert (fills_today(deficit_evening, at(10), heat(usable_kwh=0.0, capacity_kwh=3.0), 0.5),
            fills_today(deficit_evening, at(10), heat(usable_kwh=0.0, capacity_kwh=4.0), 0.5)) \
        == (True, False)


def test_a_window_checked_against_the_signal_is_not_waited_for_with_margin(cold, thr):
    """900 W carries 650 W, not 650 W + 20 %: no sure window, no wait."""
    thin = sky(400.0, h12=900.0, h13=900.0, h14=900.0, h15=900.0, h16=900.0)
    assert decide(replace(cold, now=at(12)), thr, SUN, heat(sun_steady=True), thin) is SUN


def test_a_boost_cycle_is_planned_on_the_boosts_draw(thr):
    """1 kW for a boost: 1 100 W hours carry the signal, not the boost + 20 %."""
    mild = sky(1100.0)
    signal = planned_start(mild, at(10), timedelta(hours=1), at(17), thr, margin=1.2)
    boost = planned_start(mild, at(10), timedelta(hours=1), at(17), thr, draw_w=1000.0, margin=1.2)
    assert (signal[1], boost[1]) == (True, False)


# ------------------------------------------------------- return from holiday


def test_a_sunny_day_fills_a_cold_tank(thr):
    assert sun_fills(sky(1500.0), at(6), 35.0, thr) is True


def test_a_sun_too_weak_does_not_fill(thr):
    assert sun_fills(sky(500.0), at(6), 35.0, thr) is False


def test_a_sun_too_short_does_not_fill(thr):
    assert sun_fills(sky(1500.0, hours=range(12, 15)), at(6), 35.0, thr) is False


def test_an_unread_tank_is_not_trusted_to_the_sun(thr):
    assert sun_fills(sky(1500.0), at(6), None, thr) is False


def test_a_hot_tank_needs_no_sun(thr):
    assert sun_fills(sky(), at(6), 54.5, thr) is True


def test_the_return_day_starts_at_the_first_sun(cold, thr):
    """A battery the day fills anyway makes the heater wait; not that day."""
    morning = replace(cold, now=at(10))
    day, room = sky(3000.0), dict(usable_kwh=3.0, capacity_kwh=4.0)
    usual = decide(morning, thr, SUN, heat(**room), day)
    returning = decide(morning, thr, SUN, heat(**room, asap=True), day)
    assert (usual.signal_switch_on, returning.signal_switch_on) == (False, True)
