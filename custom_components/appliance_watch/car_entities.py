"""The « Voiture » device: the current the pilot wants, and its switch."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import UnitOfElectricCurrent

from .car_manager import CarManager
from .const import CAR
from .coordinator import ApplianceCoordinator
from .entity import QUIET_WRITE_S, ApplianceEntity


class CarEntity(ApplianceEntity):
    def __init__(self, coordinator: ApplianceCoordinator, key: str) -> None:
        super().__init__(coordinator, CAR, key)

    @property
    def car(self) -> CarManager:
        return self.coordinator.car


class CarCurrentSensor(CarEntity, SensorEntity):
    """Unknown while the pilot has nothing to say: by day, unplugged, or a
    night without a battery charge."""

    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_suggested_display_precision = 0
    _attr_icon = "mdi:car-electric"
    _min_write_s = QUIET_WRITE_S

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "courant_voulu")

    @property
    def native_value(self) -> int | None:
        return self.car.wanted_amps

    def _milestone(self) -> object:
        return self.available, self.native_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        order = self.car.order
        return {
            "raison": order.reason if order else None,
            "place_batterie_w": round(order.battery_w, -2) if order else None,
            "place_chauffe_eau_w": round(order.heater_w) if order else None,
            "budget_w": self.car.limits().budget_w,
            "courant_regle_a": self.car.amps,
            "echecs": self.car.failures,
            "pilotage": self.car.driving,
        }


class CarDrivingSwitch(CarEntity, SwitchEntity):
    """Off by default: the wanted current is shown, nothing is sent."""

    _attr_icon = "mdi:car-electric"

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "pilotage_voiture")

    @property
    def is_on(self) -> bool:
        return self.car.driving

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.car.async_set_driving(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.car.async_set_driving(False)
        self.async_write_ha_state()


class DishwasherTonightSwitch(CarEntity, SwitchEntity):
    """On by default, and back on every night: a dishwasher may start, its
    margin is kept. Off, the car may use the whole subscription."""

    _attr_icon = "mdi:dishwasher"

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "lave_vaisselle_cette_nuit")

    @property
    def is_on(self) -> bool:
        return self.car.dishwasher_expected

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.car.async_set_dishwasher(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.car.async_set_dishwasher(False)
        self.async_write_ha_state()


def car_sensors(coordinator: ApplianceCoordinator) -> list[SensorEntity]:
    return [CarCurrentSensor(coordinator)] if coordinator.car.configured else []


def car_switches(coordinator: ApplianceCoordinator) -> list[SwitchEntity]:
    if not coordinator.car.configured:
        return []
    return [CarDrivingSwitch(coordinator), DishwasherTonightSwitch(coordinator)]
