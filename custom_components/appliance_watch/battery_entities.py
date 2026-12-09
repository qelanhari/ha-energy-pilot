"""The « Batterie » device: what it holds, what the night needs, the plan,
and the switch that lets the pilot drive the ESS.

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
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfEnergy, UnitOfPower

from homeassistant.util import dt as dt_util

from .battery_manager import BatteryManager
from .const import BATTERY
from .coordinator import ApplianceCoordinator
from .entity import QUIET_WRITE_S, ApplianceEntity
from .logic.clim_profile import DAY_TYPES
from .logic.energy_plan import MODES
from .logic.zone_thermal import COOL, HEAT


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
    # Shown only once rooms are given (clim zones in the Options).
    needs_zones: bool = False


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
        "derniere_charge_complete": (b.memory.last_full.isoformat()
                                     if b.memory.last_full else None),
        "charge_complete_due": b.balance_due,
        "ecart_cellules_mv": b.cell_spread_mv,
        "ecart_cellules_haut_de_charge_mv": b.memory.top_spread_mv,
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
    order, setpoint, heat = b.order, b.setpoint, b.view.day_heat
    return {
        "raison": order.reason if order else None,
        "soc_cible_pct": order.soc_pct if order else None,
        "gain_estime_eur": order.gain_eur if order else None,
        "debut_charge": start.isoformat() if (start := b.charge_start(dt_util.now())) else None,
        "batterie_tenue_des": hold.isoformat() if (hold := b.hold_start(dt_util.now())) else None,
        "pilotage": b.driving,
        "consigne_reseau_w": setpoint.watts if setpoint else None,
        "raison_consigne": setpoint.reason if setpoint else None,
        "priorite": "batterie" if b.view.first else "appareils",
        "soleil_stable": heat.sun_steady if heat else None,
    }


def _efficiency_attributes(b: BatteryManager) -> dict[str, Any]:
    memory = b.memory
    return {"charge_pct": round(memory.eff.charge * 100, 1),
            "decharge_pct": round(memory.eff.discharge * 100, 1),
            "mesures_charge": memory.charge_samples,
            "mesures_decharge": memory.discharge_samples}


def _clim_attributes(b: BatteryManager) -> dict[str, Any]:
    bins: dict[str, Any] = {key: f"{round(bin_.mean_w)} W × {bin_.samples} h"
                            for key, bin_ in sorted(b.clim.bins.items())}
    profile = b.clim_profile
    if profile is not None:
        for kind in DAY_TYPES:
            bins[f"profil_{kind}_w"] = [round(w) for w in profile.hours(kind)]
    return bins


def _zone_attributes(b: BatteryManager) -> dict[str, Any]:
    """Per room: heating speed, losses, sun, and how much it rests on."""
    rooms: dict[str, Any] = {}
    for entity_id in sorted(b.zone_ids):
        if (zone := b.zones.get(entity_id)) is None:
            continue
        drift = zone.drift()
        rooms[entity_id.removeprefix("climate.")] = {
            "chauffe_c_h": _round(zone.rate_c_h(HEAT), 2),
            "froid_c_h": _round(zone.rate_c_h(COOL), 2),
            "pertes_par_h": _round(drift[0], 3) if drift else None,
            "soleil_c_h_par_kw": _round(drift[1], 2) if drift else None,
            "heures_a_l_arret": zone.free_samples,
        }
    return rooms


def _zones_learned(b: BatteryManager) -> int:
    return sum(1 for entity_id in b.zone_ids if (zone := b.zones.get(entity_id)) is not None
               and zone.drift() is not None
               and (zone.rate_c_h(HEAT) is not None or zone.rate_c_h(COOL) is not None))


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
    BatterySensorDescription(
        key="clim_pieces", entity_category=EntityCategory.DIAGNOSTIC,
        value=_zones_learned, attributes=_zone_attributes, needs_battery=False,
        needs_zones=True),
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


class BatteryDrivingSwitch(BatteryEntity, SwitchEntity):
    """Off by default: the plan and the setpoint are shown, nothing is written.

    On, the pilot moves the GX's grid setpoint and its charge slot, and lets
    the water heater count on the battery by day. Off again, the setpoint
    goes back to its relaxed value and the slot is disarmed.
    """

    _attr_icon = "mdi:home-battery"

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "pilotage_batterie")

    @property
    def is_on(self) -> bool:
        return self.battery.driving

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.battery.async_set_driving(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.battery.async_set_driving(False)
        self.async_write_ha_state()


def battery_switches(coordinator: ApplianceCoordinator) -> list[SwitchEntity]:
    return [BatteryDrivingSwitch(coordinator)] if coordinator.battery.can_drive else []


def battery_sensors(coordinator: ApplianceCoordinator) -> list[SensorEntity]:
    battery = coordinator.battery
    return [BatterySensor(coordinator, description) for description in BATTERY_SENSORS
            if _shown(battery, description)]


def _shown(battery: BatteryManager, description: BatterySensorDescription) -> bool:
    if description.needs_zones:
        return bool(battery.zone_ids)
    return battery.has_battery or (battery.has_clim and not description.needs_battery)


def battery_binary_sensors(coordinator: ApplianceCoordinator) -> list[BinarySensorEntity]:
    return [HealthyBinarySensor(coordinator)] if coordinator.battery.has_battery else []
