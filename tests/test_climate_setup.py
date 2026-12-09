"""Wiring of the clim planner: it reads, plans and shows — and writes nothing."""

from datetime import time

import pytest

pytest.importorskip("pytest_homeassistant")

from homeassistant.core import ServiceCall, ServiceResponse, SupportsResponse
from test_router_setup import run
from test_setup import DATA, entity_id, setup_entry

from custom_components.appliance_watch.const import (
    CONF_CHLOE_WORK,
    CONF_CLIM_MODE,
    CONF_DISTANCES,
    CONF_SALON_WINDOWS,
    CONF_PRESENCE,
    CONF_TRIP_CALENDAR,
    CONF_ZONE_KIDS,
    CONF_ZONE_SALON,
    DOMAIN,
)

SALON = "climate.zone_control_salon"
MALO = "climate.zone_control_chambre_malo"
PRESENCE = "input_boolean.presence"
WORK = "calendar.travail_chloe"
PLANNED = {**DATA, CONF_ZONE_SALON: SALON, CONF_ZONE_KIDS: [MALO],
           CONF_PRESENCE: PRESENCE, CONF_CHLOE_WORK: WORK}


def house(hass) -> None:
    for zone in (SALON, MALO):
        hass.states.async_set(zone, "auto", {"temperature": 19, "current_temperature": 18.5,
                                             "hvac_action": "idle"})
    hass.states.async_set(PRESENCE, "on")


COMMUN = "calendar.commun"
AWAY = {"start": "2026-12-05", "end": "2026-12-16", "summary": "Vacances Saint Sauves"}


def calendar(hass, calls: list[ServiceCall], trips: tuple[dict, ...] = ()) -> None:
    async def get_events(call: ServiceCall) -> ServiceResponse:
        calls.append(call)
        if call.data["entity_id"] == COMMUN:
            return {COMMUN: {"events": [*trips, {"start": "2026-12-08", "end": "2026-12-09",
                                                 "summary": "Vacances chloé"}]}}
        return {WORK: {"events": [{"start": "2026-12-08T10:30:00+01:00",
                                   "end": "2026-12-08T18:00:00+01:00",
                                   "summary": "Travail"}]}}
    hass.services.async_register("calendar", "get_events", get_events,
                                 supports_response=SupportsResponse.ONLY)


@pytest.fixture
def tuesday_noon(freezer):
    freezer.move_to("2026-12-08 11:00:00+00:00")
    return freezer


async def test_unconfigured_nothing_appears(hass):
    entry = await setup_entry(hass, DATA)
    assert entity_id(hass, entry, "climat_plan_clim") is None


async def test_plan_reads_the_calendar_and_shows_the_kids_return(hass, tuesday_noon):
    """Chloé until 18:00 in Paris: the children are back at the late bound."""
    await hass.config.async_set_time_zone("Europe/Paris")
    calls: list[ServiceCall] = []
    house(hass)
    calendar(hass, calls)
    entry = await setup_entry(hass, PLANNED)
    await run(hass, tuesday_noon, 1)
    state = hass.states.get(entity_id(hass, entry, "climat_plan_clim"))
    assert (calls, state.attributes["retour_enfants"]) != ([], None)
    assert state.attributes["retour_enfants"] == "18:30"


async def test_nothing_is_written_to_the_clim(hass, tuesday_noon):
    house(hass)
    calendar(hass, [])
    written: list[ServiceCall] = []
    for service in ("set_temperature", "set_hvac_mode", "turn_on", "turn_off"):
        hass.services.async_register("climate", service, written.append)
    await setup_entry(hass, PLANNED)
    await run(hass, tuesday_noon, 5)
    assert written == []


async def test_a_setting_survives_a_reload(hass, tuesday_noon):
    house(hass)
    calendar(hass, [])
    entry = await setup_entry(hass, PLANNED)
    await hass.data[DOMAIN][entry.entry_id].planner.async_set("kids_back_early", time(16, 30))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id].planner.settings.kids_back_early == time(16, 30)


async def test_a_trip_in_the_calendar_puts_the_house_on_holiday(hass, tuesday_noon):
    await hass.config.async_set_time_zone("Europe/Paris")
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    calendar(hass, [], (AWAY,))
    entry = await setup_entry(hass, {**PLANNED, CONF_TRIP_CALENDAR: COMMUN})
    await run(hass, tuesday_noon, 1)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    state = hass.states.get(entity_id(hass, entry, "climat_vacances"))
    assert (state.state, state.attributes["retour"], coordinator.router.vacation,
            coordinator.battery.vacation) == ("on", "2026-12-15 18:00", True, True)


async def test_chloes_days_off_are_not_a_trip(hass, tuesday_noon):
    house(hass)
    calendar(hass, [])
    entry = await setup_entry(hass, {**PLANNED, CONF_TRIP_CALENDAR: COMMUN})
    await run(hass, tuesday_noon, 1)
    assert hass.states.get(entity_id(hass, entry, "climat_vacances")).state == "off"


async def test_holiday_mode_by_hand_survives_a_reload(hass, tuesday_noon):
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    calendar(hass, [])
    entry = await setup_entry(hass, PLANNED)
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": entity_id(hass, entry, "climat_mode_vacances"), "option": "on"},
        blocking=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await run(hass, tuesday_noon, 1)
    assert hass.data[DOMAIN][entry.entry_id].router.vacation is True


async def test_someone_home_cancels_the_trip(hass, tuesday_noon):
    """Back early, or still packing: the house is lived in."""
    house(hass)
    calendar(hass, [], (AWAY,))
    entry = await setup_entry(hass, {**PLANNED, CONF_TRIP_CALENDAR: COMMUN})
    await run(hass, tuesday_noon, 1)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert (coordinator.planner.away, coordinator.router.vacation,
            coordinator.battery.vacation_night) == (False, False, False)


async def test_an_unreadable_calendar_keeps_the_trip(hass, tuesday_noon):
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    calendar(hass, [], (AWAY,))
    entry = await setup_entry(hass, {**PLANNED, CONF_TRIP_CALENDAR: COMMUN})
    await run(hass, tuesday_noon, 1)
    planner = hass.data[DOMAIN][entry.entry_id].planner
    hass.services.async_remove("calendar", "get_events")
    planner._events_at = None
    await run(hass, tuesday_noon, 1)
    assert planner.away is True


MASTER = "climate.zone_control"
WINDOW = "binary_sensor.porte_fenetre_salon"
DRIVEN = {**PLANNED, CONF_CLIM_MODE: MASTER, CONF_SALON_WINDOWS: [WINDOW]}


def writes(hass) -> list[ServiceCall]:
    written: list[ServiceCall] = []
    for service in ("set_temperature", "set_hvac_mode"):
        hass.services.async_register("climate", service, written.append)
    return written


async def driven(hass, freezer, *, master: str = "heat", window: str = "off"):
    await hass.config.async_set_time_zone("Europe/Paris")
    house(hass)
    hass.states.async_set(MASTER, master)
    hass.states.async_set(WINDOW, window)
    calendar(hass, [])
    written = writes(hass)
    entry = await setup_entry(hass, DRIVEN)
    switch = entity_id(hass, entry, "pilotage_clim")
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    await run(hass, freezer, 2)
    return entry, written


async def test_driving_is_off_until_turned_on(hass, tuesday_noon):
    entry = await setup_entry(hass, DRIVEN)
    assert hass.states.get(entity_id(hass, entry, "pilotage_clim")).state == "off"


async def test_driving_writes_the_plan(hass, tuesday_noon):
    """Tuesday noon, Chloé at work: the salon on its 20 °C."""
    _, written = await driven(hass, tuesday_noon)
    assert {(c.data["entity_id"], c.data.get("temperature")) for c in written
            if c.service == "set_temperature"} >= {(SALON, 20.0)}


async def test_nothing_is_written_while_the_master_does_not_heat(hass, tuesday_noon):
    _, written = await driven(hass, tuesday_noon, master="cool")
    assert written == []


async def test_an_open_window_keeps_the_salon_untouched(hass, tuesday_noon):
    _, written = await driven(hass, tuesday_noon, window="on")
    assert [c for c in written if c.data["entity_id"] == SALON] == []


async def test_driving_survives_a_reload(hass, tuesday_noon):
    entry, _ = await driven(hass, tuesday_noon)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id].driver.driving is True


DIST_Q, DIST_C = "sensor.maison_tankou_distance", "sensor.maison_chloe_distance"


async def test_everyone_far_puts_the_house_on_holiday(hass, tuesday_noon):
    await hass.config.async_set_time_zone("Europe/Paris")
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    for d in (DIST_Q, DIST_C):
        hass.states.async_set(d, "320000", {"unit_of_measurement": "m"})
    calendar(hass, [])
    entry = await setup_entry(hass, {**PLANNED, CONF_DISTANCES: [DIST_Q, DIST_C]})
    await run(hass, tuesday_noon, 2)
    planner = hass.data[DOMAIN][entry.entry_id].planner
    assert (planner.far, planner.away, planner.water_vacation) == (True, True, False)


async def test_one_of_us_at_the_shops_is_no_holiday(hass, tuesday_noon):
    await hass.config.async_set_time_zone("Europe/Paris")
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    hass.states.async_set(DIST_Q, "320000", {"unit_of_measurement": "m"})
    hass.states.async_set(DIST_C, "3000", {"unit_of_measurement": "m"})
    calendar(hass, [])
    entry = await setup_entry(hass, {**PLANNED, CONF_DISTANCES: [DIST_Q, DIST_C]})
    await run(hass, tuesday_noon, 2)
    assert hass.data[DOMAIN][entry.entry_id].planner.far is False
