"""Wiring of the clim planner: it reads, plans and shows — and writes nothing."""

from datetime import datetime, time, timedelta

import pytest

pytest.importorskip("pytest_homeassistant")

from homeassistant.util import dt as dt_util
from homeassistant.core import ServiceCall, ServiceResponse, SupportsResponse
from test_battery_setup import BATTERY, NEXT, battery_ok
from test_router_setup import ROUTER, TEMPO, mocked, run, sunny_noon
from test_setup import DATA, entity_id, setup_entry

from custom_components.appliance_watch.const import (
    CONF_CHLOE_WORK,
    CONF_CLIM_MODE,
    CONF_GUEST,
    CONF_HOLIDAY_TODAY,
    CONF_PEOPLE,
    CONF_PLACE_CALENDARS,
    CONF_WOOSMAP_KEY,
    CONF_SALON_WINDOWS,
    CONF_PRESENCE,
    CONF_TEMPO_NEXT,
    CONF_TRIP_CALENDAR,
    CONF_ZONE_BUREAU,
    CONF_ZONE_KIDS,
    CONF_ZONE_SALON,
    DOMAIN,
)
from custom_components.appliance_watch.logic.solar_curve import Sky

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


async def test_the_guest_mode_makes_the_bureau_a_bedroom(hass, tuesday_noon):
    await hass.config.async_set_time_zone("Europe/Paris")
    tuesday_noon.move_to("2026-12-08 21:00:00+00:00")
    bureau, guest = "climate.zone_control_bureau", "input_boolean.mode_invite"
    house(hass)
    hass.states.async_set(bureau, "off", {"temperature": 19, "current_temperature": 19})
    hass.states.async_set(guest, "off")
    calendar(hass, [])
    entry = await setup_entry(hass, {**PLANNED, CONF_ZONE_BUREAU: bureau, CONF_GUEST: guest})
    await run(hass, tuesday_noon, 1)
    planner = hass.data[DOMAIN][entry.entry_id].planner
    assert planner.plans[bureau].now.target_c is None
    hass.states.async_set(guest, "on")
    await run(hass, tuesday_noon, 1)
    assert planner.plans[bureau].now.target_c == 19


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


async def _away_battery(hass, freezer, tomorrow: str, soc: str = "26"):
    """23:00 in the middle of the stay, the battery's plan with it."""
    await hass.config.async_set_time_zone("Europe/Paris")
    sunny_noon(hass, export_w=-200)
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    hass.states.async_set("sun.sun", "below_horizon")
    hass.states.async_set(TEMPO, "Bleu")
    hass.states.async_set(NEXT, tomorrow)
    battery_ok(hass, soc)
    calendar(hass, [], (AWAY,))
    await mocked(hass)
    freezer.move_to("2026-12-08 22:00:00+00:00")
    entry = await setup_entry(hass, {**ROUTER, **BATTERY, **PLANNED, CONF_TEMPO_NEXT: NEXT,
                                     CONF_TRIP_CALENDAR: COMMUN})
    battery = hass.data[DOMAIN][entry.entry_id].battery
    curve = {dt_util.as_local(dt_util.utcnow()).replace(minute=0) + timedelta(hours=h): 0.0
             for h in range(48)}
    battery.router.memory.sky.house_w = [600.0] * 24
    for h in (23, 0, 1, 2, 3, 4, 5):
        battery.router.memory.sky.house_w[h] = 180.0
    battery.router.sky = battery.router.memory.sky.sky(curve)
    return battery


@pytest.mark.parametrize("tomorrow, mode, target", [
    ("Rouge", "grid_charge", 50.0), ("Bleu", "hold", 35.0)])
async def test_away_the_battery_night_is_the_empty_house_s(hass, tuesday_noon,
                                                         tomorrow, mode, target):
    battery = await _away_battery(hass, tuesday_noon, tomorrow)
    battery.warmed_hours = frozenset()
    battery._plan(dt_util.now())
    assert battery.vacation_night is True
    assert (battery.order.mode, battery.order.soc_pct) == (mode, target)


async def test_away_no_order_before_the_clim_is_planned(hass, tuesday_noon):
    battery = await _away_battery(hass, tuesday_noon, "Rouge")
    battery.order, battery.warmed_hours = None, None
    battery._plan(dt_util.now())
    assert battery.order is None


async def test_the_clim_plan_gives_the_battery_its_warmed_hours(hass, tuesday_noon):
    battery = await _away_battery(hass, tuesday_noon, "Bleu")
    stale = dt_util.now().replace(minute=0, second=0, microsecond=0) + timedelta(days=9)
    battery.warmed_hours = frozenset({stale})
    await run(hass, tuesday_noon, 1)
    assert stale not in battery.warmed_hours


async def test_away_the_idle_clim_survives_a_reload(hass, tuesday_noon):
    battery = await _away_battery(hass, tuesday_noon, "Bleu")
    battery.clim_idle_w = 150.0
    entry = battery.entry
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id].battery.clim_idle_w == pytest.approx(150.0, abs=2)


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


HOLIDAY = "sensor.vacances_scolaires_aujourd_hui"


async def forced_school_day(hass, tuesday_noon):
    house(hass)
    hass.states.async_set(HOLIDAY, "En vacances")
    calendar(hass, [])
    entry = await setup_entry(hass, {**PLANNED, CONF_HOLIDAY_TODAY: HOLIDAY})
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": entity_id(hass, entry, "climat_journee"), "option": "ecole"},
        blocking=True)
    return entry


async def test_a_school_day_by_hand_beats_the_holidays(hass, tuesday_noon):
    entry = await forced_school_day(hass, tuesday_noon)
    await run(hass, tuesday_noon, 1)
    planner = hass.data[DOMAIN][entry.entry_id].planner
    assert planner.occupancy.school_day(planner.occupancy.now.date()) is True


async def test_the_forced_day_survives_a_reload(hass, tuesday_noon):
    entry = await forced_school_day(hass, tuesday_noon)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, entry, "climat_journee")).state == "ecole"


async def test_the_forced_day_ends_at_midnight(hass, tuesday_noon):
    entry = await forced_school_day(hass, tuesday_noon)
    tuesday_noon.move_to("2026-12-09 12:00:00+00:00")  # the next day, US/Pacific
    await run(hass, tuesday_noon, 1)
    planner = hass.data[DOMAIN][entry.entry_id].planner
    assert planner.occupancy.inputs.holiday_today is True


async def test_someone_home_cancels_the_trip(hass, tuesday_noon):
    """Back early, or still packing: the house is lived in."""
    house(hass)
    calendar(hass, [], (AWAY,))
    entry = await setup_entry(hass, {**PLANNED, CONF_TRIP_CALENDAR: COMMUN})
    await run(hass, tuesday_noon, 1)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert (coordinator.planner.away, coordinator.router.vacation,
            coordinator.battery.vacation_night) == (False, False, False)


@pytest.mark.parametrize("utc, solar_only, returning", [
    ("2026-12-14 20:30:00+00:00", True, False),   # 21:30, the eve
    ("2026-12-14 21:30:00+00:00", False, True),   # 22:30, the eve
    ("2026-12-15 11:00:00+00:00", False, True),   # the last day
    ("2026-12-15 17:30:00+00:00", False, False),  # 18:30, past the return
])
async def test_hot_water_comes_back_the_night_before(hass, tuesday_noon, utc,
                                                    solar_only, returning):
    await hass.config.async_set_time_zone("Europe/Paris")
    tuesday_noon.move_to(utc)
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    calendar(hass, [], (AWAY,))
    entry = await setup_entry(hass, {**PLANNED, CONF_TRIP_CALENDAR: COMMUN})
    await run(hass, tuesday_noon, 1)
    router = hass.data[DOMAIN][entry.entry_id].router
    assert (router.vacation, router.return_at is not None) == (solar_only, returning)


TIMED = {"start": "2026-12-08T13:00:00+01:00", "end": "2026-12-15T16:00:00+01:00",
         "summary": "Vacances Belambra"}


@pytest.mark.parametrize("utc, away", [
    ("2026-12-08 11:30:00+00:00", False),  # 12:30, before the departure
    ("2026-12-08 12:30:00+00:00", True),
    ("2026-12-15 14:30:00+00:00", True),   # 15:30
    ("2026-12-15 15:30:00+00:00", False),  # 16:30, past the return
])
async def test_an_event_with_hours_is_followed(hass, tuesday_noon, utc, away):
    await hass.config.async_set_time_zone("Europe/Paris")
    tuesday_noon.move_to(utc)
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    calendar(hass, [], (TIMED,))
    entry = await setup_entry(hass, {**PLANNED, CONF_TRIP_CALENDAR: COMMUN})
    await run(hass, tuesday_noon, 1)
    assert hass.data[DOMAIN][entry.entry_id].planner.away is away


async def timed_stay(hass, freezer, utc: str, **extra):
    await hass.config.async_set_time_zone("Europe/Paris")
    freezer.move_to(utc)
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    calendar(hass, [], (TIMED,))
    entry = await setup_entry(hass, {**PLANNED, CONF_TRIP_CALENDAR: COMMUN, **extra})
    await run(hass, freezer, 1)
    return hass.data[DOMAIN][entry.entry_id]


async def test_the_departure_hour_holds_for_the_water_too(hass, tuesday_noon):
    coordinator = await timed_stay(hass, tuesday_noon, "2026-12-08 11:30:00+00:00")
    assert coordinator.router.vacation is False


async def test_the_return_day_serves_the_tank_before_the_battery(hass, tuesday_noon):
    coordinator = await timed_stay(hass, tuesday_noon, "2026-12-15 11:00:00+00:00")
    assert (coordinator.router.return_at.isoformat(), coordinator.planner.away,
            coordinator.battery.vacation) == ("2026-12-15T16:00:00+01:00", True, False)


@pytest.mark.parametrize("tank, back, fills", [
    ("40", "16:00", True), ("40", "12:00", False), ("40", "03:00", False),
    ("unavailable", "16:00", False)])
async def test_the_return_days_sun_must_come_before_we_are_back(
        hass, tuesday_noon, tank, back, fills):
    """Sun on the 15th only, 10:00 to 16:00."""
    coordinator = await timed_stay(hass, tuesday_noon, "2026-12-15 00:00:00+00:00",
                                   water_tank_middle_entity="sensor.milieu")
    hass.states.async_set("sensor.milieu", tank)
    router, day = coordinator.router, dt_util.now().replace(hour=0, minute=0, second=0,
                                                            microsecond=0)
    router.return_at = datetime.combine(day, time.fromisoformat(back), tzinfo=day.tzinfo)
    router.sky = Sky(curve={day.replace(hour=h): 3000.0 for h in range(10, 16)},
                     house_w=tuple([300.0] * 24))
    assert router._return_sun_fills(router.water_thresholds()) is fills


async def test_the_return_day_heats_at_the_first_sun(hass, tuesday_noon):
    battery_ok(hass)
    coordinator = await timed_stay(hass, tuesday_noon, "2026-12-15 11:00:00+00:00", **BATTERY)
    coordinator.battery.driving = True
    heat = coordinator.battery.observe(dt_util.utcnow()).day_heat
    assert heat is not None and heat.asap


async def test_far_away_the_calendar_still_says_when_we_are_back(hass, tuesday_noon):
    """Beyond 100 km the stay had no end: the return was not preheated."""
    tuesday_noon.move_to("2026-12-15 08:00:00+00:00")
    for person in (Q, C):
        place(hass, person, "not_home", **FAR_AWAY)
    coordinator = await timed_stay(hass, tuesday_noon, "2026-12-15 08:00:00+00:00",
                                   **{CONF_PEOPLE: [Q, C]})
    planner = coordinator.planner
    warm = [step for step in planner.plans[SALON].steps if (step.want.target_c or 0) >= 19]
    assert planner.far and warm


async def test_the_hours_survive_a_reload(hass, tuesday_noon):
    await hass.config.async_set_time_zone("Europe/Paris")
    house(hass)
    calendar(hass, [], (TIMED,))
    entry = await setup_entry(hass, {**PLANNED, CONF_TRIP_CALENDAR: COMMUN})
    await run(hass, tuesday_noon, 1)
    trip = hass.data[DOMAIN][entry.entry_id].planner.trip
    hass.services.async_remove("calendar", "get_events")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id].planner.trip == trip
    state = hass.states.get(entity_id(hass, entry, "climat_vacances"))
    assert (state.attributes["du"], state.attributes["retour"]) == (
        "2026-12-08 13:00", "2026-12-15 16:00")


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


async def restarted(hass, freezer, window: str | None, minutes: int) -> list[ServiceCall]:
    """The entry reloads, the salon off and its window reading ``window``."""
    entry, written = await driven(hass, freezer)
    hass.states.async_set(SALON, "off", {"temperature": 22, "current_temperature": 18})
    if window is None:
        hass.states.async_remove(WINDOW)
    else:
        hass.states.async_set(WINDOW, window)
    written.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await run(hass, freezer, minutes)
    return [c for c in written if c.data["entity_id"] == SALON]


@pytest.mark.parametrize("window", ["unavailable", None])
async def test_a_restart_heats_nothing_before_the_windows_are_read(hass, tuesday_noon, window):
    assert await restarted(hass, tuesday_noon, window, 5) == []


async def test_a_dead_window_sensor_does_not_cost_the_heating(hass, tuesday_noon):
    assert await restarted(hass, tuesday_noon, "unavailable", 12)


async def test_a_restart_with_the_windows_shut_heats(hass, tuesday_noon):
    assert await restarted(hass, tuesday_noon, "off", 3)


def cuts(written) -> list[ServiceCall]:
    return [c for c in written if c.data["entity_id"] == SALON
            and c.data.get("hvac_mode") == "off"]


async def aired(hass, freezer, start: str, *, open_min: int):
    """The salon heats at ``start``, then its window opens for ``open_min``."""
    freezer.move_to(start)
    _, written = await driven(hass, freezer)
    await run(hass, freezer, 6)  # the first write settles
    hass.states.async_set(WINDOW, "on")
    await run(hass, freezer, open_min)
    hass.states.async_set(WINDOW, "off")
    return written


async def test_airing_on_the_cleaners_morning_cuts_the_salon(hass, freezer):
    assert cuts(await aired(hass, freezer, "2026-12-08 09:00:00+00:00", open_min=8))


async def test_airing_before_she_is_due_cuts_too(hass, freezer):
    """29 Dec: windows opened at 8:42, she is due at 9:00."""
    assert cuts(await aired(hass, freezer, "2026-12-08 07:30:00+00:00", open_min=8))


async def test_a_door_walked_through_cuts_nothing(hass, freezer):
    assert not cuts(await aired(hass, freezer, "2026-12-08 09:00:00+00:00", open_min=1))


@pytest.mark.parametrize("start", ["2026-12-08 13:00:00+00:00", "2026-12-09 09:00:00+00:00"])
async def test_airing_outside_her_morning_cuts_nothing(hass, freezer, start):
    assert not cuts(await aired(hass, freezer, start, open_min=8))


async def test_driving_survives_a_reload(hass, tuesday_noon):
    entry, _ = await driven(hass, tuesday_noon)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id].driver.driving is True


async def switch(hass, entry, key: str, service: str) -> None:
    await hass.services.async_call("switch", service,
                                   {"entity_id": entity_id(hass, entry, key)}, blocking=True)


async def salon_released(hass, freezer):
    """Malo driven, the salon left out before anything is written."""
    await hass.config.async_set_time_zone("Europe/Paris")
    house(hass)
    hass.states.async_set(MASTER, "heat")
    calendar(hass, [])
    written = writes(hass)
    entry = await setup_entry(hass, DRIVEN)
    await switch(hass, entry, "pilotage_piece_salon", "turn_off")
    await switch(hass, entry, "pilotage_clim", "turn_on")
    await run(hass, freezer, 2)
    return entry, written


async def test_every_room_is_driven_by_default(hass, tuesday_noon):
    entry, _ = await driven(hass, tuesday_noon)
    assert {hass.states.get(entity_id(hass, entry, f"pilotage_piece_{room}")).state
            for room in ("salon", "chambre_malo")} == {"on"}


async def test_only_the_released_room_is_left_alone(hass, tuesday_noon):
    _, written = await salon_released(hass, tuesday_noon)
    assert {c.data["entity_id"] for c in written} == {MALO}


async def test_the_plan_shows_the_released_room(hass, tuesday_noon):
    entry, _ = await salon_released(hass, tuesday_noon)
    driver = hass.data[DOMAIN][entry.entry_id].driver
    assert driver.status[SALON] == "hors pilotage"


async def test_a_released_room_survives_a_reload(hass, tuesday_noon):
    entry, _ = await salon_released(hass, tuesday_noon)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, entry, "pilotage_piece_salon")).state == "off"


async def test_a_room_taken_back_returns_to_the_plan_at_once(hass, tuesday_noon):
    entry, written = await salon_released(hass, tuesday_noon)
    hass.states.async_set(SALON, "auto", {"temperature": 25})
    await switch(hass, entry, "pilotage_piece_salon", "turn_on")
    await run(hass, tuesday_noon, 2)
    assert SALON in {c.data["entity_id"] for c in written}


async def test_driving_resumed_forgets_what_changed_meanwhile(hass, tuesday_noon):
    entry, written = await driven(hass, tuesday_noon)
    await switch(hass, entry, "pilotage_clim", "turn_off")
    written.clear()
    hass.states.async_set(SALON, "auto", {"temperature": 25})
    await switch(hass, entry, "pilotage_clim", "turn_on")
    await run(hass, tuesday_noon, 8)
    assert SALON in {c.data["entity_id"] for c in written}


Q, C = "person.tankou", "person.chloe"
FAR_AWAY = {"latitude": 45.76, "longitude": 4.84}  # ~250 km off the test home


def place(hass, person: str, zone: str, **where) -> None:
    hass.states.async_set(person, zone, where)


async def located(hass, freezer, people: dict, **extra):
    await hass.config.async_set_time_zone("Europe/Paris")
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    for person, (zone, where) in people.items():
        place(hass, person, zone, **where)
    calendar(hass, [])
    entry = await setup_entry(hass, {**PLANNED, CONF_PEOPLE: [Q, C], **extra})
    await run(hass, freezer, 2)
    return hass.data[DOMAIN][entry.entry_id].planner


def near(hass) -> dict:
    lat, lon = hass.config.latitude, hass.config.longitude
    return {"latitude": lat + 0.03, "longitude": lon}  # ~3 km


async def test_everyone_far_puts_the_house_on_holiday(hass, tuesday_noon):
    planner = await located(hass, tuesday_noon, {Q: ("not_home", FAR_AWAY),
                                                 C: ("not_home", FAR_AWAY)})
    assert (planner.far, planner.away, planner.water_vacation) == (True, True, False)


async def test_one_of_us_at_the_shops_is_near(hass, tuesday_noon):
    tuesday_noon.move_to("2026-12-08 08:00:00+00:00")  # 09:00, before Chloé's work
    hass.states.async_set("zone.carrefour", "0", {"friendly_name": "Carrefour",
                                                  "icon": "mdi:cart"})
    planner = await located(hass, tuesday_noon, {Q: ("not_home", FAR_AWAY),
                                                 C: ("Carrefour", near(hass))})
    assert (planner.near, planner.far, planner.occupancy.inputs.near) == (True, False, "course")


async def test_one_unread_is_never_far(hass, tuesday_noon):
    planner = await located(hass, tuesday_noon, {Q: ("not_home", FAR_AWAY),
                                                 C: ("unavailable", {})})
    assert planner.far is False


async def test_close_during_a_stay_means_coming_back(hass, tuesday_noon):
    planner = await located(hass, tuesday_noon, {Q: ("not_home", near(hass)),
                                                 C: ("not_home", FAR_AWAY)})
    await planner.async_set_vacation_mode("on")
    planner._observe_house(dt_util.utcnow())
    assert planner.away is False


def north(hass, km: float) -> dict:
    return {"latitude": hass.config.latitude + km / 111.2,
            "longitude": hass.config.longitude}


async def moved_during_a_stay(hass, freezer, km: float):
    """Both 322 km away on holiday, then one of us ``km`` from home."""
    planner = await located(hass, freezer, {Q: ("not_home", north(hass, 322)),
                                            C: ("not_home", north(hass, 322))})
    await planner.async_set_vacation_mode("on")
    place(hass, Q, "not_home", **north(hass, km))
    await run(hass, freezer, 3)
    return planner


async def test_an_outing_during_a_stay_warms_nothing(hass, tuesday_noon):
    planner = await moved_during_a_stay(hass, tuesday_noon, 317)
    assert (planner.where.arriving(dt_util.now()) is not None,
            planner.occupancy.inputs.arriving) == (True, None)


async def test_the_way_back_during_a_stay_is_seen(hass, tuesday_noon):
    planner = await moved_during_a_stay(hass, tuesday_noon, 265)
    assert planner.occupancy.inputs.arriving is not None


async def test_where_we_slept_is_kept_across_a_restart(hass, tuesday_noon):
    planner = await moved_during_a_stay(hass, tuesday_noon, 322)
    planner.where.tracks[Q].slept_km = 322.0
    await planner.async_flush()
    planner.where.tracks.clear()
    await planner.async_load()
    assert planner.where.slept() == {Q: 322.0}


async def test_leaving_a_place_asks_woosmap(hass, tuesday_noon, aioclient_mock):
    aioclient_mock.get("https://api.woosmap.com/distance/route/json", json={
        "status": "OK", "routes": [{"legs": [{"duration": {"value": 1500}}]}]})
    hass.states.async_set("zone.parents_chloe", "0", {"friendly_name": "Parents Chloé",
                                                      "icon": "mdi:home-heart"})
    planner = await located(hass, tuesday_noon,
                            {Q: ("not_home", FAR_AWAY), C: ("Parents Chloé", near(hass))},
                            **{CONF_WOOSMAP_KEY: "secret"})
    hass.states.async_set(C, "not_home", near(hass))
    await run(hass, tuesday_noon, 2)
    assert planner.where.arriving(dt_util.now()) is not None


SPORT = "calendar.sport"
NEARBY = "https://api.woosmap.com/localities/nearby"
GEOCODE = "https://api.woosmap.com/localities/geocode"
ROUTE = "https://api.woosmap.com/distance/route/json"


async def test_a_stop_outside_the_zones_is_looked_up(hass, tuesday_noon, aioclient_mock):
    aioclient_mock.get(NEARBY, json={"results": [
        {"name": "Boulangerie", "types": ["point_of_interest", "business.shop.bakery"],
         "geometry": {"location": {"lat": hass.config.latitude + 0.03,
                                   "lng": hass.config.longitude}}}],
        "pagination": {"previous_page": None, "next_page": None}})
    planner = await located(hass, tuesday_noon, {Q: ("not_home", FAR_AWAY),
                                                 C: ("not_home", near(hass))},
                            **{CONF_WOOSMAP_KEY: "secret"})
    await run(hass, tuesday_noon, 12)
    stop = planner.places.stops[C]
    assert (stop.poi.name, stop.poi.kind) == ("Boulangerie", "course")


async def test_at_an_activity_the_return_is_its_end_plus_the_drive(hass, tuesday_noon,
                                                                    aioclient_mock):
    """Tuesday 12:00, hand until 13:00 at the hall, 20 min home: back 13:20."""
    await hass.config.async_set_time_zone("Europe/Paris")
    hall = {"latitude": hass.config.latitude + 0.05, "longitude": hass.config.longitude}
    aioclient_mock.get(GEOCODE, json={"results": [{"formatted_address": "Halle",
        "geometry": {"location": {"lat": hall["latitude"], "lng": hall["longitude"]}}}]})
    aioclient_mock.get(ROUTE, json={"status": "OK", "routes": [
        {"legs": [{"duration": {"value": 1200}}]}]})

    async def get_events(call: ServiceCall) -> ServiceResponse:
        if call.data["entity_id"] == SPORT:
            return {SPORT: {"events": [{"start": "2026-12-08T11:00:00+01:00",
                                        "end": "2026-12-08T13:00:00+01:00",
                                        "summary": "Hand", "location": "Halle, Prades"}]}}
        return {call.data["entity_id"]: {"events": []}}
    hass.services.async_register("calendar", "get_events", get_events,
                                 supports_response=SupportsResponse.ONLY)
    house(hass)
    hass.states.async_set(PRESENCE, "off")
    hass.states.async_set(Q, "not_home", hall)
    hass.states.async_set(C, "not_home", hall)
    entry = await setup_entry(hass, {**PLANNED, CONF_PEOPLE: [Q, C],
                                     CONF_PLACE_CALENDARS: [SPORT], CONF_WOOSMAP_KEY: "secret"})
    await run(hass, tuesday_noon, 3)
    planner = hass.data[DOMAIN][entry.entry_id].planner
    assert f"{planner.expected:%H:%M}" == "13:20"
