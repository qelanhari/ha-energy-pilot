"""Wiring of the battery and the clim: read, learned, advised — and driven
only through the ESS levers, only while its switch is on.

The judgement is tested on the pure modules; what matters here is that the
right entities are read, that nothing appears unconfigured, that an alarm or
an unread SoC withholds every plan, and that the eve of a Rouge day says so.
"""

import pytest

pytest.importorskip("pytest_homeassistant")

from homeassistant.core import callback
from pytest_homeassistant.common import MockConfigEntry
from test_router_setup import (
    BOOST,
    MIDDLE,
    CONTACTOR,
    HC,
    POOL_WATER,
    ROUTER,
    SPEED,
    TEMPO,
    _Integration,
    mocked,
    run,
    sunny_noon,
)
from test_setup import DATA, SOLAR, entity_id, power, setup_entry

from custom_components.appliance_watch.battery_manager import EVENT_BATTERY
from custom_components.appliance_watch.const import (
    CONF_BATT_AC_POWER_IN,
    CONF_BATT_AC_POWER_OUT,
    CONF_BATT_ALARMS,
    CONF_BATT_CONNECTED,
    CONF_BATT_SOC,
    CONF_ESS_SETPOINT,
    CONF_ESS_SLOT_DURATION,
    CONF_ESS_SLOT_ENABLED,
    CONF_ESS_SLOT_SOC,
    CONF_ESS_SLOT_START,
    CONF_SOLAR,
    CONF_CLIM_MODE,
    CONF_CLIM_POWER,
    CONF_CLIM_ZONES,
    CONF_OUTDOOR_TEMP,
    CONF_PRESENCE,
    CONF_TEMPO_NEXT,
    CONF_ZONE_SALON,
    DOMAIN,
)

SOC = "sensor.gx_soc"
CONNECTED = "binary_sensor.multiplus_connecte"
ALARM = "sensor.multiplus_alarme_batterie_basse"
CLIM = "sensor.puissance_clim"
CLIM_MODE = "climate.zone_control"
OUTDOOR = "sensor.exterieur"
NEXT = "sensor.tempo_demain"

BATTERY = {CONF_BATT_SOC: SOC, CONF_BATT_CONNECTED: CONNECTED, CONF_BATT_ALARMS: [ALARM]}
CLIMATE = {CONF_CLIM_POWER: CLIM, CONF_CLIM_MODE: CLIM_MODE, CONF_OUTDOOR_TEMP: OUTDOOR}


def battery_ok(hass, soc: str = "70") -> None:
    hass.states.async_set(SOC, soc, {"unit_of_measurement": "%", "device_class": "battery"})
    hass.states.async_set(CONNECTED, "on")
    hass.states.async_set(ALARM, "no_alarm")


@pytest.fixture
def eve(freezer):
    """23:00 in Paris, the eve of a day whose colour is set by each test."""
    freezer.move_to("2026-12-02 22:00:00+00:00")
    return freezer


async def test_unconfigured_nothing_appears(hass):
    entry = await setup_entry(hass, DATA)
    assert entity_id(hass, entry, "batterie_energie_utilisable") is None


async def test_usable_energy_is_read_above_the_floor(hass, freezer):
    battery_ok(hass, "70")
    entry = await setup_entry(hass, DATA | BATTERY)
    await run(hass, freezer, minutes=1)
    state = hass.states.get(entity_id(hass, entry, "batterie_energie_utilisable"))
    assert float(state.state) == pytest.approx(0.5 * 16.08 * 0.92, abs=0.01)


async def test_an_alarm_makes_the_battery_unavailable(hass, freezer):
    battery_ok(hass)
    hass.states.async_set(ALARM, "warning")
    entry = await setup_entry(hass, DATA | BATTERY)
    await run(hass, freezer, minutes=1)
    assert hass.states.get(entity_id(hass, entry, "batterie_batterie_saine")).state == "off"


async def test_the_clim_alone_gives_the_night_but_no_battery(hass):
    entry = await setup_entry(hass, DATA | CLIMATE)
    assert entity_id(hass, entry, "batterie_besoin_nuit") is not None
    assert entity_id(hass, entry, "batterie_energie_utilisable") is None


async def _with_curve(hass, monkeypatch, config):
    import custom_components.appliance_watch.forecast_source as source_module

    source = MockConfigEntry(domain="open_meteo_solar_forecast", title="Toit")
    source.add_to_hass(hass)
    # A grey 3 December: 300 Wh an hour, 10:00-15:00 local.
    payload = {"wh_hours": {f"2026-12-03T{h:02d}:00:00+00:00": 300 for h in range(9, 14)}}

    async def fake_integration(hass, domain):
        return _Integration(payload)

    monkeypatch.setattr(source_module, "async_get_integration", fake_integration)
    return await setup_entry(hass, config | {"solar_forecast_entry": source.entry_id})


def _events(hass) -> list:
    seen: list = []

    @callback
    def record(event):
        seen.append(event.data)

    hass.bus.async_listen(EVENT_BATTERY, record)
    return seen


@pytest.mark.parametrize("tomorrow, mode", [("Rouge", "grid_charge"), ("Bleu", "hold")])
async def test_the_eve_of_rouge_advises_an_off_peak_charge(hass, eve, monkeypatch,
                                                         tomorrow, mode):
    await hass.config.async_set_time_zone("Europe/Paris")
    sunny_noon(hass, export_w=-800)
    hass.states.async_set("sun.sun", "below_horizon")
    hass.states.async_set(NEXT, tomorrow)
    battery_ok(hass, "30")
    seen = _events(hass)
    await mocked(hass)
    entry = await _with_curve(hass, monkeypatch, ROUTER | BATTERY | {CONF_TEMPO_NEXT: NEXT})
    await run(hass, eve, minutes=1)

    plan = hass.states.get(entity_id(hass, entry, "batterie_plan_batterie"))
    assert (plan.state, seen[-1]["type"]) == (mode, mode)


async def test_an_unread_tomorrow_advises_nothing(hass, eve, monkeypatch):
    await hass.config.async_set_time_zone("Europe/Paris")
    sunny_noon(hass, export_w=-800)
    hass.states.async_set(NEXT, "inconnu")
    hass.states.async_set(TEMPO, "Bleu")
    battery_ok(hass, "30")
    await mocked(hass)
    entry = await _with_curve(hass, monkeypatch, ROUTER | BATTERY | {CONF_TEMPO_NEXT: NEXT})
    await run(hass, eve, minutes=1)

    assert hass.states.get(entity_id(hass, entry, "batterie_plan_batterie")).state == "auto"


async def test_the_clim_is_learned_and_kept(hass, eve):
    await hass.config.async_set_time_zone("Europe/Paris")
    power(hass, CLIM, 1000)
    hass.states.async_set(CLIM_MODE, "heat")
    hass.states.async_set(OUTDOOR, "4")
    entry = await setup_entry(hass, DATA | CLIMATE)
    await run(hass, eve, minutes=4 * 60)

    battery = hass.data[DOMAIN][entry.entry_id].battery
    assert battery.clim_night_w == pytest.approx(1000.0)


SALON = "climate.zone_control_salon"


async def test_a_room_s_heating_speed_is_learned_on_its_thermostat(hass, eve):
    await hass.config.async_set_time_zone("Europe/Paris")
    power(hass, CLIM, 1000)
    hass.states.async_set(CLIM_MODE, "heat")
    hass.states.async_set(OUTDOOR, "4")
    entry = await setup_entry(hass, DATA | CLIMATE | {CONF_CLIM_ZONES: [SALON]})
    for step in range(10):
        hass.states.async_set(SALON, "auto", {"temperature": 22.0,
                                              "current_temperature": 16.0 + step * 0.5})
        await run(hass, eve, minutes=15)

    assert hass.states.get(entity_id(hass, entry, "batterie_clim_pieces")).attributes[
        "zone_control_salon"]["chauffe_c_h"] == pytest.approx(2.0, abs=0.3)


async def test_rooms_are_learned_without_a_clim_meter(hass, eve):
    entry = await setup_entry(hass, DATA | {CONF_CLIM_ZONES: [SALON]})
    assert entity_id(hass, entry, "batterie_clim_pieces") is not None


async def test_no_room_no_room_sensor(hass, eve):
    power(hass, CLIM, 1000)
    entry = await setup_entry(hass, DATA | CLIMATE)
    assert entity_id(hass, entry, "batterie_clim_pieces") is None


# ------------------------------------------------------- driving the ESS

SETPOINT = "number.gx_consigne_reseau"
SLOT_ON = "switch.gx_creneau_actif"
SLOT_SOC = "number.gx_creneau_soc"
SLOT_START = "time.gx_creneau_debut"
SLOT_DURATION = "number.gx_creneau_duree"
AC_IN = "sensor.multiplus_entree"
AC_OUT = "sensor.multiplus_sortie"

LEVERS = {CONF_ESS_SETPOINT: SETPOINT, CONF_ESS_SLOT_ENABLED: SLOT_ON,
          CONF_ESS_SLOT_SOC: SLOT_SOC, CONF_ESS_SLOT_START: SLOT_START,
          CONF_ESS_SLOT_DURATION: SLOT_DURATION, CONF_SOLAR: SOLAR}
METERED = {CONF_BATT_AC_POWER_IN: AC_IN, CONF_BATT_AC_POWER_OUT: AC_OUT}
DRIVEN = ROUTER | BATTERY | LEVERS | {CONF_TEMPO_NEXT: NEXT}


def ess_as_found(hass, pv_w: float = 0.0) -> None:
    """The GX as the owner left it: +30 W, slot 0 never used."""
    hass.states.async_set(SETPOINT, "30")
    hass.states.async_set(SLOT_ON, "off")
    hass.states.async_set(SLOT_SOC, "50")
    hass.states.async_set(SLOT_START, "00:00:00")
    hass.states.async_set(SLOT_DURATION, "0.0")
    power(hass, SOLAR, pv_w)


async def with_time(hass):
    """`mocked`, plus the time platform the slot's start is written through."""
    turn_on, turn_off, set_value = await mocked(hass)

    async def handle(call):
        set_value.append(call)
        hass.states.async_set(call.data["entity_id"], call.data["time"])

    hass.services.async_register("time", "set_value", handle)
    return turn_on, turn_off, set_value


def battery_of(hass, entry):
    return hass.data[DOMAIN][entry.entry_id].battery


def written(calls, entity) -> list:
    return [call.data.get("value", call.data.get("time")) for call in calls
            if call.data["entity_id"] == entity]


@pytest.fixture
def noon(freezer):
    freezer.move_to("2026-07-15 10:00:00+00:00")
    return freezer


async def test_without_a_lever_there_is_no_switch(hass):
    battery_ok(hass)
    entry = await setup_entry(hass, DATA | BATTERY)
    assert entity_id(hass, entry, "batterie_pilotage_batterie") is None


async def test_the_switch_is_off_by_default_and_nothing_is_written(hass, noon):
    sunny_noon(hass)
    battery_ok(hass)
    ess_as_found(hass, pv_w=2000)
    _, _, set_value = await with_time(hass)
    entry = await setup_entry(hass, DRIVEN)
    await run(hass, noon, minutes=15)

    assert hass.states.get(entity_id(hass, entry, "batterie_pilotage_batterie")).state == "off"
    assert written(set_value, SETPOINT) == []
    plan = hass.states.get(entity_id(hass, entry, "batterie_plan_batterie"))
    assert (plan.attributes["pilotage"], plan.attributes["consigne_reseau_w"]) == (False, -50.0)


async def test_driven_in_full_sun_the_setpoint_goes_strict_at_once(hass, noon):
    # Restart audit (09/12): the on-hold left the sun relaxed 8 min per restart.
    sunny_noon(hass)
    battery_ok(hass)
    ess_as_found(hass, pv_w=2000)
    _, _, set_value = await with_time(hass)
    entry = await setup_entry(hass, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)

    await run(hass, noon, minutes=1)
    assert written(set_value, SETPOINT) == [-50.0]
    await run(hass, noon, minutes=30)
    assert written(set_value, SETPOINT) == [-50.0]


async def test_a_setpoint_changed_behind_its_back_is_put_right_but_not_at_once(hass, noon):
    sunny_noon(hass)
    battery_ok(hass)
    ess_as_found(hass, pv_w=2000)
    _, _, set_value = await with_time(hass)
    entry = await setup_entry(hass, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)
    await run(hass, noon, minutes=1)            # strict at once, in full sun

    hass.states.async_set(SETPOINT, "200")
    await run(hass, noon, minutes=2)            # inside the 5 min dwell
    assert written(set_value, SETPOINT) == [-50.0]
    await run(hass, noon, minutes=10)
    assert written(set_value, SETPOINT) == [-50.0, -50.0]


async def test_an_alarm_keeps_the_setpoint_relaxed(hass, noon):
    sunny_noon(hass)
    battery_ok(hass)
    hass.states.async_set(ALARM, "warning")
    ess_as_found(hass, pv_w=2000)
    _, _, set_value = await with_time(hass)
    entry = await setup_entry(hass, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)
    await run(hass, noon, minutes=30)
    assert written(set_value, SETPOINT) == []


async def test_a_reload_leaves_the_gx_setpoint_and_spends_no_write(hass, noon):
    # Restart audit (09/12): released and taken back, two of the day's six
    # writes went on every restart.
    sunny_noon(hass)
    battery_ok(hass)
    ess_as_found(hass, pv_w=2000)
    _, _, set_value = await with_time(hass)
    entry = await setup_entry(hass, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)
    await run(hass, noon, minutes=12)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(SETPOINT, "-50")
    await run(hass, noon, minutes=20)
    assert written(set_value, SETPOINT) == [-50.0]


async def test_switched_off_the_ess_is_as_it_was_found(hass, noon):
    sunny_noon(hass)
    battery_ok(hass)
    ess_as_found(hass, pv_w=2000)
    hass.states.async_set(SLOT_ON, "on")
    _, turn_off, set_value = await with_time(hass)
    entry = await setup_entry(hass, DRIVEN)
    battery = battery_of(hass, entry)
    await battery.async_set_driving(True)
    await run(hass, noon, minutes=12)

    await battery.async_set_driving(False)
    assert hass.states.get(SETPOINT).state == "30.0"
    assert hass.states.get(SLOT_ON).state == "off"


async def test_driving_survives_a_restart(hass, noon):
    battery_ok(hass)
    ess_as_found(hass)
    await with_time(hass)
    entry = await setup_entry(hass, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert battery_of(hass, entry).driving is True


async def test_the_eve_of_rouge_is_held_then_charged_as_late_as_ends_at_0555(hass, eve):
    await hass.config.async_set_time_zone("Europe/Paris")
    sunny_noon(hass, export_w=-800)
    hass.states.async_set("sun.sun", "below_horizon")
    hass.states.async_set(HC, "on")
    hass.states.async_set(NEXT, "Rouge")
    battery_ok(hass, "70")      # 4.28 + 0.86 kWh AC: 2 h 52 with margins, 1 h held at the top → 02:03
    ess_as_found(hass)
    turn_on, _, set_value = await with_time(hass)
    entry = await setup_entry(hass, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)

    await run(hass, eve, minutes=3 * 60)        # 02:00
    # Held from 23:00 at the SoC it has (0.19.8), the slot running to 05:55.
    assert written(set_value, SLOT_START) == ["23:00:00"]
    assert written(set_value, SLOT_SOC) == [70.0]
    assert [call.data["entity_id"] for call in turn_on] == [SLOT_ON]
    await run(hass, eve, minutes=10)            # 02:10: the charge has begun
    assert written(set_value, SLOT_DURATION) == [415.0]
    assert written(set_value, SLOT_SOC) == [70.0, 100.0]
    assert [call.data["entity_id"] for call in turn_on] == [SLOT_ON]
    # Bleu off-peak, no sun: the setpoint stays where it was.
    assert written(set_value, SETPOINT) == []


async def test_the_eve_of_blanc_holds_the_battery_once_down_to_its_target(hass, eve, monkeypatch):
    await hass.config.async_set_time_zone("Europe/Paris")
    sunny_noon(hass, export_w=-800)
    hass.states.async_set("sun.sun", "below_horizon")
    hass.states.async_set(HC, "on")
    hass.states.async_set(NEXT, "Blanc")
    battery_ok(hass, "70")                      # above the hold's 50 %
    ess_as_found(hass)
    turn_on, turn_off, set_value = await with_time(hass)
    entry = await _with_curve(hass, monkeypatch, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)
    await run(hass, eve, minutes=5)             # 23:05
    assert turn_on == [] and written(set_value, SLOT_SOC) == []

    battery_ok(hass, "49.6")                    # the night has used it down
    await run(hass, eve, minutes=5)             # 23:10
    assert written(set_value, SLOT_SOC) == [49.0]
    assert [call.data["entity_id"] for call in turn_on] == [SLOT_ON]

    hass.states.async_set(HC, "off")
    await run(hass, eve, minutes=7 * 60)        # 06:10
    assert written(set_value, SLOT_SOC) == [49.0]
    assert [call.data["entity_id"] for call in turn_off] == [SLOT_ON]


async def test_a_battery_already_below_its_hold_is_held_at_once(hass, eve, monkeypatch):
    await hass.config.async_set_time_zone("Europe/Paris")
    sunny_noon(hass, export_w=-800)
    hass.states.async_set("sun.sun", "below_horizon")
    hass.states.async_set(HC, "on")
    hass.states.async_set(NEXT, "Blanc")
    battery_ok(hass, "33.4")
    ess_as_found(hass)
    turn_on, _, set_value = await with_time(hass)
    entry = await _with_curve(hass, monkeypatch, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)
    await run(hass, eve, minutes=5)

    assert written(set_value, SLOT_SOC) == [33.0]
    assert [call.data["entity_id"] for call in turn_on] == [SLOT_ON]


async def test_an_unknown_tomorrow_never_touches_the_slot(hass, eve, monkeypatch):
    await hass.config.async_set_time_zone("Europe/Paris")
    sunny_noon(hass, export_w=-800)
    hass.states.async_set("sun.sun", "below_horizon")
    hass.states.async_set(HC, "on")
    hass.states.async_set(NEXT, "inconnu")
    battery_ok(hass, "40")
    ess_as_found(hass)
    turn_on, _, set_value = await with_time(hass)
    entry = await _with_curve(hass, monkeypatch, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)
    await run(hass, eve, minutes=60)

    assert turn_on == [] and written(set_value, SLOT_SOC) == []


async def test_the_armed_slot_is_kept_through_the_night_and_disarmed_at_the_peak(hass, eve):
    await hass.config.async_set_time_zone("Europe/Paris")
    sunny_noon(hass, export_w=-800)
    hass.states.async_set("sun.sun", "below_horizon")
    hass.states.async_set(HC, "on")
    hass.states.async_set(NEXT, "Rouge")
    battery_ok(hass, "20")                      # a long charge: armed at once
    ess_as_found(hass)
    _, turn_off, _ = await with_time(hass)
    entry = await setup_entry(hass, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)
    await run(hass, eve, minutes=62)            # 00:02
    assert hass.states.get(SLOT_ON).state == "on"

    battery_ok(hass, "100")                     # charged: the plan says "enough"
    await run(hass, eve, minutes=4 * 60)        # 04:02
    assert hass.states.get(SLOT_ON).state == "on"
    hass.states.async_set(HC, "off")
    await run(hass, eve, minutes=2 * 60)        # 06:02
    assert [call.data["entity_id"] for call in turn_off] == [SLOT_ON]


async def test_a_slot_whose_soc_is_refused_is_not_armed(hass, eve):
    await hass.config.async_set_time_zone("Europe/Paris")
    sunny_noon(hass, export_w=-800)
    hass.states.async_set(HC, "on")
    hass.states.async_set(NEXT, "Rouge")
    battery_ok(hass, "20")
    ess_as_found(hass)
    turn_on, _, _ = await with_time(hass)
    entry = await setup_entry(hass, DRIVEN | {CONF_ESS_SLOT_SOC: ""})
    await battery_of(hass, entry).async_set_driving(True)
    await run(hass, eve, minutes=90)
    assert turn_on == []


# ------------------------------------------- what the battery hides from the meter


async def test_the_router_sees_the_surplus_the_battery_stores(hass, noon):
    sunny_noon(hass, export_w=50)               # the ESS pins the grid at −50 W
    battery_ok(hass)
    power(hass, AC_IN, -50)
    power(hass, AC_OUT, -1450)                  # 1 400 W into the battery
    await mocked(hass)
    entry = await setup_entry(hass, ROUTER | BATTERY | METERED)
    await run(hass, noon, minutes=1)

    router = hass.data[DOMAIN][entry.entry_id].router
    assert router.memory.grid_smooth_w == pytest.approx(-1450.0)
    assert router.allocation.water.signal_switch_on


async def test_a_discharge_is_not_taken_for_a_quiet_meter(hass, noon):
    sunny_noon(hass, export_w=50)
    battery_ok(hass)
    power(hass, AC_IN, -50)
    power(hass, AC_OUT, 950)                    # 1 000 W out of the battery
    await mocked(hass)
    entry = await setup_entry(hass, ROUTER | BATTERY | METERED)
    await run(hass, noon, minutes=1)
    assert hass.data[DOMAIN][entry.entry_id].router.memory.grid_smooth_w == pytest.approx(950.0)


async def test_on_a_rouge_peak_hour_the_battery_charge_stays_hidden(hass, noon):
    sunny_noon(hass, export_w=50)
    hass.states.async_set(TEMPO, "Rouge")
    battery_ok(hass)
    power(hass, AC_IN, -50)
    power(hass, AC_OUT, -1450)
    await mocked(hass)
    entry = await setup_entry(hass, ROUTER | BATTERY | METERED)
    await run(hass, noon, minutes=1)
    assert hass.data[DOMAIN][entry.entry_id].router.memory.grid_smooth_w == pytest.approx(-50.0)


async def test_the_battery_charge_is_not_the_house(hass, noon):
    sunny_noon(hass, export_w=50)               # total 900 W, pump 160 W, laundry 2 W
    battery_ok(hass)
    power(hass, AC_IN, -50)
    power(hass, AC_OUT, -450)                   # 400 W of that total is the battery
    await mocked(hass)
    entry = await setup_entry(hass, ROUTER | BATTERY | METERED)
    await run(hass, noon, minutes=1)
    assert hass.data[DOMAIN][entry.entry_id].residual_w == pytest.approx(900 - 160 - 2 - 400)


async def test_an_unread_multiplus_suspends_the_residual(hass, noon):
    sunny_noon(hass, export_w=50)
    battery_ok(hass)
    power(hass, AC_IN, -50)
    hass.states.async_set(AC_OUT, "unavailable")
    await mocked(hass)
    entry = await setup_entry(hass, ROUTER | BATTERY | METERED)
    await run(hass, noon, minutes=1)
    assert hass.data[DOMAIN][entry.entry_id].residual_w is None


# ------------------------------------------------ hot water with the battery


async def _day_curve(hass, monkeypatch, config, watts: float):
    import custom_components.appliance_watch.forecast_source as source_module

    source = MockConfigEntry(domain="open_meteo_solar_forecast", title="Toit")
    source.add_to_hass(hass)
    payload = {"wh_hours": {f"2026-07-15T{h:02d}:00:00+00:00": watts for h in range(6, 18)}}

    async def fake_integration(hass, domain):
        return _Integration(payload)

    monkeypatch.setattr(source_module, "async_get_integration", fake_integration)
    return await setup_entry(hass, config | {"solar_forecast_entry": source.entry_id})


async def test_the_heater_starts_on_sun_and_battery_when_the_surplus_alone_is_short(
        hass, noon, monkeypatch):
    await hass.config.async_set_time_zone("Europe/Paris")
    noon.move_to("2026-07-15 10:45:00+00:00")   # 3 h 29 from 12:58 end by 16:30
    sunny_noon(hass, export_w=50)               # grid pinned
    battery_ok(hass, "60")                      # ~5.9 kWh above the floor
    ess_as_found(hass, pv_w=900)
    power(hass, AC_IN, -50)
    power(hass, AC_OUT, -350)                   # 300 W of surplus: never 850 W
    turn_on, _, _ = await with_time(hass)
    entry = await _day_curve(hass, monkeypatch, DRIVEN | METERED, watts=900)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.router.async_set_piloting(True)
    await run(hass, noon, minutes=12)
    assert CONTACTOR not in [call.data["entity_id"] for call in turn_on]

    seen: list = []
    hass.bus.async_listen("appliance_watch_routeur", callback(lambda e: seen.append(e.data)))
    await coordinator.battery.async_set_driving(True)
    await run(hass, noon, minutes=1)
    assert CONTACTOR in [call.data["entity_id"] for call in turn_on]
    assert "soleil + batterie" in seen[0]["raison"]


async def test_a_top_up_runs_on_the_boost_on_once_off_once(hass, noon, monkeypatch):
    await hass.config.async_set_time_zone("Europe/Paris")
    noon.move_to("2026-07-15 13:19:00+00:00")   # 15:19 local: an hour ends by 16:30
    sunny_noon(hass, export_w=50)
    hass.states.async_set(MIDDLE, "52")         # 2 °C short of 54: 60 min
    battery_ok(hass, "60")
    ess_as_found(hass, pv_w=900)
    power(hass, AC_IN, -50)
    power(hass, AC_OUT, -350)
    turn_on, _, set_value = await with_time(hass)
    entry = await _day_curve(hass, monkeypatch, DRIVEN | METERED, watts=900)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.router.async_set_piloting(True)
    await coordinator.battery.async_set_driving(True)

    await run(hass, noon, minutes=12)           # 15:31
    assert len(written(set_value, BOOST)) == 1 and written(set_value, BOOST)[0] > 0
    assert CONTACTOR not in [call.data["entity_id"] for call in turn_on]
    hass.states.async_set(BOOST, "1")
    await run(hass, noon, minutes=40)           # still inside the hour
    assert len(written(set_value, BOOST)) == 1
    await run(hass, noon, minutes=15)           # past its planned end
    assert written(set_value, BOOST)[1:] == [0.0]


# ------------------------------------------------------ the pool on holiday

SALON = "climate.zone_control_salon"
PRESENCE = "input_boolean.presence"
HOUSE = {CONF_ZONE_SALON: SALON, CONF_PRESENCE: PRESENCE}
PINNED_W = 45                                   # what the ESS leaves on the grid


def charge(hass, watts: float) -> None:
    """``watts`` into the battery (out of it when negative), the grid pinned."""
    power(hass, AC_IN, -PINNED_W)
    power(hass, AC_OUT, -PINNED_W - watts)


def speeds(set_value) -> list:
    return written(set_value, SPEED)


async def on_holiday(hass, freezer, config, *, charge_w: float = 1250.0,
                     tempo: str = "Bleu"):
    """A winter noon in Paris: nobody home, « Mode vacances » on, cold
    water, nothing filtered yet, the sun going into the battery."""
    await hass.config.async_set_time_zone("Europe/Paris")
    freezer.move_to("2026-12-29 11:00:00+00:00")
    sunny_noon(hass, export_w=PINNED_W)
    hass.states.async_set(SPEED, "0")
    hass.states.async_set(POOL_WATER, "10")
    hass.states.async_set(TEMPO, tempo)
    hass.states.async_set(SALON, "auto", {"temperature": 12, "current_temperature": 14})
    hass.states.async_set(PRESENCE, "off")
    battery_ok(hass, "60")
    ess_as_found(hass, pv_w=1600)
    charge(hass, charge_w)
    turn_on, _, set_value = await with_time(hass)
    entry = await setup_entry(hass, config | METERED | HOUSE)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.planner.async_set_vacation_mode("on")
    # The holiday did not begin on this tick: the grid as smoothed behind
    # the battery, not the one the set-up's first reading left.
    coordinator.router.memory.grid_smooth_w = -PINNED_W
    await coordinator.router.async_set_piloting(True)
    return coordinator, turn_on, set_value


async def test_29_12_on_holiday_the_pump_s_day_runs_on_the_sun_that_charges_the_battery(
        hass, freezer):
    coordinator, turn_on, set_value = await on_holiday(hass, freezer, ROUTER | BATTERY)
    router = coordinator.router
    await run(hass, freezer, minutes=6)         # the bare meter's warm-up
    assert (router.vacation, coordinator.battery.view.first) == (True, True)
    assert speeds(set_value) == [2.0]           # the stir, ahead of the battery

    charge(hass, 570)                           # v2 took its 680 W off the charge
    await run(hass, freezer, minutes=10)
    assert speeds(set_value) == [2.0]
    # The heater is still behind the battery: its grid, and nothing to claim.
    assert router.memory.grid_smooth_w == pytest.approx(-PINNED_W)
    assert router.allocation.pool_yield_w == 0.0
    assert router.allocation.pool_status.source == "solaire"

    await run(hass, freezer, minutes=22)        # 30 min stirred
    assert speeds(set_value) == [2.0, 1.0]      # the filtration, on the same sun
    charge(hass, 1050)
    router.memory.pool.filtered_min = 118.0     # …an hour and a half later
    await run(hass, freezer, minutes=4)
    assert speeds(set_value) == [2.0, 1.0, 0.0]

    charge(hass, 1250)                          # covered: the battery takes it all
    await run(hass, freezer, minutes=10)
    assert speeds(set_value) == [2.0, 1.0, 0.0]
    assert "batterie" in router.allocation.pool.reason
    assert router.memory.grid_smooth_w == pytest.approx(-PINNED_W)
    assert CONTACTOR not in [call.data["entity_id"] for call in turn_on]


async def test_on_a_rouge_day_the_holiday_battery_stays_first(hass, freezer):
    coordinator, _, set_value = await on_holiday(hass, freezer, ROUTER | BATTERY,
                                                 tempo="Rouge")
    await run(hass, freezer, minutes=10)
    view = coordinator.battery.view
    assert (view.first, view.pool_ahead) == (True, False)
    assert coordinator.router.allocation.pool_on_charge is False
    assert speeds(set_value) == []


async def test_on_holiday_the_pump_never_starts_on_a_discharging_battery(hass, freezer):
    coordinator, _, set_value = await on_holiday(hass, freezer, ROUTER | BATTERY,
                                                 charge_w=-1000.0)
    await run(hass, freezer, minutes=10)
    assert coordinator.battery.view.pool_ahead is True
    assert speeds(set_value) == []


async def test_on_holiday_a_pump_under_way_stops_when_the_battery_starts_paying(
        hass, freezer):
    _, _, set_value = await on_holiday(hass, freezer, ROUTER | BATTERY)
    await run(hass, freezer, minutes=6)
    assert speeds(set_value) == [2.0]
    charge(hass, -600)                          # the sun gone: 600 W out of it
    await run(hass, freezer, minutes=8)
    assert speeds(set_value) == [2.0, 1.0]      # down as the smoothed meter turns
    charge(hass, -120)                          # v1 still on the battery
    await run(hass, freezer, minutes=8)         # the pump's 5 min dwell
    assert speeds(set_value) == [2.0, 1.0, 0.0]


async def test_on_holiday_a_driven_battery_is_named_as_kept_for_the_house(hass, freezer):
    coordinator, _, _ = await on_holiday(hass, freezer, DRIVEN, charge_w=100.0)
    await coordinator.battery.async_set_driving(True)
    await run(hass, freezer, minutes=6)
    entry = coordinator.entry
    state = hass.states.get(entity_id(hass, entry, "piscine_vitesse_cible"))
    assert state.attributes["attente_batterie"].startswith("vacances")


async def test_on_holiday_an_undriven_battery_is_still_called_undriven(hass, freezer):
    coordinator, _, _ = await on_holiday(hass, freezer, ROUTER | BATTERY, charge_w=100.0)
    await run(hass, freezer, minutes=6)
    assert coordinator.router.allocation.pool_status.waiting == "batterie non pilotée"
