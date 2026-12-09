"""The service that teaches the clim and its rooms from the recorder.

Rooms and outdoor probes are read in detail (kept two years); the clim's draw
and the panels' output as hourly means (their detail is purged after 10
days, their statistics never). Everything is replayed in an executor through
``logic.history_replay``; what was learned before is replaced, so the service
may run again without counting an hour twice.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import voluptuous as vol
from homeassistant.components.recorder import get_instance, history, statistics
from homeassistant.core import (HomeAssistant, ServiceCall, ServiceResponse, State,
                                SupportsResponse)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import (CONF_CLIM_MODE, CONF_CLIM_POWER, CONF_OUTDOOR_TEMP, CONF_SOLAR, DOMAIN,
                    entry_value)
from .logic.history_replay import Replayed, replay
from .logic.zone_thermal import HEAT, ZoneReading, reading_of

if TYPE_CHECKING:
    from .battery_manager import BatteryManager

_LOGGER = logging.getLogger(__name__)
SERVICE = "learn_clim_from_history"
DAYS_DEFAULT = 120
SCHEMA = vol.Schema({
    vol.Optional("days", default=DAYS_DEFAULT): vol.All(vol.Coerce(int), vol.Range(1, 730)),
    vol.Optional("outdoor_entities"): cv.entity_ids,
})


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _local(when: datetime) -> datetime:
    return dt_util.as_local(when)


def _only(states: Iterable[Any]) -> list[State]:
    """The recorder's rows as states (it may hand back dicts when asked to)."""
    return [state for state in states if isinstance(state, State)]


def _numbers(states: Iterable[State]) -> list[tuple[datetime, float | None]]:
    return [(_local(state.last_updated), _number(state.state)) for state in states]


def _texts(states: Iterable[State]) -> list[tuple[datetime, str | None]]:
    return [(_local(state.last_updated), state.state) for state in states]


def _readings(states: Iterable[State]) -> list[tuple[datetime, ZoneReading | None]]:
    return [(_local(state.last_updated), reading_of(state.state, state.attributes))
            for state in states]


def _means(rows: Iterable[Any]) -> list[tuple[datetime, float | None]]:
    return [(_local(dt_util.utc_from_timestamp(row["start"])), row.get("mean"))
            for row in rows]


async def async_learn(hass: HomeAssistant, battery: BatteryManager, days: int,
                      outdoor: list[str]) -> Replayed:
    end = dt_util.utcnow()
    start = end - timedelta(days=days)
    entry = battery.entry
    mode_entity = entry_value(entry, CONF_CLIM_MODE)
    clim_entity = entry_value(entry, CONF_CLIM_POWER) if battery.has_clim else None
    solar = entry_value(entry, CONF_SOLAR)
    plain = [*outdoor, *([mode_entity] if mode_entity else [])]
    recorder = get_instance(hass)
    # Attributes only for the rooms: the probes' and the mode's rows stay light.
    rooms = await recorder.async_add_executor_job(
        lambda: history.get_significant_states(
            hass, start, end, list(battery.zone_ids), significant_changes_only=False))
    others = await recorder.async_add_executor_job(
        lambda: history.get_significant_states(
            hass, start, end, plain, significant_changes_only=False, no_attributes=True))
    states = {**others, **rooms}
    # In watts whatever the meter's unit, as live reads it.
    means = await recorder.async_add_executor_job(
        statistics.statistics_during_period, hass, start, end,
        {entity for entity in (clim_entity, solar) if entity}, "hour", {"power": "W"},
        {"mean"})
    return await hass.async_add_executor_job(lambda: replay(
        _local(start), _local(end),
        outdoor=[_numbers(_only(states.get(entity, []))) for entity in outdoor],
        mode=_texts(_only(states.get(mode_entity, []))) if mode_entity else [],
        zones={entity: _readings(_only(states.get(entity, [])))
               for entity in battery.zone_ids},
        clim_w=_means(means.get(clim_entity, [])) if clim_entity else None,
        pv_w=_means(means.get(solar, [])) if solar else None))


def _summary(days: int, done: Replayed) -> dict[str, Any]:
    hours = (sum(1 for rate in done.clim.hours.values() if rate.samples >= 3)
             if done.clim else 0)
    return {
        "jours": days, "minutes_rejouees": done.minutes, "heures_clim_apprises": hours,
        "pieces": {entity.split(".")[-1]: _room(zone) for entity, zone in done.zones.items()},
    }


def _room(zone: Any) -> dict[str, Any]:
    rate, drift = zone.rate_c_h(HEAT), zone.drift()
    return {"chauffe_c_h": None if rate is None else round(rate, 2),
            "pertes_par_h": None if drift is None else round(drift[0], 3),
            "heures_a_l_arret": zone.free_samples}


def async_register(hass: HomeAssistant) -> None:
    """Once for the domain: every entry with clim zones is taught."""
    if hass.services.has_service(DOMAIN, SERVICE):
        return

    async def handle(call: ServiceCall) -> ServiceResponse:
        days = call.data["days"]
        results: dict[str, Any] = {}
        # Checked before anything is learned: no entry half taught.
        work = []
        for coordinator in list(hass.data.get(DOMAIN, {}).values()):
            battery = coordinator.battery
            if not battery.zone_ids and not battery.has_clim:
                continue
            outdoor = call.data.get("outdoor_entities") or [
                entity for entity in [entry_value(battery.entry, CONF_OUTDOOR_TEMP)] if entity]
            if not outdoor:
                raise ServiceValidationError("Aucune sonde extérieure configurée ni donnée")
            work.append((battery, outdoor))
        for battery, outdoor in work:
            done = await async_learn(hass, battery, days, outdoor)
            await battery.async_adopt(done)
            results[battery.entry.entry_id] = _summary(days, done)
            _LOGGER.info("Clim apprise sur %d jours d'historique : %s",
                         days, results[battery.entry.entry_id])
        if not results:
            raise ServiceValidationError("Aucune clim ni zone de clim configurée")
        return cast(ServiceResponse, results)

    # HA types its schemas as probatio's since 2026.12; voluptuous is still accepted.
    hass.services.async_register(DOMAIN, SERVICE, handle, schema=SCHEMA,  # type: ignore[arg-type]
                                 supports_response=SupportsResponse.OPTIONAL)


__all__ = ["SERVICE", "async_learn", "async_register"]
