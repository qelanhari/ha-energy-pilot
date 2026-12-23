"""Wiring of the car: silent by day, by default and on ordinary nights; on the
eve of a Rouge day it follows the battery's charge, and gives back the full
current afterwards."""

import pytest

pytest.importorskip("pytest_homeassistant")

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from test_battery_setup import (  # noqa: F401 — fixtures included
    AC_IN,
    AC_OUT,
    DRIVEN,
    METERED,
    NEXT,
    SLOT_ON,
    battery_ok,
    battery_of,
    ess_as_found,
    eve,
    with_time,
    written,
)
from test_router_setup import CONTACTOR, HC, MIDDLE, run, sunny_noon
from test_setup import GRID, entity_id, power, setup_entry

from custom_components.appliance_watch.car_manager import EVENT_CAR
from custom_components.appliance_watch.const import (
    CONF_CAR_AMPS,
    CONF_CAR_POWER,
    CONF_CAR_REFRESH,
    DOMAIN,
)

AMPS = "number.voiture_amperes"
BORNE = "sensor.borne_puissance"
REFRESH = "button.voiture_relire"
CAR = DRIVEN | METERED | {CONF_CAR_AMPS: AMPS, CONF_CAR_POWER: BORNE, CONF_CAR_REFRESH: REFRESH}


def car_of(hass, entry):
    return hass.data[DOMAIN][entry.entry_id].car


def battery_draws(hass, watts: float) -> None:
    power(hass, AC_IN, watts + 5000)
    power(hass, AC_OUT, 5000)


async def night(hass, tomorrow: str = "Rouge", soc: str = "20", amps: str = "32"):
    """23:00, the car charging, the battery low."""
    await hass.config.async_set_time_zone("Europe/Paris")
    sunny_noon(hass, export_w=-8000)
    hass.states.async_set("sun.sun", "below_horizon")
    hass.states.async_set(HC, "on")
    hass.states.async_set(NEXT, tomorrow)
    hass.states.async_set(MIDDLE, "54")
    battery_ok(hass, soc)
    ess_as_found(hass)
    battery_draws(hass, 0)
    hass.states.async_set(AMPS, amps, {"min": 0, "max": 32})
    power(hass, BORNE, 7.1, unit="kW")
    calls = await with_time(hass)
    entry = await setup_entry(hass, CAR)
    await battery_of(hass, entry).async_set_driving(True)
    return entry, calls[2]


async def test_off_by_default_the_current_is_shown_and_nothing_is_sent(hass, eve):
    entry, sent = await night(hass)
    await run(hass, eve, minutes=5)
    assert hass.states.get(entity_id(hass, entry, "voiture_courant_voulu")).state == "18"
    assert written(sent, AMPS) == []


async def test_on_the_eve_of_rouge_the_car_makes_room_then_gets_it_back(hass, eve):
    entry, sent = await night(hass)
    await car_of(hass, entry).async_set_driving(True)
    await run(hass, eve, minutes=2)
    assert hass.states.get(SLOT_ON).state == "on" and written(sent, AMPS) == [18]

    battery_draws(hass, 3800)
    power(hass, BORNE, 4.5, unit="kW")
    await run(hass, eve, minutes=30)
    assert written(sent, AMPS) == [18]           # steady: one order, not one a tick

    hass.states.async_set(CONTACTOR, "on")
    await run(hass, eve, minutes=2)
    assert written(sent, AMPS)[:2] == [18, 13]

    hass.states.async_set(CONTACTOR, "off")
    battery_ok(hass, "100")
    battery_draws(hass, 0)
    await run(hass, eve, minutes=20)
    assert written(sent, AMPS)[-1] == 32


async def test_an_ordinary_night_leaves_the_car_alone(hass, eve):
    entry, sent = await night(hass, tomorrow="Bleu", amps="24")
    await car_of(hass, entry).async_set_driving(True)
    await run(hass, eve, minutes=20)
    assert written(sent, AMPS) == []


async def test_a_current_left_low_is_given_back_another_night(hass, eve):
    entry, sent = await night(hass, tomorrow="Bleu", amps="14")
    car = car_of(hass, entry)
    await car.async_set_driving(True)
    car._lowered = True
    await run(hass, eve, minutes=5)
    hass.states.async_set(AMPS, "10", {"min": 0, "max": 32})   # then the owner's choice
    await run(hass, eve, minutes=5)
    assert written(sent, AMPS) == [32]


async def test_without_a_dishwasher_the_car_goes_higher_for_that_night_only(hass, eve):
    entry, sent = await night(hass)
    car = car_of(hass, entry)
    await car.async_set_driving(True)
    await car.async_set_dishwasher(False)
    battery_draws(hass, 3800)
    power(hass, GRID, 7100 + 3800 + 300)
    await run(hass, eve, minutes=5)
    assert written(sent, AMPS)== [26]              # 28 A free
    eve.tick(24 * 3600)
    assert car.dishwasher_expected


async def test_an_old_reading_is_refreshed_before_any_order(hass, eve):
    pressed = []
    assert await async_setup_component(hass, "button", {})
    hass.states.async_set(REFRESH, "unknown")
    entry, sent = await night(hass, amps="16")

    async def press(call):
        pressed.append(call.data["entity_id"])
        hass.states.async_set(AMPS, "32", {"min": 0, "max": 32})
    hass.services.async_register("button", "press", press)
    await car_of(hass, entry).async_set_driving(True)
    await run(hass, eve, minutes=2)
    assert pressed == [REFRESH] and written(sent, AMPS) == [18]


@pytest.mark.parametrize("unread", [True, False])
async def test_a_car_that_does_not_answer_is_tried_again_and_told_once(hass, eve, unread):
    entry, _ = await night(hass)
    told: list = []
    hass.bus.async_listen(EVENT_CAR, callback(lambda event: told.append(event.data["type"])))
    if unread:
        hass.states.async_set(AMPS, "unavailable")
    else:
        async def refuse(call):
            raise HomeAssistantError("hors de portée")
        hass.services.async_register("number", "set_value", refuse)
    await car_of(hass, entry).async_set_driving(True)
    await run(hass, eve, minutes=20)
    assert told == ["injoignable"]


async def test_driving_and_the_current_to_give_back_survive_a_restart(hass, eve):
    entry, _ = await night(hass)
    await car_of(hass, entry).async_set_driving(True)
    await run(hass, eve, minutes=2)
    assert await hass.config_entries.async_reload(entry.entry_id)
    car = car_of(hass, entry)
    assert (car.driving, car._lowered) == (True, True)


async def test_unconfigured_the_car_does_not_appear(hass):
    battery_ok(hass)
    entry = await setup_entry(hass, DRIVEN)
    assert entity_id(hass, entry, "voiture_courant_voulu") is None
