"""The learn_clim_from_history service, the recorder stood in for."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("pytest_homeassistant")

from homeassistant.core import State  # noqa: E402
from homeassistant.exceptions import ServiceValidationError  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402

from custom_components.appliance_watch import history_learning  # noqa: E402
from custom_components.appliance_watch.const import CONF_CLIM_ZONES, DOMAIN  # noqa: E402
from test_battery_setup import CLIM, CLIM_MODE, CLIMATE, OUTDOOR, SALON  # noqa: E402
from test_setup import DATA, setup_entry  # noqa: E402


def _history(days: int) -> dict:
    """Mornings on, warming 1.2 °C/h; the rest of the day off, cooling."""
    start, temp, rooms = dt_util.utcnow() - timedelta(days=days), 19.0, []
    for minute in range(0, days * 1440, 5):
        when = start + timedelta(minutes=minute)
        on = 6 <= dt_util.as_local(when).hour < 9
        temp = min(temp + 0.1, 22.0) if on else max(temp - 0.025, 16.0)
        rooms.append(State(SALON, "auto" if on else "off",
                           {"temperature": 22.0, "current_temperature": round(temp, 1),
                            "hvac_action": "heating" if on and temp < 22 else "idle"},
                           last_updated=when, last_changed=when))
    return {SALON: rooms,
            OUTDOOR: [State(OUTDOOR, "5.0", last_updated=start, last_changed=start)],
            CLIM_MODE: [State(CLIM_MODE, "heat", last_updated=start, last_changed=start)]}


@pytest.fixture
def recorder(hass, monkeypatch):
    monkeypatch.setattr(history_learning, "get_instance", lambda h: SimpleNamespace(
        async_add_executor_job=h.async_add_executor_job))
    monkeypatch.setattr(history_learning.history, "get_significant_states",
                        lambda *a, **k: _history(6))
    hours = [{"start": (dt_util.utcnow() - timedelta(hours=h)).replace(
        minute=0, second=0, microsecond=0).timestamp(), "mean": 800.0} for h in range(144)]
    monkeypatch.setattr(history_learning.statistics, "statistics_during_period",
                        lambda *a, **k: {CLIM: sorted(hours, key=lambda r: r["start"])})


async def _learn(hass):
    return await hass.services.async_call(DOMAIN, history_learning.SERVICE, {"days": 6},
                                          blocking=True, return_response=True)


async def test_the_rooms_are_taught_from_history(hass, recorder):
    entry = await setup_entry(hass, DATA | CLIMATE | {CONF_CLIM_ZONES: [SALON]})
    response = await _learn(hass)
    room = response[entry.entry_id]["pieces"]["zone_control_salon"]
    assert room["chauffe_c_h"] == pytest.approx(1.2, rel=0.2)


async def test_the_clim_hours_are_taught_from_hourly_means(hass, recorder):
    entry = await setup_entry(hass, DATA | CLIMATE | {CONF_CLIM_ZONES: [SALON]})
    await _learn(hass)
    assert hass.data[DOMAIN][entry.entry_id].battery.clim.hours


async def test_learning_twice_counts_nothing_twice(hass, recorder):
    entry = await setup_entry(hass, DATA | CLIMATE | {CONF_CLIM_ZONES: [SALON]})
    first = (await _learn(hass))[entry.entry_id]
    assert (await _learn(hass))[entry.entry_id] == first


async def test_nothing_configured_is_refused(hass, recorder):
    await setup_entry(hass, DATA)
    with pytest.raises(ServiceValidationError):
        await _learn(hass)


async def test_an_empty_history_wipes_nothing(hass, recorder, monkeypatch):
    entry = await setup_entry(hass, DATA | CLIMATE | {CONF_CLIM_ZONES: [SALON]})
    await _learn(hass)
    battery = hass.data[DOMAIN][entry.entry_id].battery
    learned = dict(battery.clim.hours)
    monkeypatch.setattr(history_learning.history, "get_significant_states",
                        lambda *a, **k: {})
    monkeypatch.setattr(history_learning.statistics, "statistics_during_period",
                        lambda *a, **k: {})
    await _learn(hass)
    assert battery.clim.hours == learned and battery.zones[SALON].rates
