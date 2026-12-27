"""The « Planificateur clim » device: the plan, its settings, and the clim watch.

Every entity is a view on :class:`climate_planner.ClimatePlanner`. They exist
only when the salon's zone is configured.
"""

from __future__ import annotations

from datetime import time
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.time import TimeEntity
from homeassistant.const import EntityCategory, UnitOfPower, UnitOfTemperature, UnitOfTime
from homeassistant.util import dt as dt_util

from .climate_driver import ClimateDriver
from .climate_planner import (
    DAY_MODES,
    NUMBER_SETTINGS,
    TIME_SETTINGS,
    VACATION_MODES,
    ClimatePlanner,
)
from .const import CLIMATE
from .coordinator import ApplianceCoordinator
from .entity import QUIET_WRITE_S, ApplianceEntity
from .logic.climate_plan import Step, Want, ZonePlan

MAX_STEPS = 12


class ClimateEntity(ApplianceEntity):
    def __init__(self, coordinator: ApplianceCoordinator, key: str) -> None:
        super().__init__(coordinator, CLIMATE, key)

    @property
    def planner(self) -> ClimatePlanner:
        return self.coordinator.planner

    @property
    def driver(self) -> ClimateDriver:
        return self.coordinator.driver


def _short(zone: str) -> str:
    return zone.split(".", 1)[-1].removeprefix("zone_control_")


def _setpoint(want: Want) -> str:
    return "arrêt" if want.target_c is None else f"{want.target_c:g} °C"


def _step(step: Step) -> str:
    return f"{step.start:%H:%M} {_setpoint(step.want)} — {step.want.reason}"


def _zone(plan: ZonePlan) -> dict[str, Any]:
    following = plan.next
    return {"consigne": plan.now.target_c, "raison": plan.now.reason,
            "suivante": _step(following) if following else None,
            "etapes": [_step(step) for step in plan.steps[:MAX_STEPS]]}


class PlanSensor(ClimateEntity, SensorEntity):
    """Now, each room's setpoint; in its attributes, why, and what comes next."""

    _attr_icon = "mdi:home-thermometer"
    _min_write_s = QUIET_WRITE_S

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "plan_clim")

    @property
    def native_value(self) -> str | None:
        plans = self.planner.plans
        if not plans:
            return None
        released = self.driver.released
        return " · ".join(f"{_short(zone)} "
                          f"{'manuel' if zone in released else _setpoint(plan.now)}"
                          for zone, plan in plans.items())[:255]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        planner, occ = self.planner, self.planner.occupancy
        driver = self.driver
        attributes: dict[str, Any] = {}
        for zone, plan in planner.plans.items():
            attributes[_short(zone)] = _zone(plan)
            if driver.driving:
                attributes[_short(zone)]["pilotage"] = driver.status.get(zone)
        if occ is not None:
            today = occ.now.date()
            attributes["maison_occupee"] = occ.inputs.home
            attributes["moi_a_la_maison"] = occ.inputs.me_home
            attributes["ecole_aujourd_hui"] = occ.school_day(today)
            attributes["retour_enfants"] = (f"{occ.kids_back(today):%H:%M}"
                                            if occ.school_day(today) else None)
            attributes["coucher_salon"] = f"{occ.salon_bedtime(today):%H:%M}"
        attributes["pilotage"] = "actif" if driver.driving else "observation"
        return attributes


class ClimWithoutDemandSensor(ClimateEntity, BinarySensorEntity):
    """On after 15 min of the clim drawing ≥ 300 W with every room satisfied."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "clim_sans_demande")

    @property
    def is_on(self) -> bool:
        return self.planner.watch.alert(dt_util.utcnow())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        since = self.planner.watch.since
        return {"depuis": since.isoformat() if since else None}


class VacationSensor(ClimateEntity, BinarySensorEntity):
    """On while away on holiday: the clim at its frost guard, the heater on
    the sun alone, the battery first."""

    _attr_icon = "mdi:bag-suitcase"

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "vacances")

    @property
    def is_on(self) -> bool:
        return self.planner.away

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        planner, trip = self.planner, self.planner.trip
        start, end = (trip.away(planner.settings.trip_back, dt_util.get_default_time_zone())
                      if trip else (None, None))
        return {"mode": planner.vacation_mode,
                "sejour": trip.name if trip else None,
                "du": (None if start is None else f"{start:%Y-%m-%d %H:%M}"
                       if trip and trip.leaves else f"{start:%Y-%m-%d}"),
                "retour": f"{end:%Y-%m-%d %H:%M}" if end else None,
                "chauffe_eau_solaire_seul": planner.water_vacation,
                "chauffe_eau_retour": planner.water_return,
                "loin": planner.far,
                "proche": planner.near,
                "localisation": planner.where.band,
                "lieux": {person.split(".")[-1]: {
                    "lieu": stop.poi.name if stop.poi else None,
                    "type": stop.poi.kind if stop.poi else None,
                    "activite": planner.activity.get(person)}
                    for person, stop in planner.places.stops.items()},
                "retour_activite": (f"{planner.expected:%H:%M}"
                                    if planner.expected else None),
                "plus_proche_km": (round(km, 1) if (km := planner.where.nearest_km(
                    dt_util.now())) is not None else None),
                "arrivee_estimee": (f"{arriving:%H:%M}" if (arriving := planner.where.arriving(
                    dt_util.now())) else None)}


class VacationModeSelect(ClimateEntity, SelectEntity):
    """auto: the calendar decides; on / off: by hand."""

    _attr_icon = "mdi:bag-suitcase-outline"
    _attr_options = list(VACATION_MODES)

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "mode_vacances")

    @property
    def current_option(self) -> str:
        return self.planner.vacation_mode

    async def async_select_option(self, option: str) -> None:
        await self.planner.async_set_vacation_mode(option)
        self.async_write_ha_state()


class DayModeSelect(ClimateEntity, SelectEntity):
    """Today only: as the calendar says, a school day, or holidays."""

    _attr_icon = "mdi:calendar-today"
    _attr_options = list(DAY_MODES)

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "journee")

    @property
    def current_option(self) -> str:
        return self.planner.day_mode()

    async def async_select_option(self, option: str) -> None:
        await self.planner.async_set_day_mode(option)
        self.async_write_ha_state()


class DrivingSwitch(ClimateEntity, SwitchEntity):
    """Off: the plan is shown, nothing written. Kept across restarts."""

    _attr_icon = "mdi:home-thermometer-outline"

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "pilotage_clim")

    @property
    def is_on(self) -> bool:
        return self.driver.driving

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.driver.async_set_driving(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.driver.async_set_driving(False)
        self.async_write_ha_state()


class ZoneDrivingSwitch(ClimateEntity, SwitchEntity):
    """Off: this room is left as it is, the others stay on the plan.

    On by default, kept across restarts; « Pilotage clim » still rules them all.
    """

    _attr_icon = "mdi:home-thermometer-outline"

    def __init__(self, coordinator: ApplianceCoordinator, zone: str) -> None:
        super().__init__(coordinator, f"pilotage_piece_{_short(zone)}")
        self._zone = zone
        self._attr_translation_key = "pilotage_piece"
        self._attr_translation_placeholders = {"piece": self.driver.room_name(zone)}

    @property
    def is_on(self) -> bool:
        return self._zone not in self.driver.released

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.driver.async_set_zone(self._zone, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.driver.async_set_zone(self._zone, False)
        self.async_write_ha_state()


class ResumeButton(ClimateEntity, ButtonEntity):
    """Every driven zone back to the plan, overrides ended."""

    _attr_icon = "mdi:restore"

    def __init__(self, coordinator: ApplianceCoordinator) -> None:
        super().__init__(coordinator, "reprendre_auto")

    async def async_press(self) -> None:
        await self.driver.async_resume()


class SettingTime(ClimateEntity, TimeEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: ApplianceCoordinator, name: str) -> None:
        super().__init__(coordinator, name)
        self._name = name

    @property
    def native_value(self) -> time:
        return getattr(self.planner.settings, self._name)

    async def async_set_value(self, value: time) -> None:
        await self.planner.async_set(self._name, value)
        self.async_write_ha_state()


def _bounds(name: str) -> tuple[float, float, float, str | None]:
    if name.endswith("_water_c"):
        return 40, 60, 1, UnitOfTemperature.CELSIUS
    if name.endswith("_c"):
        return (0, 6, 0.5, UnitOfTemperature.CELSIUS) if "cut" in name else (
            8, 30, 0.5, UnitOfTemperature.CELSIUS)
    if name.endswith("_w"):
        return 300, 4000, 100, UnitOfPower.WATT
    if name.endswith("_pct"):
        return 50, 100, 1, "%"
    if name == "near_km":
        return 1, 50, 1, "km"
    if name.endswith("_km"):
        return 10, 1000, 10, "km"
    if name.endswith("_day"):
        return 0, 7, 1, None
    if name.endswith("_min"):
        return 0, 120, 5, UnitOfTime.MINUTES
    return 0, 48, 0.5, UnitOfTime.HOURS


class SettingNumber(ClimateEntity, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: ApplianceCoordinator, name: str) -> None:
        super().__init__(coordinator, name)
        self._name = name
        low, high, step, unit = _bounds(name)
        self._attr_native_min_value, self._attr_native_max_value = low, high
        self._attr_native_step, self._attr_native_unit_of_measurement = step, unit

    @property
    def native_value(self) -> float:
        return float(getattr(self.planner.settings, self._name))

    async def async_set_native_value(self, value: float) -> None:
        await self.planner.async_set(self._name, float(value))
        self.async_write_ha_state()


def climate_sensors(coordinator: ApplianceCoordinator) -> list[SensorEntity]:
    return [PlanSensor(coordinator)] if coordinator.planner.configured else []


def climate_binary_sensors(coordinator: ApplianceCoordinator) -> list[BinarySensorEntity]:
    if not coordinator.planner.configured:
        return []
    return [ClimWithoutDemandSensor(coordinator), VacationSensor(coordinator)]


def climate_switches(coordinator: ApplianceCoordinator) -> list[SwitchEntity]:
    if not coordinator.planner.configured:
        return []
    return [DrivingSwitch(coordinator),
            *(ZoneDrivingSwitch(coordinator, zone) for zone in coordinator.planner.roles)]


def climate_buttons(coordinator: ApplianceCoordinator) -> list[ButtonEntity]:
    return [ResumeButton(coordinator)] if coordinator.planner.configured else []


def climate_selects(coordinator: ApplianceCoordinator) -> list[SelectEntity]:
    if not coordinator.planner.configured:
        return []
    return [VacationModeSelect(coordinator), DayModeSelect(coordinator)]


def climate_times(coordinator: ApplianceCoordinator) -> list[TimeEntity]:
    if not coordinator.planner.configured:
        return []
    return [SettingTime(coordinator, name) for name in TIME_SETTINGS]


def climate_numbers(coordinator: ApplianceCoordinator) -> list[NumberEntity]:
    if not coordinator.planner.configured:
        return []
    return [SettingNumber(coordinator, name) for name in NUMBER_SETTINGS]
