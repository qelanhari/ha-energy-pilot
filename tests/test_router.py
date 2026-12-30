"""The router: priorities, and getting out of the way of humans.

What is tested here is only what the router adds — the two brains have their
own suites. Namely: that the pump no longer claims watts the water heater has
just taken, and that a cycle a human started is kept out of reach of a decision
that cannot be walked back.
"""

import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

from logic.router import (
    HEATING_W,
    Allocation,
    PoolGrid,
    RunningAppliance,
    appliance_reserve_w,
    has_priority,
    heating_done,
    on_charge,
    pool_yield_w,
    route,
    summary,
)

# The module default is the 800 W nameplate; production injects the measured
# 650 W draw, and every figure below is read against that.
HEATER_W = 650.0


@pytest.fixture
def router_thr(thr):
    return replace(thr, heater_nominal_w=HEATER_W)


def allocate(grid_w, water_inputs, water_thr, pool_inputs, pool_thr,
             running=None) -> Allocation:
    return route(grid_w, water_inputs, water_thr, pool_inputs, pool_thr, running)


# ---------------------------------------------------------------------------
# Priority: the same watts cannot be spent twice
# ---------------------------------------------------------------------------


def test_the_pump_sees_the_grid_the_water_heater_leaves_behind(
    base_inputs, router_thr, pool_inputs, pool_thr
):
    """The whole point. 1 100 W of surplus pays for the heater, not for both.

    Run on the same reading, each brain would find 1 100 W of room: the heater
    takes 650 W and the pump steps up 340 W, and the meter ends up importing.
    """
    grid = -1100.0
    water = replace(base_inputs, grid_smooth_w=grid, tank_middle_c=45.0,
                    energy_needed_kwh=2.0)
    allocation = allocate(grid, water, router_thr,
                          replace(pool_inputs, water_temp_c=26.0), pool_thr)

    assert allocation.water.signal_switch_on is True
    assert allocation.claimed_by_water_w == pytest.approx(HEATER_W)
    # The pump is handed −1100 + 650 = −450 W, which no longer pays for the
    # 340 W step up to v2 with its 200 W margin.
    assert allocation.grid_for_pool_w == pytest.approx(-450.0)
    assert allocation.pool.target_speed == 1


def test_with_enough_sun_both_get_served(base_inputs, router_thr, pool_inputs, pool_thr):
    grid = -2500.0
    water = replace(base_inputs, grid_smooth_w=grid, tank_middle_c=45.0,
                    energy_needed_kwh=2.0)
    allocation = allocate(grid, water, router_thr,
                          replace(pool_inputs, water_temp_c=26.0), pool_thr)

    assert allocation.water.signal_switch_on is True
    assert allocation.pool.target_speed >= 2


def test_a_heater_already_running_claims_nothing_more(
    base_inputs, router_thr, pool_inputs, pool_thr
):
    """Its draw is already in the meter reading; counting it twice would idle
    the pump against surplus that exists."""
    grid = -900.0
    water = replace(base_inputs, grid_smooth_w=grid, heater_power_w=HEATER_W,
                    signal_currently_on=True,
                    signal_on_at=base_inputs.now - _minutes(30))
    allocation = allocate(grid, water, router_thr,
                          replace(pool_inputs, water_temp_c=26.0), pool_thr)

    assert allocation.claimed_by_water_w == pytest.approx(0.0)
    assert allocation.grid_for_pool_w == pytest.approx(grid)


def _minutes(n):
    from datetime import timedelta
    return timedelta(minutes=n)


# ---------------------------------------------------------------------------
# Machines come first, until their last heating
# ---------------------------------------------------------------------------


def test_a_dishwasher_still_to_heat_blocks_a_two_hour_commitment(
    base_inputs, router_thr, pool_inputs, pool_thr
):
    """1 100 W of surplus with a dishwasher between heats is not 1 100 W of
    surplus: its next 2 kW heating must find it free."""
    grid = -1100.0
    water = replace(base_inputs, grid_smooth_w=grid, tank_middle_c=45.0,
                    energy_needed_kwh=2.0)
    running = [RunningAppliance("lave_vaisselle")]

    without = allocate(grid, water, router_thr, pool_inputs, pool_thr)
    with_it = allocate(grid, water, router_thr, pool_inputs, pool_thr, running)

    assert without.water.signal_switch_on is True
    assert with_it.water.signal_switch_on is False
    assert with_it.appliance_reserve_w == pytest.approx(HEATING_W["lave_vaisselle"])


def test_past_its_last_heating_it_steps_aside(
    base_inputs, router_thr, pool_inputs, pool_thr
):
    grid = -1100.0
    water = replace(base_inputs, grid_smooth_w=grid, tank_middle_c=45.0,
                    energy_needed_kwh=2.0)
    done = [RunningAppliance("lave_vaisselle", heating_done=True)]
    allocation = allocate(grid, water, router_thr, pool_inputs, pool_thr, done)
    assert allocation.water.signal_switch_on is True


def test_it_does_not_break_a_cycle_already_under_way(
    base_inputs, router_thr, pool_inputs, pool_thr
):
    """The contactor cannot be opened before two hours anyway."""
    grid = -900.0
    water = replace(base_inputs, grid_smooth_w=grid, heater_power_w=HEATER_W,
                    signal_currently_on=True,
                    signal_on_at=base_inputs.now - _minutes(30))
    allocation = allocate(grid, water, router_thr, pool_inputs, pool_thr,
                          [RunningAppliance("lave_vaisselle")])

    assert allocation.water.signal_switch_on is True


def test_the_pump_may_use_the_sun_while_a_machine_waits_or_pauses(
    base_inputs, router_thr, pool_inputs, pool_thr
):
    """It stops in seconds: it is not held back, it makes way when one heats."""
    grid = -1500.0
    water = replace(base_inputs, grid_smooth_w=grid, tank_middle_c=52.0)
    pool = replace(pool_inputs, water_temp_c=26.0)
    busy = allocate(grid, water, router_thr, pool, pool_thr,
                    [RunningAppliance("lave_vaisselle"),
                     RunningAppliance("lave_linge", waiting=True)])
    assert busy.pool.target_speed >= 2


@pytest.mark.parametrize(("machine", "priority"), [
    (RunningAppliance("lave_vaisselle"), True),
    (RunningAppliance("lave_vaisselle", heating_done=True), False),
    (RunningAppliance("lave_linge", waiting=True), False)])
def test_only_a_machine_under_way_and_still_to_heat_has_priority(machine, priority):
    assert has_priority(machine) is priority


def test_what_is_already_on_the_meter_is_not_reserved_twice():
    heating = RunningAppliance("lave_vaisselle", drawing_w=1900.0)
    assert heating.reserve_w == pytest.approx(80.0)


def test_two_machines_reserve_the_sum():
    running = [RunningAppliance("lave_vaisselle"), RunningAppliance("lave_linge")]
    assert appliance_reserve_w(running) == pytest.approx(
        HEATING_W["lave_vaisselle"] + HEATING_W["lave_linge"])


def test_the_washer_owes_its_measured_heating():
    assert RunningAppliance("lave_linge").reserve_w == pytest.approx(2109.0)


def test_the_dryer_owes_its_learned_draw_to_the_end():
    assert RunningAppliance("seche_linge", mean_draw_w=1850.0).reserve_w == 1850.0


def test_an_unknown_machine_still_owes_something():
    assert RunningAppliance("inconnu").reserve_w > 0


def test_nothing_running_reserves_nothing():
    assert appliance_reserve_w([]) == 0.0


def test_the_reserve_fades_over_the_last_minutes():
    dishwasher = RunningAppliance("lave_vaisselle", remaining_min=5.0)
    assert dishwasher.reserve_w == pytest.approx(990.0)


@pytest.mark.parametrize("left", [None, 0.0, -3.0, 30.0])
def test_unknown_late_or_distant_ends_keep_the_whole_reserve(left):
    machine = RunningAppliance("lave_vaisselle", remaining_min=left)
    assert machine.reserve_w == HEATING_W["lave_vaisselle"]


def test_an_armed_washer_does_not_fade():
    assert RunningAppliance("lave_linge", waiting=True, remaining_min=2.0).reserve_w == 2109.0


@pytest.mark.parametrize(("stage", "done"), [
    ("lavage", False), ("detection", False), ("vapeur", False), (None, False),
    ("rincage", True), ("essorage", True)])
def test_the_washer_s_heating_ends_with_its_wash(stage, done):
    assert heating_done("lave_linge", stage=stage) is done


@pytest.mark.parametrize(("heats", "expected", "now", "done"), [
    (2, 2, False, True), (2, 2, True, False), (1, 2, False, False), (5, None, False, False)])
def test_the_dishwasher_s_last_heating_is_its_usual_count(heats, expected, now, done):
    assert heating_done("lave_vaisselle", heats=heats, expected_heats=expected,
                        heating_now=now) is done


def test_the_dryer_heats_to_the_end():
    assert heating_done("seche_linge") is False


# ---------------------------------------------------------------------------
# The pump borrows above v1; the heater outranks it
# ---------------------------------------------------------------------------


def test_a_pump_at_v2_no_longer_keeps_the_heater_off(
    base_inputs, router_thr, pool_inputs, pool_thr
):
    """700 W of export with the pump at v2 is 1 040 W the heater may count on."""
    grid = -700.0
    water = replace(base_inputs, grid_smooth_w=grid, tank_middle_c=45.0,
                    energy_needed_kwh=2.0)
    pool = replace(pool_inputs, pump_speed=2, water_temp_c=26.0)
    allocation = allocate(grid, water, router_thr, pool, pool_thr)

    assert allocation.water.signal_switch_on is True
    # Still exporting with both running: the pump keeps v2 within its hysteresis.
    assert allocation.grid_for_pool_w == pytest.approx(-50.0)
    assert allocation.pool.target_speed <= 2


def test_when_the_heater_needs_them_the_pump_hands_them_back(
    base_inputs, router_thr, pool_inputs, pool_thr
):
    grid = -600.0
    water = replace(base_inputs, grid_smooth_w=grid, tank_middle_c=45.0,
                    energy_needed_kwh=2.0)
    pool = replace(pool_inputs, pump_speed=2, water_temp_c=26.0)
    allocation = allocate(grid, water, router_thr, pool, pool_thr)

    assert allocation.water.signal_switch_on is True
    assert allocation.pool.target_speed == 1


def test_a_speed_set_by_hand_is_not_borrowed(pool_inputs):
    assert pool_yield_w(replace(pool_inputs, pump_speed=3, mode="v3")) == 0.0


@pytest.mark.parametrize(("speed", "watts"), [(0, 0.0), (1, 0.0), (2, 480.0), (3, 900.0)])
def test_the_pump_yields_its_draw_above_v1(pool_inputs, speed, watts):
    assert pool_yield_w(replace(pool_inputs, pump_speed=speed)) == pytest.approx(watts)


def test_in_winter_the_pump_yields_all_of_v1(pool_inputs):
    """Cold water: v1 runs on the sun alone, so its watts are the heater's."""
    winter = replace(pool_inputs, water_temp_c=9.0)
    assert pool_yield_w(winter) == pytest.approx(200.0)


def test_at_night_the_winter_pump_yields_nothing(pool_inputs):
    night = replace(pool_inputs, water_temp_c=9.0, daylight=False)
    assert pool_yield_w(night) == 0.0


def test_19_11_the_heater_starts_on_what_the_winter_pump_borrows(
    base_inputs, router_thr, pool_inputs, pool_thr
):
    """10:40, 779 W exported with the pump at v1: short of 650 + 200 W alone."""
    grid = -779.0
    water = replace(base_inputs, grid_smooth_w=grid, tank_middle_c=39.8,
                    energy_needed_kwh=3.78, solar_usable_hold_kwh=1.09)
    pool = replace(pool_inputs, water_temp_c=9.0)
    thr = replace(router_thr, heater_nominal_w=650.0)
    allocation = allocate(grid, water, thr, pool, pool_thr)

    assert allocation.water.signal_switch_on is True
    # Both fit: the meter still exports ~130 W, the pump keeps its v1.
    assert allocation.grid_for_pool_w == pytest.approx(-129.0)


def _stir_owed(pool_inputs, **kw):
    """Winter, v1 on the sun, the day's stir still to run."""
    return replace(pool_inputs, water_temp_c=9.0, pump_speed=1, season="hiver",
                   stirred_today_min=0.0, **kw)


def _heating(base_inputs, t0):
    return replace(base_inputs, signal_currently_on=True, signal_on_at=t0,
                   heater_power_w=622.0, grid_smooth_w=-670.0)


def test_06_12_the_pump_does_not_step_up_on_a_surplus_the_heater_just_took(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    """11:19:55, a minute after the heater started: the smoothed grid still
    showed 670 W exported, the meter 100 W. The pump went to v2 (680 W)."""
    allocation = route(-670.0, _heating(base_inputs, t0), router_thr,
                       _stir_owed(pool_inputs, now=t0), pool_thr, grid_now_w=-100.0)

    assert allocation.pool.target_speed == 1


def test_the_pump_steps_up_once_the_live_meter_agrees(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    allocation = route(-900.0, _heating(base_inputs, t0), router_thr,
                       _stir_owed(pool_inputs, now=t0), pool_thr, grid_now_w=-850.0)

    assert allocation.pool.target_speed >= 2


def test_a_cloud_on_the_live_meter_does_not_stop_the_pump(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    allocation = route(-300.0, _heating(base_inputs, t0), router_thr,
                       _stir_owed(pool_inputs, now=t0), pool_thr, grid_now_w=400.0)

    assert allocation.pool.target_speed == 1


def test_with_a_battery_storing_the_router_reports_the_pump_s_day(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    done = replace(_stir_owed(pool_inputs, now=t0), stirred_today_min=30.0,
                   filtered_today_min=125.0)
    allocation = route(-900.0, replace(base_inputs, grid_smooth_w=-900.0), router_thr,
                       done, pool_thr, battery_full=False)

    assert allocation.pool.target_speed == 0
    assert allocation.pool_status.needed_min == 120.0


# ---------------------------------------------------------------------------
# On holiday the battery is first — but the pump's day goes ahead of its charge
# ---------------------------------------------------------------------------

# Measured, away: 1 250 W into the battery, the grid pinned at −45 W.
PINNED_W = -45.0
CHARGING_W = 1250.0


def _away(base_inputs, **kw):
    """A tank worth heating, on holiday: on a real surplus only."""
    return replace(base_inputs, vacation=True, grid_smooth_w=PINNED_W, tank_middle_c=45.0,
                   energy_needed_kwh=2.0, **kw)


def _winter(pool_inputs, speed: int, **kw):
    """A winter day with its stir still owed, the pump at ``speed``."""
    return replace(_stir_owed(pool_inputs, **kw), pump_speed=speed)


def _holiday(base_inputs, thr, pool, pool_thr, *, bare_w, first_w=PINNED_W,
             now_w=None) -> Allocation:
    """The battery first, the meter without it handed over for the pump."""
    bare = PoolGrid(bare_w, bare_w if now_w is None else now_w)
    return route(first_w, _away(base_inputs), thr, pool, pool_thr,
                 battery_full=False, grid_now_w=first_w, bare=bare, away=True)


def test_29_12_on_holiday_the_stir_runs_on_the_sun_that_charges_the_battery(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    pool = _winter(pool_inputs, 0, now=t0)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr,
                          bare_w=PINNED_W - CHARGING_W)

    assert allocation.pool.target_speed == 2
    assert allocation.pool_status.source == "solaire"
    assert allocation.grid_for_pool_w == pytest.approx(PINNED_W - CHARGING_W)
    assert allocation.pool_on_charge is True


def test_without_that_meter_the_holiday_keeps_the_pump_behind_the_battery(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    """A Rouge peak hour, or a full battery: the battery manager hands none."""
    pool = _winter(pool_inputs, 0, now=t0)
    allocation = route(PINNED_W, _away(base_inputs), router_thr, pool, pool_thr,
                       battery_full=False, grid_now_w=PINNED_W, away=True)

    assert allocation.pool.target_speed == 0
    assert "vacances" in allocation.pool_status.waiting
    assert allocation.pool_on_charge is False


def test_the_stir_is_v2_and_no_more_while_the_battery_stores(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    pool = _winter(pool_inputs, 0, now=t0)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr, bare_w=-3000.0)

    assert (allocation.pool.target_speed, allocation.pool.enter_v3) == (2, False)


@pytest.mark.parametrize(("bare_w", "speed"), [
    (-900.0, 2),      # 680 W and the 200 W margin
    (-800.0, 1),      # short of v2: the filtration, as on any other day
    (-300.0, 0),      # short of v1 and its margin
    (300.0, 0),       # the battery discharging is a draw, not a surplus
])
def test_it_starts_only_on_a_charge_that_pays_for_it(
    base_inputs, router_thr, pool_inputs, pool_thr, t0, bare_w, speed
):
    pool = _winter(pool_inputs, 0, now=t0)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr, bare_w=bare_w,
                          first_w=max(bare_w, PINNED_W))

    assert allocation.pool.target_speed == speed


def test_the_step_up_waits_for_the_live_meter_without_the_battery(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    pool = _winter(pool_inputs, 0, now=t0)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr,
                          bare_w=PINNED_W - CHARGING_W, now_w=-100.0)

    assert allocation.pool.target_speed == 0


def test_under_way_the_stir_holds_within_the_hysteresis_of_the_same_meter(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    """v2 took 680 of the 1 250 W; a cloud leaves 0 W of charge: still no draw."""
    pool = _winter(pool_inputs, 2, now=t0)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr, bare_w=PINNED_W)

    assert allocation.pool.target_speed == 2


@pytest.mark.parametrize(("bare_w", "speed"), [
    (120.0, 1),       # 120 W out of the battery at v2: v1 fits in the sun left
    (600.0, 0),       # not even v1: nothing runs on the battery
])
def test_when_the_sun_fades_the_pump_steps_down_rather_than_run_on_the_battery(
    base_inputs, router_thr, pool_inputs, pool_thr, t0, bare_w, speed
):
    pool = _winter(pool_inputs, 2, now=t0)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr, bare_w=bare_w,
                          first_w=bare_w)

    assert allocation.pool.target_speed == speed
    assert allocation.pool_status.source != "batterie"


def test_the_stir_done_the_filtration_goes_on_at_v1_on_the_same_sun(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    pool = replace(_winter(pool_inputs, 2, now=t0), stirred_today_min=30.0,
                   filtered_today_min=30.0)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr, bare_w=-615.0)

    assert allocation.pool.target_speed == 1


def test_the_owed_filtration_starts_at_v1_on_the_charge(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    pool = replace(_winter(pool_inputs, 0, now=t0), stirred_today_min=30.0)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr,
                          bare_w=PINNED_W - CHARGING_W)

    assert allocation.pool.target_speed == 1


def test_the_day_s_need_covered_the_pump_stops_and_the_battery_takes_the_sun(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    pool = replace(_winter(pool_inputs, 1, now=t0), stirred_today_min=30.0,
                   filtered_today_min=125.0)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr, bare_w=-1000.0)

    assert allocation.pool.target_speed == 0
    assert "batterie" in allocation.pool.reason


@pytest.mark.parametrize("speed", [1, 2])
def test_a_pump_off_the_charge_is_nothing_the_heater_can_claim(
    base_inputs, router_thr, pool_inputs, pool_thr, t0, speed
):
    """Stopped, its watts go back into the battery: the heater sees what it
    saw with the pump off, and stays off."""
    running = _winter(pool_inputs, speed, now=t0)
    allocation = _holiday(base_inputs, router_thr, running, pool_thr, bare_w=-615.0)
    stopped = _holiday(base_inputs, router_thr, replace(running, pump_speed=0),
                       pool_thr, bare_w=-615.0)

    assert allocation.pool_yield_w == 0.0
    assert allocation.water == stopped.water
    assert allocation.water.signal_switch_on is False


def test_even_a_charge_that_would_pay_for_the_heater_does_not_start_it(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    pool = _winter(pool_inputs, 0, now=t0)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr, bare_w=-3000.0)

    assert allocation.water.signal_switch_on is False
    assert allocation.claimed_by_water_w == 0.0


@pytest.mark.parametrize(("colour", "speed"), [("Rouge", 0), (None, 2), ("Blanc", 2)])
def test_the_colour_weighs_as_on_any_other_day(
    base_inputs, router_thr, pool_inputs, pool_thr, t0, colour, speed
):
    """Rouge stops the winter pump all day; unread is not Rouge for the sun."""
    pool = _winter(pool_inputs, 0, now=t0, tempo_color=colour)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr,
                          bare_w=PINNED_W - CHARGING_W)

    assert allocation.pool.target_speed == speed


def test_a_meter_not_fed_yet_starts_nothing(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    pool = _winter(pool_inputs, 0, now=t0)
    allocation = route(PINNED_W, _away(base_inputs), router_thr, pool, pool_thr,
                       battery_full=False, bare=PoolGrid(None, -1295.0), away=True)

    assert allocation.pool.target_speed == 0


def test_a_meter_unread_for_a_tick_does_not_stop_a_pump_under_way(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    pool = _winter(pool_inputs, 2, now=t0)
    allocation = route(PINNED_W, _away(base_inputs), router_thr, pool, pool_thr,
                       battery_full=False, bare=PoolGrid(None, None), away=True)

    assert (allocation.pool.target_speed, allocation.pool_yield_w) == (2, 0.0)


def test_at_night_the_off_peak_top_up_is_untouched(
    base_inputs, router_thr, pool_inputs, pool_thr, t0
):
    """05:35, the stir still owed: on the off-peak grid, whatever the battery."""
    night = t0.replace(hour=5, minute=35)
    pool = _winter(pool_inputs, 0, now=night, daylight=False, is_hc=True,
                      filtered_today_min=120.0)
    usual = route(300.0, _away(base_inputs), router_thr, pool, pool_thr, battery_full=False)
    allocation = _holiday(base_inputs, router_thr, pool, pool_thr, bare_w=-2000.0,
                          first_w=300.0)

    assert allocation.pool == usual.pool
    assert (allocation.pool.target_speed, allocation.pool_on_charge) == (2, False)


def test_summer_and_a_speed_set_by_hand_stay_behind_the_battery(pool_inputs, pool_thr):
    bare = PoolGrid(-1295.0, -1295.0)
    assert on_charge(replace(pool_inputs, pump_speed=2), pool_thr, bare) is False
    by_hand = replace(pool_inputs, pump_speed=2, water_temp_c=9.0, mode="v2")
    assert on_charge(by_hand, pool_thr, bare) is False


def test_off_holiday_a_winter_v2_is_still_the_heater_s(pool_inputs, pool_thr):
    winter = replace(pool_inputs, pump_speed=2, water_temp_c=9.0)
    assert pool_yield_w(winter, pool_thr) == pytest.approx(680.0)
    assert pool_yield_w(winter, pool_thr, PoolGrid(-615.0, -615.0)) == 0.0


# ---------------------------------------------------------------------------
# Readability of the outcome
# ---------------------------------------------------------------------------


def test_the_summary_names_what_took_the_surplus(
    base_inputs, router_thr, pool_inputs, pool_thr
):
    grid = -3500.0
    water = replace(base_inputs, grid_smooth_w=grid, tank_middle_c=45.0,
                    energy_needed_kwh=2.0)
    line = summary(allocate(grid, water, router_thr,
                            replace(pool_inputs, water_temp_c=26.0), pool_thr,
                            [RunningAppliance("lave_vaisselle")]))
    assert "chauffe-eau" in line and "piscine" in line and "appareils" in line
