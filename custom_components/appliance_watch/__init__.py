"""Home Energy Pilot — appliance cycles from power, and a solar router."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import ApplianceCoordinator
from .history_learning import async_register

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.NUMBER,
                             Platform.SELECT, Platform.SENSOR, Platform.SWITCH]


def _platforms(coordinator: ApplianceCoordinator) -> list[Platform]:
    """The planner's settings are its only `time` entities: without it, the
    `time` domain is not loaded at all."""
    return [*PLATFORMS, Platform.TIME] if coordinator.planner.configured else PLATFORMS


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = ApplianceCoordinator(hass, entry)
    await coordinator.async_setup()
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    async_register(hass)
    await hass.config_entries.async_forward_entry_setups(entry, _platforms(coordinator))
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator: ApplianceCoordinator = hass.data[DOMAIN][entry.entry_id]
    unloaded = await hass.config_entries.async_unload_platforms(entry, _platforms(coordinator))
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_teardown()
    return unloaded


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Options changed: reload, so the detectors pick up the new thresholds."""
    await hass.config_entries.async_reload(entry.entry_id)
