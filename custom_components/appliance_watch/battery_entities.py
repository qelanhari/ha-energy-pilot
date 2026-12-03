"""The « Batterie » device: what it holds, what the night needs, the plan.

Every entity here is a view on :class:`battery_manager.BatteryManager`; none
holds state of its own. The battery's exist only with its SoC configured,
the night's with the clim's meter or the battery.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfEnergy, UnitOfPower

from .battery_manager import BatteryManager
from .const import BATTERY
from .coordinator import ApplianceCoordinator
from .entity import QUIET_WRITE_S, ApplianceEntity
from .logic.energy_plan import MODES


class BatteryEntity(ApplianceEntity):
    def __init__(self, coordinator: ApplianceCoordinator, key: str) -> None:
        super().__init__(coordinator, BATTERY, key)

    @property
    def battery(self) -> BatteryManager:
        return self.coordinator.battery


@dataclass(frozen=True, kw_only=True)
class BatterySensorDescription(SensorEntityDescription):
    value: Callable[[BatteryManager], object]
    attributes: Callable[[BatteryManager], dict[str, Any]] | None = None
    needs_battery: bool = True


def _round(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def _usable_attributes(b: BatteryManager) -> dict[str, Any]:
    spec = b.spec()
    return {
        "etat_de_charge_pct": b.soc_pct,
        "plancher_pct": spec.floor_pct,
        "plafond_pct": spec.ceiling_pct,
        "puissance_ac_w": _round(b.power_w, 0),
        "batterie_saine": b.healthy,
    }


def _need_attributes(b: BatteryManager) -> dict[str, Any]:
    need = b.need
    if need is None:
        return {"clim_nuit_w": _round(b.clim_night_w, 0)}
    return {
        "maison_kwh": _round(need.house_kwh),
        "clim_kwh": _round(need.clim_kwh),
        "debut": need.start.isoformat(),
        "fin": need.until.isoformat(),
        "clim_nuit_w": _round(b.clim_night_w, 0),
    }


def _plan_attributes(b: BatteryManager) -> dict[str, Any]:
    order = b.order
    if order is None:
        return {}
    return {"raison": order.reason, "soc_cible_pct": order.soc_pct,
            "gain_estime_eur": order.gain_eur, "pilotage": False}


def _efficiency_attributes(b: BatteryManager) -> dict[str, Any]:
    memory = b.memory
    return {"charge_pct": round(memory.eff.charge * 100, 1),
            "decharge_pct": round(memory.eff.discharge * 100, 1),
            "mesures_charge": memory.charge_samples,
            "mesures_decharge": memory.discharge_samples}


def _clim_attributes(b: BatteryManager) -> dict[str, Any]:
    return {key: f"{round(bin_.mean_w)} W × {bin_.samples} h"
            for key, bin_ in sorted(b.clim.bins.items())}


def _energy(key: str, value: Callable[[BatteryManager], object], **kw: Any
            ) -> BatterySensorDescription:
    return BatterySensorDescription(
        key=key, device_class=SensorDeviceClass.ENERGY_STORAGE,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1, value=value, **kw)


BATTERY_SENSORS: tuple[BatterySensorDescription, ...] = (
    _energy("energie_utilisable", lambda b: _round(b.usable_kwh),
            attributes=_usable_attributes),
    _energy("place_disponible", lambda b: _round(b.headroom_kwh)),
    _energy("besoin_nuit", lambda b: _round(b.need.total_kwh) if b.need else None,
            attributes=_need_attributes, needs_battery=False),
    BatterySensorDescription(
        key="plan_batterie", device_class=SensorDeviceClass.ENUM, options=list(MODES),
        value=lambda b: b.order.mode if b.order else None, attributes=_plan_attributes),
    BatterySensorDescription(
        key="rendement_batterie", entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=PERCENTAGE, state_class=SensorStateClass.MEASUREMENT,
        value=lambda b: round(b.memory.eff.round_trip * 100, 1),
        attributes=_efficiency_attributes),
    BatterySensorDescription(
        key="clim_nuit", entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER, native_unit_of_measurement=UnitOfPower.WATT,
        value=lambda b: _round(b.clim_night_w, 0), attributes=_clim_attributes,
        needs_battery=False),
)


class BatterySensor(BatteryEntity, SensorEntity):
    entity_description: BatterySensorDescription
    _min_write_s = QUIET_WRITE_S

    def __init__(self, coordinator: ApplianceCoordinator,
                 description: BatterySensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> object:
        return self.entity_description.value(self.battery)

    def _milestone(self) -> object:
        return self.available, self.native_value is None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        describe = self.entity_description.attributes
        return describe(self.battery) if describe else None


class HealthyBinarySensor(BatteryEntity, BinarySensorEntity):
    """On while connected and every alarm read and quiet."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "batterie_saine")

    @property
    def is_on(self) -> bool:
        return self.battery.healthy


def battery_sensors(coordinator: ApplianceCoordinator) -> list[SensorEntity]:
    battery = coordinator.battery
    return [BatterySensor(coordinator, description) for description in BATTERY_SENSORS
            if battery.has_battery or (battery.has_clim and not description.needs_battery)]


def battery_binary_sensors(coordinator: ApplianceCoordinator) -> list[BinarySensorEntity]:
    return [HealthyBinarySensor(coordinator)] if coordinator.battery.has_battery else []
