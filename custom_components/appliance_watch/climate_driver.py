"""Home Assistant side of driving the clim's zones from the plan.

The judgement is in :mod:`logic.clim_drive`. This reads each zone, its
room's windows and the master's mode, writes what the plan asks — setpoint
before mode, every zone of a tick at once, so ha-atlantic sends them in one
batch — and keeps who overrode what across restarts.

Off by default (« Pilotage clim »): the plan is only shown until it is turned
on. A room may be left out of it by its own switch, on by default. It writes only while the master heats: cooling is not planned yet.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .climate_planner import ClimatePlanner
from .const import CONF_CLIM_MODE, CONF_SALON_WINDOWS, CONF_ZONE_SALON, DOMAIN, STORAGE_VERSION, entry_value
from .logic.clim_drive import AUTO, OFF, Setting, ZoneMemory, ZoneView, decide, retake, wrote

_LOGGER = logging.getLogger(__name__)

WINDOW_CLASSES = frozenset({"window", "door", "opening"})
HEAT = "heat"
RELEASED = "hors pilotage"


class ClimateDriver:
    """Writes the plan to the zones, when driving is on."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, planner: ClimatePlanner) -> None:
        self.hass = hass
        self.entry = entry
        self.planner = planner
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.pilotage_clim")
        self.driving = False
        self.released: set[str] = set()  # rooms left to their occupants
        self.memory: dict[str, ZoneMemory] = {}
        self.status: dict[str, str] = {}
        self._was_empty: bool | None = None

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.driving = bool(data.get("pilotage", False))
        self.released = {str(zone) for zone in data.get("hors_pilotage") or []}
        for zone, until in (data.get("derogations") or {}).items():
            parsed = dt_util.parse_datetime(str(until))
            if parsed is not None:
                self.memory.setdefault(zone, ZoneMemory()).override_until = parsed

    def _as_dict(self) -> dict[str, Any]:
        return {"pilotage": self.driving,
                "hors_pilotage": sorted(self.released),
                "derogations": {zone: memory.override_until.isoformat()
                                for zone, memory in self.memory.items()
                                if memory.override_until is not None}}

    async def async_flush(self) -> None:
        await self._store.async_save(self._as_dict())

    async def async_set_driving(self, on: bool) -> None:
        if on and not self.driving:
            self.memory = {zone: retake(memory) for zone, memory in self.memory.items()}
        self.driving = on
        if not on:
            self.status = {}
        await self._store.async_save(self._as_dict())

    async def async_set_zone(self, zone: str, on: bool) -> None:
        """One room in or out of the driving; the others are untouched."""
        if on and zone in self.released:
            self.released.discard(zone)
            self.memory[zone] = retake(self.memory.get(zone, ZoneMemory()))
            self.status.pop(zone, None)
        elif not on:
            self.released.add(zone)
            self.status[zone] = RELEASED
        await self._store.async_save(self._as_dict())

    async def async_resume(self) -> None:
        """« Reprendre l'auto »: every override ends now."""
        for memory in self.memory.values():
            memory.override_until = None
        await self._store.async_save(self._as_dict())

    # ------------------------------------------------------------- process

    async def process(self, now: datetime) -> None:
        if not self.driving or not self.planner.plans:
            return
        master = self.hass.states.get(entry_value(self.entry, CONF_CLIM_MODE) or "")
        if master is None or master.state != HEAT:
            self.status = {zone: "clim pas en chauffage" for zone in self.planner.plans}
            return
        occ = self.planner.occupancy
        empty = occ is not None and occ.inputs.home is False
        emptied, self._was_empty = empty and self._was_empty is False, empty
        overrides = {zone: m.override_until for zone, m in self.memory.items()}
        writes = []
        for zone, plan in self.planner.plans.items():
            if zone in self.released:
                self.status[zone] = RELEASED
                continue
            memory = self.memory.setdefault(zone, ZoneMemory())
            view = self._view(zone, plan.now.target_c,
                              plan.next.start if plan.next else None)
            setting, why = decide(memory, view, now, house_emptied=emptied)
            self.status[zone] = why
            if setting is not None:
                wrote(memory, view, setting, now)
                writes.append(self._write(zone, setting, view.shown))
        if writes:
            await asyncio.gather(*writes)
        if writes or overrides != {zone: m.override_until for zone, m in self.memory.items()}:
            await self._store.async_save(self._as_dict())

    def _view(self, zone: str, wanted: float | None, next_change: datetime | None) -> ZoneView:
        state = self.hass.states.get(zone)
        return ZoneView(zone, shown=_shown(state), wanted=wanted, next_change=next_change,
                        window_open=self._window_open(zone),
                        min_c=_float(state.attributes.get("min_temp"), 16.0) if state else 16.0,
                        max_c=_float(state.attributes.get("max_temp"), 30.0) if state else 30.0)

    async def _write(self, zone: str, setting: Setting, shown: Setting | None) -> None:
        _LOGGER.info("Clim %s : %s %s (%s)", zone, setting.mode, setting.target_c,
                     self.planner.plans[zone].now.reason)
        try:
            if setting.mode == AUTO:
                await self.hass.services.async_call(
                    "climate", "set_temperature",
                    {"entity_id": zone, "temperature": setting.target_c}, blocking=True)
            if shown is None or setting.mode != shown.mode:
                await self.hass.services.async_call(
                    "climate", "set_hvac_mode",
                    {"entity_id": zone, "hvac_mode": setting.mode}, blocking=True)
        except HomeAssistantError as err:
            _LOGGER.warning("Clim %s : écriture refusée (%s), retentée", zone, err)

    # ------------------------------------------------------------- windows

    def room_name(self, zone: str) -> str:
        """The room's area, else the zone's own name."""
        area_id = _area_of(self.hass, zone)
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        if area is not None:
            return area.name
        return zone.split(".", 1)[-1].removeprefix("zone_control_").replace("_", " ")

    def _window_open(self, zone: str) -> bool:
        return any(state is not None and state.state == "on"
                   for state in (self.hass.states.get(w) for w in self.windows(zone)))

    def windows(self, zone: str) -> list[str]:
        """The room's openings (by area), plus the salon's extra ones."""
        found = list(entry_value(self.entry, CONF_SALON_WINDOWS, []) or []) \
            if zone == entry_value(self.entry, CONF_ZONE_SALON) else []
        area = _area_of(self.hass, zone)
        if area is None:
            return found
        for state in self.hass.states.async_all("binary_sensor"):
            if (state.attributes.get("device_class") in WINDOW_CLASSES
                    and state.entity_id not in found
                    and _area_of(self.hass, state.entity_id) == area):
                found.append(state.entity_id)
        return found


def _area_of(hass: HomeAssistant, entity_id: str) -> str | None:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return None
    if entry.area_id:
        return entry.area_id
    device = dr.async_get(hass).async_get(entry.device_id) if entry.device_id else None
    area = device.area_id if device else None
    return area if area and ar.async_get(hass).async_get_area(area) else None


def _shown(state: State | None) -> Setting | None:
    if state is None or state.state in ("unknown", "unavailable"):
        return None
    if state.state == OFF:
        return Setting(OFF)
    return Setting(state.state, _float(state.attributes.get("temperature"), None))


def _float(value: Any, default: float | None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
