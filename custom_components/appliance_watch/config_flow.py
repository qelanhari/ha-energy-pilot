"""Install wizard and Options.

The install step asks only what cannot be guessed: which sensor totals the
house, which ones are already metered (so they can be subtracted), which meter
the laundry room shares, and which LG ThinQ sensor reports the washer. Detection thresholds are deliberately *not*
asked for at install — they have sane measured defaults, and they belong in
Options where changing one is a deliberate act.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_BATT_AC_IN,
    CONF_BATT_AC_OUT,
    CONF_BATT_AC_POWER_IN,
    CONF_BATT_AC_POWER_OUT,
    CONF_BATT_ALARMS,
    CONF_BATT_BALANCE_DAYS,
    CONF_BATT_CAPACITY,
    CONF_BATT_CEILING,
    CONF_BATT_CELLS,
    CONF_BATT_CONNECTED,
    CONF_BATT_DC_IN,
    CONF_BATT_DC_OUT,
    CONF_BATT_FLOOR,
    CONF_BATT_POWER,
    CONF_BATT_SOC,
    CONF_CAR_AMPS,
    CONF_CAR_BUDGET,
    CONF_CAR_MAX_AMPS,
    CONF_CAR_POWER,
    CONF_CAR_REFRESH,
    CONF_CHLOE_WORK,
    CONF_COWORK,
    CONF_GUEST,
    CONF_HOLIDAY_TODAY,
    CONF_HOLIDAY_TOMORROW,
    CONF_KIDS_CALENDARS,
    CONF_ME,
    CONF_PRESENCE,
    CONF_SALON_LIGHTS,
    CONF_SALON_TV,
    CONF_SALON_WINDOWS,
    CONF_PEOPLE,
    CONF_WOOSMAP_KEY,
    CONF_PLACE_CALENDARS,
    CONF_TRIP_CALENDAR,
    CONF_WORKDAY,
    CONF_ZONE_BUREAU,
    CONF_ZONE_KIDS,
    CONF_ZONE_PARENTS,
    CONF_ZONE_SALON,
    CONF_CLIM_MODE,
    CONF_CLIM_ZONES,
    CONF_CLIM_POWER,
    CONF_BOOST,
    CONF_CONTACTOR,
    CONF_DISHWASHER_NOMINAL,
    CONF_DRYER_NOMINAL,
    CONF_DRYER_OFF_DELAY,
    CONF_ESS_CHARGE_W,
    CONF_ESS_RELAXED_W,
    CONF_ESS_SETPOINT,
    CONF_ESS_SLOT_DURATION,
    CONF_ESS_SLOT_ENABLED,
    CONF_ESS_SLOT_SOC,
    CONF_ESS_SLOT_START,
    CONF_ESS_STRICT_W,
    CONF_FORECAST_NEXT_HOUR,
    CONF_FORECAST_NOW,
    CONF_FORECAST_PEAK,
    CONF_FORECAST_REMAINING,
    CONF_FORECAST_TODAY,
    CONF_FORECAST_TOMORROW,
    CONF_GARAGE_TEMP,
    CONF_GOOD_SAVING,
    CONF_GRID,
    CONF_HEATER_ENERGY,
    CONF_HEATER_NOMINAL,
    CONF_HEATER_POWER,
    CONF_INDICATOR_IGNORE,
    CONF_INDICATOR_LIGHT,
    CONF_INDICATOR_MIN_PV,
    CONF_INDICATOR_ROOM,
    CONF_LAUNDRY_METER,
    CONF_MEASURED,
    CONF_MIN_SAVING,
    CONF_OPTIONAL,
    CONF_OUTDOOR_TEMP,
    CONF_POOL_AIR_TEMP,
    CONF_POOL_SPEED,
    CONF_POOL_SWITCH,
    CONF_POOL_WARM,
    CONF_POOL_WATER_TEMP,
    CONF_PRICE,
    CONF_RAIN,
    CONF_SOLAR,
    CONF_SOLAR_FORECAST_ENTRY,
    CONF_STEP_MAX,
    CONF_STEP_MIN,
    CONF_TANK_MIDDLE,
    CONF_TANK_TOP,
    CONF_TEMPO_COLOR,
    CONF_TEMPO_HC,
    CONF_TEMPO_NEXT,
    CONF_TOTAL,
    CONF_WASHER_STATUS,
    CONF_WINTER_MINUTES,
    CONF_WINTER_STIR_MINUTES,
    DEFAULT_HEATER_NOMINAL_W,
    DOMAIN,
    entry_value,
)
from .forecast_source import FORECAST_DOMAINS
from .logic.battery import DEFAULT_BALANCE_DAYS, BatterySpec
from .logic.battery_control import SETPOINT_BOUND_W, ChargeRate, SetpointConfig
from .logic.car_charge import CarLimits
from .logic.detector import DryerConfig, PlateauConfig
from .logic.indicator import DEFAULT_MIN_PV_W
from .logic.loads.pool import Thresholds as PoolThresholds
from .logic.solar_start import SolarStartConfig

POWER_SENSOR = selector.EntitySelectorConfig(domain="sensor", device_class="power")
MEASURED = selector.EntitySelector(selector.EntitySelectorConfig(
    domain="sensor", device_class="power", multiple=True))
OPTIONAL = selector.EntitySelector(selector.EntitySelectorConfig(
    domain="sensor", multiple=True))
ANY_SENSOR = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
RAIN = selector.EntitySelector(selector.EntitySelectorConfig(
    domain=["binary_sensor", "input_boolean"]))
SWITCH = selector.EntitySelector(selector.EntitySelectorConfig(domain="switch"))
BOOST = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["switch", "number"]))
NUMBER = selector.EntitySelector(selector.EntitySelectorConfig(domain="number"))
BINARY = selector.EntitySelector(selector.EntitySelectorConfig(domain="binary_sensor"))
LIGHT = selector.EntitySelector(selector.EntitySelectorConfig(domain="light"))
CLIMATES = selector.EntitySelector(selector.EntitySelectorConfig(
    domain="climate", multiple=True))
LIGHTS = selector.EntitySelector(selector.EntitySelectorConfig(domain="light", multiple=True))
TEMPERATURE = selector.EntitySelector(selector.EntitySelectorConfig(
    domain="sensor", device_class="temperature"))
ENERGY = selector.EntitySelector(selector.EntitySelectorConfig(
    domain="sensor", device_class="energy"))
ENERGIES = selector.EntitySelector(selector.EntitySelectorConfig(
    domain="sensor", device_class="energy", multiple=True))
# Its remaining-time and total-time siblings are found on the same device.
WASHER_STATUS = selector.EntitySelector(selector.EntitySelectorConfig(
    domain="sensor", integration="lg_thinq", device_class="enum"))


# The battery step's entities, each optional: empty leaves its part out.
BATTERY_ENTITIES: tuple[tuple[str, selector.EntitySelector], ...] = (
    (CONF_BATT_SOC, selector.EntitySelector(selector.EntitySelectorConfig(
        domain="sensor", device_class="battery"))),
    (CONF_BATT_POWER, selector.EntitySelector(POWER_SENSOR)),
    (CONF_BATT_AC_POWER_IN, selector.EntitySelector(POWER_SENSOR)),
    (CONF_BATT_AC_POWER_OUT, selector.EntitySelector(POWER_SENSOR)),
    (CONF_BATT_DC_IN, ENERGY), (CONF_BATT_DC_OUT, ENERGY),
    (CONF_BATT_AC_IN, ENERGIES), (CONF_BATT_AC_OUT, ENERGIES),
    (CONF_BATT_CONNECTED, BINARY),
    (CONF_ESS_SETPOINT, NUMBER),
    (CONF_ESS_SLOT_ENABLED, SWITCH), (CONF_ESS_SLOT_SOC, NUMBER),
    (CONF_ESS_SLOT_START, selector.EntitySelector(selector.EntitySelectorConfig(domain="time"))),
    (CONF_ESS_SLOT_DURATION, NUMBER),
    (CONF_CLIM_POWER, selector.EntitySelector(POWER_SENSOR)),
    (CONF_CLIM_MODE, selector.EntitySelector(selector.EntitySelectorConfig(domain="climate"))),
)


def _install_schema() -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_TOTAL): selector.EntitySelector(POWER_SENSOR),
        vol.Required(CONF_MEASURED): MEASURED,
        vol.Optional(CONF_OPTIONAL, default=[]): OPTIONAL,
        vol.Required(CONF_LAUNDRY_METER): selector.EntitySelector(POWER_SENSOR),
        vol.Required(CONF_WASHER_STATUS): WASHER_STATUS,
    })


def _number(minimum: float, maximum: float, step: float = 1,
            unit: str | None = None) -> selector.NumberSelector:
    return selector.NumberSelector(selector.NumberSelectorConfig(
        min=minimum, max=maximum, step=step, unit_of_measurement=unit,
        mode=selector.NumberSelectorMode.BOX))


def _optional_entity(entry: ConfigEntry, key: str,
                     chooser: selector.EntitySelector) -> dict:
    """An entity that may be left empty — which switches its feature off."""
    return {vol.Optional(key, description={
        "suggested_value": entry_value(entry, key)}): chooser}


class ApplianceWatchConfigFlow(ConfigFlow, domain=DOMAIN):
    """Install wizard."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None
                              ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=_install_schema())
        return self.async_create_entry(title="Home Energy Pilot", data=user_input)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> ApplianceWatchOptionsFlow:
        return ApplianceWatchOptionsFlow()


class ApplianceWatchOptionsFlow(OptionsFlow):
    """The metered loads, the washer's sensor and the detection thresholds.

    ``self.config_entry`` is injected by Home Assistant. The washer's sensor is
    here too, because an entry installed before 0.5 has none to start with; the
    metered loads, because a new metered appliance must be subtracted too.
    """

    def __init__(self) -> None:
        self._appliances: dict[str, Any] = {}

    async def async_step_init(self, user_input: dict[str, Any] | None = None
                              ) -> ConfigFlowResult:
        if user_input is not None:
            self._appliances = user_input
            return await self.async_step_routeur()

        entry = self.config_entry
        plateau, dryer, solar = PlateauConfig(), DryerConfig(), SolarStartConfig()
        schema = vol.Schema({
            vol.Required(CONF_MEASURED, default=entry_value(
                entry, CONF_MEASURED, [])): MEASURED,
            vol.Optional(CONF_OPTIONAL, default=entry_value(
                entry, CONF_OPTIONAL, [])): OPTIONAL,
            vol.Required(CONF_WASHER_STATUS, description={
                "suggested_value": entry_value(entry, CONF_WASHER_STATUS)}): WASHER_STATUS,
            **_optional_entity(entry, CONF_GRID, selector.EntitySelector(POWER_SENSOR)),
            **_optional_entity(entry, CONF_SOLAR, selector.EntitySelector(POWER_SENSOR)),
            **_optional_entity(entry, CONF_PRICE, ANY_SENSOR),
            **_optional_entity(entry, CONF_FORECAST_NOW, ANY_SENSOR),
            **_optional_entity(entry, CONF_FORECAST_NEXT_HOUR, ANY_SENSOR),
            **_optional_entity(entry, CONF_FORECAST_PEAK, ANY_SENSOR),
            **_optional_entity(entry, CONF_FORECAST_REMAINING, ANY_SENSOR),
            **_optional_entity(entry, CONF_RAIN, RAIN),
            vol.Required(CONF_GOOD_SAVING, default=entry_value(
                entry, CONF_GOOD_SAVING, solar.good_saving * 100)): _number(0, 100, 5, "%"),
            vol.Required(CONF_MIN_SAVING, default=entry_value(
                entry, CONF_MIN_SAVING, solar.min_saving * 100)): _number(0, 100, 5, "%"),
            vol.Required(CONF_STEP_MIN, default=entry_value(
                entry, CONF_STEP_MIN, plateau.step_min_w)): _number(500, 4000, 10, "W"),
            vol.Required(CONF_STEP_MAX, default=entry_value(
                entry, CONF_STEP_MAX, plateau.step_max_w)): _number(500, 4000, 10, "W"),
            vol.Required(CONF_DISHWASHER_NOMINAL, default=entry_value(
                entry, CONF_DISHWASHER_NOMINAL,
                plateau.nominal.total_seconds() / 60)): _number(10, 300, 1, "min"),
            vol.Required(CONF_DRYER_NOMINAL, default=entry_value(
                entry, CONF_DRYER_NOMINAL,
                dryer.nominal.total_seconds() / 60)): _number(10, 300, 1, "min"),
            vol.Required(CONF_DRYER_OFF_DELAY, default=entry_value(
                entry, CONF_DRYER_OFF_DELAY,
                dryer.off_delay.total_seconds() / 60)): _number(1, 30, 1, "min"),
        })
        return self.async_show_form(step_id="init", data_schema=schema)

    async def async_step_routeur(self, user_input: dict[str, Any] | None = None
                                 ) -> ConfigFlowResult:
        """The solar router: left empty, the water heater and pump are untouched."""
        if user_input is not None:
            self._appliances = {**self._appliances, **user_input}
            return await self.async_step_batterie()

        entry = self.config_entry
        entities = (
            (CONF_CONTACTOR, SWITCH), (CONF_BOOST, BOOST),
            (CONF_TANK_TOP, TEMPERATURE), (CONF_TANK_MIDDLE, TEMPERATURE),
            (CONF_HEATER_POWER, selector.EntitySelector(POWER_SENSOR)),
            (CONF_HEATER_ENERGY, ENERGY), (CONF_GARAGE_TEMP, TEMPERATURE),
            (CONF_OUTDOOR_TEMP, TEMPERATURE), (CONF_TEMPO_COLOR, ANY_SENSOR),
            (CONF_TEMPO_NEXT, ANY_SENSOR), (CONF_TEMPO_HC, BINARY),
            (CONF_FORECAST_TODAY, ANY_SENSOR), (CONF_FORECAST_TOMORROW, ANY_SENSOR),
            (CONF_POOL_SPEED, NUMBER), (CONF_POOL_SWITCH, SWITCH),
            (CONF_POOL_WATER_TEMP, TEMPERATURE), (CONF_POOL_AIR_TEMP, TEMPERATURE),
        )
        schema: dict[Any, Any] = {}
        sources = [selector.SelectOptionDict(value=source.entry_id,
                                             label=f"{source.title} ({source.domain})")
                   for domain in FORECAST_DOMAINS
                   for source in self.hass.config_entries.async_entries(domain)]
        if sources:
            schema.update(_optional_entity(entry, CONF_SOLAR_FORECAST_ENTRY,
                                           selector.SelectSelector(selector.SelectSelectorConfig(
                                               options=sources))))
        for key, chooser in entities:
            schema.update(_optional_entity(entry, key, chooser))
        schema[vol.Required(CONF_HEATER_NOMINAL, default=entry_value(
            entry, CONF_HEATER_NOMINAL, DEFAULT_HEATER_NOMINAL_W))] = _number(200, 3000, 10, "W")
        schema[vol.Required(CONF_POOL_WARM, default=entry_value(
            entry, CONF_POOL_WARM, PoolThresholds().water_warm_c))] = _number(15, 35, 0.5, "°C")
        schema[vol.Required(CONF_WINTER_MINUTES, default=entry_value(
            entry, CONF_WINTER_MINUTES, PoolThresholds().winter_daily_minutes))] = _number(
                0, 600, 15, "min")
        schema[vol.Required(CONF_WINTER_STIR_MINUTES, default=entry_value(
            entry, CONF_WINTER_STIR_MINUTES, PoolThresholds().winter_stir_minutes))] = _number(
                0, 120, 5, "min")
        schema.update(_optional_entity(entry, CONF_INDICATOR_LIGHT, LIGHT))
        schema.update(_optional_entity(entry, CONF_INDICATOR_ROOM, LIGHT))
        schema[vol.Optional(CONF_INDICATOR_IGNORE, default=entry_value(
            entry, CONF_INDICATOR_IGNORE, []))] = LIGHTS
        schema[vol.Required(CONF_INDICATOR_MIN_PV, default=entry_value(
            entry, CONF_INDICATOR_MIN_PV, DEFAULT_MIN_PV_W))] = _number(0, 3000, 50, "W")
        return self.async_show_form(step_id="routeur", data_schema=vol.Schema(schema))

    async def async_step_batterie(self, user_input: dict[str, Any] | None = None
                                  ) -> ConfigFlowResult:
        """The home battery and the clim; the ESS levers stay unused until
        « Pilotage batterie » is switched on."""
        if user_input is not None:
            self._appliances = {**self._appliances, **user_input}
            return await self.async_step_climat()

        entry = self.config_entry
        spec, setpoint = BatterySpec(), SetpointConfig()
        schema: dict[Any, Any] = {}
        for key, chooser in BATTERY_ENTITIES:
            schema.update(_optional_entity(entry, key, chooser))
        schema[vol.Optional(CONF_BATT_ALARMS, default=entry_value(
            entry, CONF_BATT_ALARMS, []))] = OPTIONAL
        schema[vol.Optional(CONF_CLIM_ZONES, default=entry_value(
            entry, CONF_CLIM_ZONES, []))] = CLIMATES
        schema[vol.Required(CONF_BATT_CAPACITY, default=entry_value(
            entry, CONF_BATT_CAPACITY, spec.capacity_kwh))] = _number(1, 100, 0.01, "kWh")
        schema[vol.Required(CONF_BATT_FLOOR, default=entry_value(
            entry, CONF_BATT_FLOOR, spec.floor_pct))] = _number(0, 50, 5, "%")
        schema[vol.Required(CONF_BATT_CEILING, default=entry_value(
            entry, CONF_BATT_CEILING, spec.ceiling_pct))] = _number(50, 100, 5, "%")
        schema[vol.Optional(CONF_BATT_CELLS, default=entry_value(
            entry, CONF_BATT_CELLS, []))] = OPTIONAL
        schema[vol.Required(CONF_BATT_BALANCE_DAYS, default=entry_value(
            entry, CONF_BATT_BALANCE_DAYS, DEFAULT_BALANCE_DAYS))] = _number(0, 90, 1, "d")
        schema[vol.Required(CONF_ESS_STRICT_W, default=entry_value(
            entry, CONF_ESS_STRICT_W, setpoint.strict_w))] = _number(
                -SETPOINT_BOUND_W, 0, 10, "W")
        schema[vol.Required(CONF_ESS_RELAXED_W, default=entry_value(
            entry, CONF_ESS_RELAXED_W, setpoint.relaxed_w))] = _number(
                0, SETPOINT_BOUND_W, 10, "W")
        schema[vol.Required(CONF_ESS_CHARGE_W, default=entry_value(
            entry, CONF_ESS_CHARGE_W, ChargeRate().bulk_w))] = _number(500, 5000, 100, "W")
        return self.async_show_form(step_id="batterie", data_schema=vol.Schema(schema))

    async def async_step_climat(self, user_input: dict[str, Any] | None = None
                                ) -> ConfigFlowResult:
        """The clim planner: left without the salon's zone, it is off. It only
        observes — nothing is written to the clim."""
        if user_input is not None:
            self._appliances = {**self._appliances, **user_input}
            return await self.async_step_voiture()

        entry = self.config_entry
        schema: dict[Any, Any] = {}
        for key, chooser in CLIMATE_ENTITIES:
            schema.update(_optional_entity(entry, key, chooser))
        for key, chooser in CLIMATE_LISTS:
            schema[vol.Optional(key, default=entry_value(entry, key, []))] = chooser
        return self.async_show_form(step_id="climat", data_schema=vol.Schema(schema))

    async def async_step_voiture(self, user_input: dict[str, Any] | None = None
                                 ) -> ConfigFlowResult:
        """The car: without its current and the charger's power, it is off.
        Nothing is sent until « Pilotage voiture » is switched on."""
        if user_input is not None:
            return self.async_create_entry(data={**self._appliances, **user_input})

        entry, limits = self.config_entry, CarLimits()
        schema: dict[Any, Any] = {}
        for key, chooser in (
                (CONF_CAR_AMPS, NUMBER), (CONF_CAR_POWER, selector.EntitySelector(POWER_SENSOR)),
                (CONF_CAR_REFRESH, selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="button")))):
            schema.update(_optional_entity(entry, key, chooser))
        schema[vol.Required(CONF_CAR_BUDGET, default=entry_value(
            entry, CONF_CAR_BUDGET, limits.budget_w))] = _number(3000, 11000, 100, "W")
        schema[vol.Required(CONF_CAR_MAX_AMPS, default=entry_value(
            entry, CONF_CAR_MAX_AMPS, limits.max_amps))] = _number(limits.min_amps, 32, 1, "A")
        return self.async_show_form(step_id="voiture", data_schema=vol.Schema(schema))


ZONE = selector.EntitySelector(selector.EntitySelectorConfig(domain="climate"))
CALENDAR = selector.EntitySelector(selector.EntitySelectorConfig(domain="calendar"))
CLIMATE_ENTITIES: tuple[tuple[str, Any], ...] = (
    (CONF_WOOSMAP_KEY, selector.TextSelector(selector.TextSelectorConfig(
        type=selector.TextSelectorType.PASSWORD))),
    (CONF_ZONE_SALON, ZONE), (CONF_ZONE_BUREAU, ZONE), (CONF_ZONE_PARENTS, ZONE),
    (CONF_PRESENCE, selector.EntitySelector(selector.EntitySelectorConfig(
        domain=["input_boolean", "binary_sensor"]))),
    (CONF_ME, selector.EntitySelector(selector.EntitySelectorConfig(
        domain=["person", "device_tracker", "input_boolean", "binary_sensor"]))),
    (CONF_GUEST, selector.EntitySelector(selector.EntitySelectorConfig(
        domain=["input_boolean", "binary_sensor"]))),
    (CONF_WORKDAY, BINARY), (CONF_HOLIDAY_TODAY, ANY_SENSOR),
    (CONF_HOLIDAY_TOMORROW, ANY_SENSOR),
    (CONF_CHLOE_WORK, CALENDAR), (CONF_COWORK, CALENDAR), (CONF_TRIP_CALENDAR, CALENDAR),
    (CONF_SALON_TV, selector.EntitySelector(selector.EntitySelectorConfig(
        domain="media_player"))),
)
CLIMATE_LISTS: tuple[tuple[str, selector.EntitySelector], ...] = (
    (CONF_ZONE_KIDS, CLIMATES),
    (CONF_KIDS_CALENDARS, selector.EntitySelector(selector.EntitySelectorConfig(
        domain="calendar", multiple=True))),
    (CONF_SALON_LIGHTS, LIGHTS),
    (CONF_SALON_WINDOWS, selector.EntitySelector(selector.EntitySelectorConfig(
        domain="binary_sensor", multiple=True))),
    (CONF_PEOPLE, selector.EntitySelector(selector.EntitySelectorConfig(
        domain="person", multiple=True))),
    (CONF_PLACE_CALENDARS, selector.EntitySelector(selector.EntitySelectorConfig(
        domain="calendar", multiple=True))),
)
