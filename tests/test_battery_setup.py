"""Wiring of the battery and the clim: read, learned, advised — never driven.

The judgement is tested on the pure modules; what matters here is that the
right entities are read, that nothing appears unconfigured, that an alarm or
an unread SoC withholds every plan, and that the eve of a Rouge day says so.
"""

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import callback
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_router_setup import ROUTER, TEMPO, _Integration, mocked, run, sunny_noon
from test_setup import DATA, entity_id, power, setup_entry

from custom_components.appliance_watch.battery_manager import EVENT_BATTERY
from custom_components.appliance_watch.const import (
    CONF_BATT_ALARMS,
    CONF_BATT_CONNECTED,
    CONF_BATT_SOC,
    CONF_CLIM_MODE,
    CONF_CLIM_POWER,
    CONF_OUTDOOR_TEMP,
    CONF_TEMPO_NEXT,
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


@pytest.mark.parametrize("tomorrow, mode", [("Rouge", "grid_charge"), ("Bleu", "auto")])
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
