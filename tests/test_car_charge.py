"""The car's current on the nights the battery is charged.

The figures are those of the nights of 6 and 21 Dec 2026, when the owner set
the car to 20-21 A by hand: battery 3.7-3.9 kW, heater 1.13-1.29 kW.
"""

from datetime import datetime, timedelta, timezone

import pytest
from logic.car_charge import (
    CarInputs,
    CarLimits,
    CarRegulator,
    near_checkpoint,
    reads_low,
)

NIGHT = datetime(2026, 12, 21, 23, 0, tzinfo=timezone(timedelta(hours=1)))


def inputs(now=NIGHT, **kw) -> CarInputs:
    base = dict(grid_w=None, car_w=4500.0, battery_w=3800.0, battery_charging=True,
                battery_starts_at=None, heater_on=False, heater_waiting=False,
                heater_expected=False)
    return CarInputs(now=now, **(base | kw))


def held(regulator, minutes, now=NIGHT, **kw):
    """The order after the same readings for a while."""
    for step in range(minutes * 2 + 1):
        order = regulator.order(inputs(now + timedelta(seconds=30 * step), **kw))
    return order


def test_the_battery_charging_leaves_the_car_what_the_owner_set_by_hand():
    assert CarRegulator().order(inputs()).amps == 20


def test_the_heater_takes_its_share_from_the_car():
    assert CarRegulator().order(inputs(heater_on=True)).amps == 14


@pytest.mark.parametrize("heater", [True, False])
def test_car_and_battery_never_pass_the_budget(heater):
    limits = CarLimits()
    order = held(CarRegulator(), 15, battery_w=3943.0, heater_on=heater)
    assert order.amps * limits.volts + 3943 + (limits.heater_w if heater else 0) <= 8500


def test_a_full_battery_gives_the_car_its_full_current():
    assert CarRegulator().order(inputs(battery_charging=False, battery_w=20.0)).amps == 32


def test_the_battery_s_room_is_made_before_its_charge():
    order = CarRegulator().order(inputs(battery_charging=False, battery_w=0.0,
                                        battery_starts_at=NIGHT + timedelta(minutes=4)))
    assert order.amps == 20


def test_a_charge_far_away_takes_nothing_yet():
    order = CarRegulator().order(inputs(battery_charging=False, battery_w=0.0,
                                        battery_starts_at=NIGHT + timedelta(hours=2)))
    assert order.amps == 32


def test_a_charge_that_starts_slowly_keeps_its_room():
    assert held(CarRegulator(), 5, battery_w=600.0).amps == 20


def test_a_battery_tapering_near_the_top_frees_the_car():
    assert held(CarRegulator(), 25, battery_w=1500.0).amps == 31


def test_an_unread_battery_keeps_its_room():
    assert held(CarRegulator(), 25, battery_w=None).amps == 20


def test_room_is_made_before_a_heater_that_will_start():
    at = NIGHT.replace(hour=0, minute=56)
    assert CarRegulator().order(inputs(at, heater_expected=True)).amps == 14
    assert CarRegulator().order(inputs(at, heater_expected=False)).amps == 20


def test_a_heater_held_back_for_lack_of_room_gets_it():
    assert CarRegulator().order(inputs(heater_waiting=True)).amps == 14


def test_the_whole_house_stays_under_the_subscription():
    # The clim at 2 kW and the dishwasher together, on top of the battery.
    order = held(CarRegulator(), 2, grid_w=4500 + 3950 + 4000, battery_w=3950.0)
    assert order.amps == int((11000 - 7950) / 225)


def test_a_short_peak_does_not_move_the_car():
    regulator = CarRegulator()
    held(regulator, 2, grid_w=8800.0)
    peak = regulator.order(inputs(NIGHT + timedelta(minutes=2, seconds=20), grid_w=11300.0))
    assert peak.amps == 20


def test_well_past_the_subscription_there_is_no_waiting():
    regulator = CarRegulator()
    held(regulator, 2, grid_w=8800.0)
    order = regulator.order(inputs(NIGHT + timedelta(minutes=2, seconds=20), grid_w=12500.0))
    assert order.amps < 20


def test_without_a_dishwasher_the_car_uses_the_whole_subscription():
    # 500 W of house: 11000 - 3950 - 500 (150 W of the battery still to come).
    order = held(CarRegulator(), 2, grid_w=4500 + 3800 + 500, dishwasher=False)
    assert order.amps == int((6550 - 450) / 225)


def test_without_a_dishwasher_the_heater_s_start_is_still_awaited():
    order = held(CarRegulator(), 2, grid_w=4500 + 3800 + 500, dishwasher=False,
                 heater_on=True, heater_w=0.0)
    assert order.amps == int((6550 - 450 - 1300) / 225)


def test_without_a_dishwasher_small_moves_of_the_house_send_no_order():
    regulator, asked = CarRegulator(), set()
    for step in range(60):
        now = NIGHT + timedelta(seconds=30 * step)
        house = 500 if step % 10 < 5 else 800
        order = regulator.order(inputs(now, grid_w=4500 + 3800 + house, dishwasher=False))
        asked.add(regulator.settled(now, order, 26.0))
    assert asked == {26}


def test_without_a_dishwasher_an_unread_meter_keeps_the_margin():
    assert held(CarRegulator(), 2, dishwasher=False).amps == 20


def test_never_below_what_a_car_charges_at():
    assert held(CarRegulator(), 2, grid_w=16000.0).amps == 5


def test_less_is_asked_at_once():
    regulator = CarRegulator()
    assert regulator.settled(NIGHT, regulator.order(inputs()), 32.0) == 18


def test_more_is_asked_once_it_has_held():
    regulator = CarRegulator()
    free = dict(battery_charging=False, battery_w=0.0)
    asked = []
    for step in range(22):
        now = NIGHT + timedelta(seconds=30 * step)
        asked.append(regulator.settled(now, regulator.order(inputs(now, **free)), 18.0))
    assert asked[:19] == [18] * 19 and asked[-1] == 32


@pytest.mark.parametrize("battery_w", [3700.0, 3943.0, 4100.0])
def test_the_battery_s_ripples_send_no_order(battery_w):
    regulator = CarRegulator()
    for step in range(60):
        now = NIGHT + timedelta(seconds=30 * step)
        asked = regulator.settled(now, regulator.order(inputs(now, battery_w=battery_w)), 18.0)
    assert asked == 18


@pytest.mark.parametrize("free, level", [(40, 32), (31, 26), (20, 18), (14, 13), (7, 5), (3, 5)])
def test_the_current_goes_to_the_level_below(free, level):
    assert CarRegulator()._level(free) == level


@pytest.mark.parametrize("hour, minute, near", [
    (0, 54, False), (0, 55, True), (1, 6, True), (1, 7, False), (3, 26, True)])
def test_the_heater_s_checkpoints(hour, minute, near):
    assert near_checkpoint(NIGHT.replace(hour=hour, minute=minute)) is near


@pytest.mark.parametrize("car_w, amps, stale", [
    (7100.0, 16.0, True), (4500.0, 20.0, False), (1200.0, 20.0, False), (None, 16.0, False)])
def test_an_old_reading_of_the_car_is_recognised(car_w, amps, stale):
    assert reads_low(car_w, amps, CarLimits()) is stale
