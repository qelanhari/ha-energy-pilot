"""Home Assistant side of the car's charge: read, decide, and set its current.

The judgement is in :mod:`logic.car_charge`. It acts only while its switch is
on, off-peak, the car charging at home, on a night the battery is charged from
the grid. Any other night the car is left alone, but for one thing: a current
the pilot had lowered is given back the next time the car charges.

The car is reached over Bluetooth, which is slow and sometimes fails: orders
go out in the background, one at a time, and are tried again. The battery's
charge never waits for the car. A car that does not follow is told on the bus
(``appliance_watch_voiture``, type ``injoignable``).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .battery_manager import BatteryManager
from .const import (
    CONF_BOOST,
    CONF_CAR_AMPS,
    CONF_CAR_BUDGET,
    CONF_CAR_MAX_AMPS,
    CONF_CAR_POWER,
    CONF_CAR_REFRESH,
    CONF_CONTACTOR,
    CONF_GRID,
    DOMAIN,
    STORAGE_VERSION,
    entry_value,
)
from .logic.battery_control import slot_end
from .logic.car_charge import (
    CHARGING_W,
    CarInputs,
    CarLimits,
    CarOrder,
    CarRegulator,
    reads_low,
)
from .readings import Reader, Readings

_LOGGER = logging.getLogger(__name__)
EVENT_CAR = f"{DOMAIN}_voiture"
# After an order, the time the car takes to follow and to be read again.
SETTLE = timedelta(seconds=60)
RETRY = timedelta(seconds=30)
RETRY_SLOW = timedelta(minutes=2)
FAILURES_BEFORE_ALERT = 4
REFRESH_EVERY = timedelta(minutes=3)


class CarManager:
    """Sets the car's charging current on the nights the battery is charged."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, state: Reader,
                 battery: BatteryManager) -> None:
        self.hass = hass
        self.entry = entry
        self.battery = battery
        self._read = Readings(entry, state)
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.voiture")
        self.driving = False
        self.order: CarOrder | None = None
        self.wanted_amps: int | None = None
        self.failures = 0
        self._regulator = CarRegulator(self.limits())
        # The morning of the night under way, once the battery was to charge.
        self._night: date | None = None
        # The night the owner said no dishwasher would run.
        self._no_dishwasher: date | None = None
        # The pilot left the car below its full current.
        self._lowered = False
        self._busy = False
        self._next_try: datetime | None = None
        self._refreshed_at: datetime | None = None

    # ------------------------------------------------------------ settings

    @property
    def configured(self) -> bool:
        return (self.battery.has_battery and self._read.entity(CONF_CAR_AMPS) is not None
                and self._read.entity(CONF_CAR_POWER) is not None)

    def limits(self) -> CarLimits:
        base = CarLimits()
        return CarLimits(
            budget_w=float(entry_value(self.entry, CONF_CAR_BUDGET, base.budget_w)),
            max_amps=int(entry_value(self.entry, CONF_CAR_MAX_AMPS, base.max_amps)))

    @property
    def amps(self) -> float | None:
        return self._read.number(CONF_CAR_AMPS)

    @property
    def top_amps(self) -> int:
        """The full current: the setting, or less if the car itself says so."""
        state = self._read.state_of(self._read.entity(CONF_CAR_AMPS))
        top = self.limits().max_amps
        own = state.attributes.get("max") if state is not None else None
        # An old reading (16 A, unplugged) must not cap a car drawing more.
        if own is None or reads_low(self.car_w, self.amps, self.limits()):
            return top
        return min(top, int(own))

    @property
    def car_w(self) -> float | None:
        return self._read.watts(CONF_CAR_POWER)

    # --------------------------------------------------------- persistence

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.driving = bool(data.get("pilotage", False))
        self._lowered = bool(data.get("abaissee", False))
        self._night = dt_util.parse_date(data.get("nuit") or "")
        self._no_dishwasher = dt_util.parse_date(data.get("sans_lave_vaisselle") or "")

    async def async_flush(self) -> None:
        await self._store.async_save({
            "pilotage": self.driving, "abaissee": self._lowered,
            "nuit": self._night.isoformat() if self._night else None,
            "sans_lave_vaisselle": (self._no_dishwasher.isoformat()
                                    if self._no_dishwasher else None)})

    async def async_set_driving(self, enabled: bool) -> None:
        self.driving = enabled
        await self.async_flush()

    @property
    def dishwasher_expected(self) -> bool:
        """Yes unless told otherwise, for the coming night only."""
        return self._no_dishwasher != slot_end(dt_util.now()).date()

    async def async_set_dishwasher(self, expected: bool) -> None:
        self._no_dishwasher = None if expected else slot_end(dt_util.now()).date()
        await self.async_flush()

    # ------------------------------------------------------------- the tick

    async def process(self, now: datetime) -> None:
        """After the battery: its plan and its slot are this tick's."""
        if not self.configured:
            return
        local = dt_util.as_local(now)
        charging = (self.car_w or 0.0) > CHARGING_W
        if not self.battery.off_peak(local) or not charging:
            self.order = self.wanted_amps = None
            self.failures = 0
            return
        if await self._charge_night(local):
            self.order = self._regulator.order(self._inputs(local))
            self.wanted_amps = min(
                self.top_amps, self._regulator.settled(local, self.order, self.amps))
        elif self._lowered:
            top = self.top_amps
            self.order = CarOrder(top, "courant normal rendu à la voiture")
            self.wanted_amps = top
        else:
            self.order = self.wanted_amps = None
            return
        if self.driving:
            self._drive(local, self.wanted_amps, self.order.reason)

    async def _charge_night(self, local: datetime) -> bool:
        """Once the battery is to be charged tonight, and until the morning:
        charged, the plan forgets it, and the car still has to go back up."""
        night = slot_end(local).date()
        if self._night != night and (self.battery.charge_start(local) is not None
                                     or self.battery.slot_charging):
            self._night = night
            await self.async_flush()
        return self._night == night

    def _inputs(self, local: datetime) -> CarInputs:
        router = self.battery.router
        water = router.snapshot.water if router.snapshot else None
        middle = water.tank_middle_c if water else None
        floor = router.water_thresholds().rouge_eve_floor_c
        return CarInputs(
            now=local, grid_w=self._read.watts(CONF_GRID), car_w=self.car_w,
            battery_w=self.battery.power_w,
            battery_charging=self.battery.slot_charging,
            battery_starts_at=self.battery.charge_start(local) if self.battery.driving else None,
            heater_on=(self._read.is_on(CONF_CONTACTOR) is True
                       or (self._read.number(CONF_BOOST) or 0.0) > 0.5),
            heater_waiting=router.memory.water.hc_deferred is not None,
            heater_expected=middle is None or middle < floor,
            heater_w=water.heater_power_w if water else None,
            dishwasher=self.dishwasher_expected)

    # ------------------------------------------------------------- driving

    def _drive(self, local: datetime, wanted: int, reason: str) -> None:
        if self._busy or (self._next_try is not None and local < self._next_try):
            return
        amps = self.amps
        if amps is None:
            self._failed(local, "voiture non lue")
            return
        if reads_low(self.car_w, amps, self.limits()) and self._may_refresh(local):
            self._refreshed_at = local
            self._launch(self._refresh(local))
            return
        if int(amps) == wanted:
            self.failures = 0
            if self._lowered and wanted >= self.top_amps:
                self._lowered = False
                self.hass.async_create_task(self.async_flush())
            return
        self._launch(self._set_amps(local, wanted, reason))

    def _may_refresh(self, local: datetime) -> bool:
        return (self._read.entity(CONF_CAR_REFRESH) is not None
                and (self._refreshed_at is None or local - self._refreshed_at >= REFRESH_EVERY))

    def _launch(self, work: Any) -> None:
        """In the background: Bluetooth may take a minute, the house does not wait."""
        self._busy = True
        self.entry.async_create_background_task(self.hass, self._guarded(work),
                                                f"{DOMAIN}_voiture")

    async def _guarded(self, work: Any) -> None:
        try:
            await work
        finally:
            self._busy = False

    async def _refresh(self, local: datetime) -> None:
        try:
            await self.hass.services.async_call(
                "button", "press", {"entity_id": self._read.entity(CONF_CAR_REFRESH)},
                blocking=True)
        except (HomeAssistantError, ValueError) as err:
            self._failed(local, str(err))

    async def _set_amps(self, local: datetime, wanted: int, reason: str) -> None:
        data = {"entity_id": self._read.entity(CONF_CAR_AMPS), "value": wanted}
        if wanted < self.top_amps and not self._lowered:
            # Before the order: lost on the way back, it may have been taken.
            self._lowered = True
            await self.async_flush()
        try:
            await self.hass.services.async_call("number", "set_value", data, blocking=True)
        except (HomeAssistantError, ValueError) as err:
            self._failed(local, str(err))
            return
        self.failures = 0
        self._next_try = local + SETTLE
        _LOGGER.info("Voiture : %s A — %s", wanted, reason)
        self.hass.bus.async_fire(EVENT_CAR, {"type": "commande", "amperes": wanted,
                                             "raison": reason})

    def _failed(self, local: datetime, why: str) -> None:
        self.failures += 1
        self._next_try = local + (RETRY if self.failures < FAILURES_BEFORE_ALERT else RETRY_SLOW)
        _LOGGER.info("Voiture : ordre non passé (%s fois) : %s", self.failures, why)
        if self.failures == FAILURES_BEFORE_ALERT:
            _LOGGER.warning("Voiture : elle ne répond pas, son courant reste à %s A", self.amps)
            self.hass.bus.async_fire(EVENT_CAR, {
                "type": "injoignable", "amperes": self.amps, "amperes_voulus": self.wanted_amps,
                "raison": why})


__all__ = ["EVENT_CAR", "CarManager"]
