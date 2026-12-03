"""Home Assistant side of the home battery and the clim: read, learn, advise.

The judgement is in :mod:`logic.battery`, :mod:`logic.climate_model`,
:mod:`logic.night_need` and :mod:`logic.energy_plan`. This reads the GX, the
MultiPlus, the clim's meter and the Tempo colours, keeps what was learned,
and publishes the night's plan — an event when it changes. It drives
nothing: the battery is offline, and no lever is trusted before the traces.

What survives a restart: the learned efficiencies, their counter anchors and
the clim model. Not the hour being watched, nor the plan: both are rebuilt
within a tick or an hour.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BATT_AC_IN,
    CONF_BATT_AC_OUT,
    CONF_BATT_ALARMS,
    CONF_BATT_CAPACITY,
    CONF_BATT_CEILING,
    CONF_BATT_CONNECTED,
    CONF_BATT_DC_IN,
    CONF_BATT_DC_OUT,
    CONF_BATT_FLOOR,
    CONF_BATT_POWER,
    CONF_BATT_SOC,
    CONF_CLIM_MODE,
    CONF_CLIM_POWER,
    CONF_OUTDOOR_TEMP,
    DOMAIN,
    STORAGE_VERSION,
    entry_value,
)
from .logic.battery import (
    BatteryMemory,
    BatterySpec,
    Health,
    ac_power_w,
    counters,
    headroom_kwh,
    healthy,
    memory_as_dict,
    memory_from_dict,
    usable_kwh,
)
from .logic.climate_model import ClimModel, mode_of, model_as_dict, model_from_dict
from .logic.energy_plan import BatteryOrder, PlanInputs, plan
from .logic.night_need import NightNeed, night_need
from .readings import Reader, Readings
from .solar_router import SolarRouter

_LOGGER = logging.getLogger(__name__)
EVENT_BATTERY = f"{DOMAIN}_batterie"
SAVE_DELAY_S = 60


class BatteryManager:
    """Reads the battery and the clim; learns; says what tonight should be."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, state: Reader,
                 router: SolarRouter) -> None:
        self.hass = hass
        self.entry = entry
        self.router = router
        self._read = Readings(entry, state)
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.batterie")
        self.memory = BatteryMemory()
        self.clim = ClimModel()
        self.soc_pct: float | None = None
        self.power_w: float | None = None
        self.healthy = False
        self.clim_night_w: float | None = None
        self.need: NightNeed | None = None
        self.order: BatteryOrder | None = None
        self._last_at: datetime | None = None

    # ------------------------------------------------------------ settings

    @property
    def has_battery(self) -> bool:
        return self._read.entity(CONF_BATT_SOC) is not None

    @property
    def has_clim(self) -> bool:
        return self._read.entity(CONF_CLIM_POWER) is not None

    @property
    def configured(self) -> bool:
        return self.has_battery or self.has_clim

    def spec(self) -> BatterySpec:
        base = BatterySpec()
        return BatterySpec(
            capacity_kwh=float(entry_value(self.entry, CONF_BATT_CAPACITY, base.capacity_kwh)),
            floor_pct=float(entry_value(self.entry, CONF_BATT_FLOOR, base.floor_pct)),
            ceiling_pct=float(entry_value(self.entry, CONF_BATT_CEILING, base.ceiling_pct)),
        )

    # --------------------------------------------------------- persistence

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.memory = memory_from_dict(data.get("batterie"))
        self.clim = model_from_dict(data.get("clim"))

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"batterie": memory_as_dict(self.memory),
                                              "clim": model_as_dict(self.clim)},
                                     SAVE_DELAY_S)

    # ------------------------------------------------------------- reading

    @property
    def usable_kwh(self) -> float | None:
        return usable_kwh(self.soc_pct, self.spec(), self.memory.eff)

    @property
    def headroom_kwh(self) -> float | None:
        return headroom_kwh(self.soc_pct, self.spec(), self.memory.eff)

    def _health(self) -> Health:
        alarms = tuple(self._read.text_of(entity)
                       for entity in entry_value(self.entry, CONF_BATT_ALARMS, []) or [])
        return Health(connected=self._read.is_on(CONF_BATT_CONNECTED), alarms=alarms)

    # ------------------------------------------------------------- the tick

    async def process(self, now: datetime) -> None:
        """Read, learn, plan. Never acts."""
        if not self.configured:
            return
        local = dt_util.as_local(now)
        self._learn_clim(local, now)
        if self.has_battery:
            self._read_battery()
        self._plan(local)
        self._last_at = now
        self._save()

    def _learn_clim(self, local: datetime, now: datetime) -> None:
        if not self.has_clim:
            return
        elapsed = (now - self._last_at).total_seconds() if self._last_at else 0.0
        outdoor = self._read.number(CONF_OUTDOOR_TEMP)
        mode = mode_of(self._read.text(CONF_CLIM_MODE))
        self.clim.feed(local, outdoor, self._read.watts(CONF_CLIM_POWER), mode, elapsed)
        self.clim_night_w = self.clim.expected_w(outdoor, mode, night=True)

    def _read_battery(self) -> None:
        self.soc_pct = self._read.number(CONF_BATT_SOC)
        self.power_w = ac_power_w(self._read.watts(CONF_BATT_POWER), self.memory.eff)
        self.healthy = healthy(self._health())
        self.memory.feed(counters(self._read.number(CONF_BATT_DC_IN),
                                  self._read.number(CONF_BATT_DC_OUT),
                                  self._read.number(CONF_BATT_AC_IN),
                                  self._read.number(CONF_BATT_AC_OUT)))

    def _plan(self, local: datetime) -> None:
        sky = self.router.sky
        if sky is None:
            self.need = None
            return
        self.need = night_need(local, sky, self.clim_night_w)
        if not self.has_battery:
            return
        outdoor = self._read.number(CONF_OUTDOOR_TEMP)
        mode = mode_of(self._read.text(CONF_CLIM_MODE)) if self.has_clim else None
        order = plan(PlanInputs(
            now=local, soc_pct=self.soc_pct, healthy=self.healthy,
            today=self.router.tempo_today(), tomorrow=self.router.tempo_tomorrow(),
            clim_day_w=self.clim.expected_w(outdoor, mode, night=False), sky=sky,
        ), self.spec(), self.memory.eff)
        self._publish(order)

    def _publish(self, order: BatteryOrder) -> None:
        """Keep the order; tell the bus when what is advised changes."""
        previous, self.order = self.order, order
        if previous is not None and (previous.mode, previous.soc_pct) == (order.mode, order.soc_pct):
            return
        _LOGGER.info("Batterie : %s — %s", order.mode, order.reason)
        self.hass.bus.async_fire(EVENT_BATTERY, {
            "type": order.mode, "soc_cible": order.soc_pct,
            "gain_estime_eur": order.gain_eur, "raison": order.reason,
        })
