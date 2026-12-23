"""Constants and configuration accessors."""

from __future__ import annotations

from typing import Any, Final

from homeassistant.config_entries import ConfigEntry

DOMAIN: Final = "appliance_watch"
STORAGE_VERSION: Final = 1

# Three watchers, one per machine: the dishwasher nobody measures, the washer
# that reports itself through LG ThinQ, and the dryer read off the meter it
# shares with the washer.
DISHWASHER: Final = "lave_vaisselle"
WASHER: Final = "lave_linge"
DRYER: Final = "seche_linge"

WATCHERS: Final = (DISHWASHER, WASHER, DRYER)
# Before 0.5 the washer and the dryer were one watcher; its store key is read
# once to carry the dryer's learned rhythm over.
LEGACY_LAUNDRY: Final = "buanderie"

CONF_TOTAL: Final = "total_entity"
CONF_MEASURED: Final = "measured_entities"
CONF_OPTIONAL: Final = "optional_entities"
CONF_LAUNDRY_METER: Final = "laundry_meter_entity"
# The washer's ThinQ "current status" sensor. Its remaining-time and total-time
# siblings are found on the same device.
CONF_WASHER_STATUS: Final = "washer_status_entity"

# Solar start of the washer, once armed for remote start. The grid meter is
# signed (negative is export); without it the feature stays off.
CONF_GRID: Final = "grid_entity"
CONF_SOLAR: Final = "solar_entity"
CONF_FORECAST_PEAK: Final = "forecast_peak_entity"
CONF_GOOD_SAVING: Final = "solar_good_saving_pct"
CONF_PRICE: Final = "price_entity"
CONF_FORECAST_NOW: Final = "forecast_now_entity"
CONF_FORECAST_NEXT_HOUR: Final = "forecast_next_hour_entity"
CONF_MIN_SAVING: Final = "solar_min_saving_pct"
# What the sky still holds today, so as not to wait for a sun that will not
# come: Forecast.Solar's remaining energy, and the house's rain flag.
CONF_FORECAST_REMAINING: Final = "forecast_remaining_entity"
CONF_RAIN: Final = "rain_entity"

# Solar router: the water heater and the pool pump, routed on the same
# smoothed grid (CONF_GRID, CONF_SOLAR above). Without the contactor or the
# pump's speed, that load is left alone.
ROUTER: Final = "routeur"
CONF_CONTACTOR: Final = "water_contactor_entity"
CONF_BOOST: Final = "water_boost_entity"
CONF_TANK_TOP: Final = "water_tank_top_entity"
CONF_TANK_MIDDLE: Final = "water_tank_middle_entity"
CONF_HEATER_POWER: Final = "water_heater_power_entity"
CONF_HEATER_ENERGY: Final = "water_heater_energy_entity"
CONF_GARAGE_TEMP: Final = "water_garage_temp_entity"
CONF_OUTDOOR_TEMP: Final = "outdoor_temp_entity"
CONF_TEMPO_COLOR: Final = "tempo_color_entity"
CONF_TEMPO_NEXT: Final = "tempo_next_color_entity"
CONF_TEMPO_HC: Final = "tempo_hc_entity"
CONF_FORECAST_TODAY: Final = "forecast_today_entity"
CONF_FORECAST_TOMORROW: Final = "forecast_tomorrow_entity"
CONF_POOL_SPEED: Final = "pool_speed_entity"
CONF_POOL_WATER_TEMP: Final = "pool_water_temp_entity"
CONF_POOL_AIR_TEMP: Final = "pool_air_temp_entity"
CONF_HEATER_NOMINAL: Final = "water_heater_nominal_w"
CONF_POOL_WARM: Final = "pool_water_warm_c"
# Daily filtration the pool still gets in winter, topped up at off-peak rates.
CONF_WINTER_MINUTES: Final = "pool_winter_daily_minutes"
# Of which at v2/v3, to stir the water: v1 alone lets algae settle.
CONF_WINTER_STIR_MINUTES: Final = "pool_winter_stir_minutes"
# The indicator lamp (logic.indicator): the net draw as a colour while the
# sun shines and the rest of its room is dark. Uses CONF_GRID and CONF_SOLAR.
CONF_INDICATOR_LIGHT: Final = "indicator_light_entity"
CONF_INDICATOR_ROOM: Final = "indicator_room_entity"
CONF_INDICATOR_MIN_PV: Final = "indicator_min_solar_w"
# Lights of the room that do not count as lighting it (a table spot, say).
CONF_INDICATOR_IGNORE: Final = "indicator_ignored_lights"
# The pump's own relay (Shelly 1PM Gen4). Off means unpowered on purpose:
# the router then leaves the speed alone.
CONF_POOL_SWITCH: Final = "pool_switch_entity"
# The solar forecast integration whose hourly curve the router reads
# (Open-Meteo Solar Forecast or Forecast.Solar).
CONF_SOLAR_FORECAST_ENTRY: Final = "solar_forecast_entry"
# Measured draw of the Atlantic heat pump, not its 800 W nameplate.
DEFAULT_HEATER_NOMINAL_W: Final = 650.0

# Home battery (Victron MultiPlus-II, GX) and the clim. Read and learned;
# driven only through the ESS levers below, and only while its switch is on.
# Without the SoC the battery is left out; without the clim's meter, the clim.
BATTERY: Final = "batterie"
CONF_BATT_SOC: Final = "battery_soc_entity"
# DC power at the battery, positive when charging (the GX's convention).
CONF_BATT_POWER: Final = "battery_power_entity"
CONF_BATT_DC_IN: Final = "battery_dc_charged_entity"
CONF_BATT_DC_OUT: Final = "battery_dc_discharged_entity"
# The MultiPlus's own counters, one entity or several summed: everything
# that enters the inverter (from AC in, from AC out) and everything it gives.
CONF_BATT_AC_IN: Final = "battery_ac_charged_entity"
CONF_BATT_AC_OUT: Final = "battery_ac_discharged_entity"
CONF_BATT_CONNECTED: Final = "battery_connected_entity"
CONF_BATT_ALARMS: Final = "battery_alarm_entities"
CONF_BATT_CAPACITY: Final = "battery_capacity_kwh"
CONF_BATT_FLOOR: Final = "battery_floor_pct"
CONF_BATT_CEILING: Final = "battery_ceiling_pct"
# The MultiPlus's AC powers. In minus out is what the inverter/charger takes
# (> 0) or gives, measured — with an external current sensor, "in" is the
# grid and "out" the house, and neither alone is the battery. Without them
# the DC power stands in, through the learned efficiencies.
CONF_BATT_AC_POWER_IN: Final = "battery_ac_input_power_entity"
CONF_BATT_AC_POWER_OUT: Final = "battery_ac_output_power_entity"
# Cell voltages, for the spread shown next to the last full charge.
CONF_BATT_CELLS: Final = "battery_cell_entities"
# Days without a full charge before one is due whatever the cells say (0: never).
CONF_BATT_BALANCE_DAYS: Final = "battery_balance_days"
# The ESS levers, used only while « Pilotage batterie » is on. The grid
# setpoint (Settings/CGwacs/AcPowerSetPoint), and one scheduled-charge slot
# of the GX: its SoC and its enable switch, its start and duration.
CONF_ESS_SETPOINT: Final = "ess_setpoint_entity"
CONF_ESS_STRICT_W: Final = "ess_setpoint_strict_w"
CONF_ESS_RELAXED_W: Final = "ess_setpoint_relaxed_w"
# What the slot is trusted to charge at, below the taper near the top: the
# GX's charge power limit if it is lower than the 3 kW assumed.
CONF_ESS_CHARGE_W: Final = "ess_charge_power_w"
CONF_ESS_SLOT_ENABLED: Final = "ess_slot_enabled_entity"
CONF_ESS_SLOT_SOC: Final = "ess_slot_soc_entity"
CONF_ESS_SLOT_START: Final = "ess_slot_start_entity"
CONF_ESS_SLOT_DURATION: Final = "ess_slot_duration_entity"
CONF_CLIM_POWER: Final = "clim_power_entity"
# The car (logic.car_charge): the number that sets its charging current, what
# the charger draws, and the button that has the car read again. Without the
# first two, the car is left out.
CAR: Final = "voiture"
CONF_CAR_AMPS: Final = "car_amps_entity"
CONF_CAR_POWER: Final = "car_power_entity"
CONF_CAR_REFRESH: Final = "car_refresh_entity"
# Car and battery together, off-peak; less what the water heater takes.
CONF_CAR_BUDGET: Final = "car_battery_budget_w"
CONF_CAR_MAX_AMPS: Final = "car_max_amps"
# The climate entity whose state says heat / cool / off for the whole house.
CONF_CLIM_MODE: Final = "clim_mode_entity"
# The zones (one thermostat per room): learned, each on its own thermostat.
CONF_CLIM_ZONES: Final = "clim_zone_entities"

# The clim planner (observation): which zone is which room, who is home,
# and the calendars that say when. Without the salon zone, it is left out.
CLIMATE: Final = "climat"
CONF_ZONE_SALON: Final = "zone_salon_entity"
CONF_ZONE_BUREAU: Final = "zone_bureau_entity"
CONF_ZONE_PARENTS: Final = "zone_parents_entity"
CONF_ZONE_KIDS: Final = "zone_kids_entities"
CONF_PRESENCE: Final = "presence_entity"
CONF_ME: Final = "me_entity"
CONF_WORKDAY: Final = "workday_entity"
CONF_HOLIDAY_TODAY: Final = "holiday_today_entity"
CONF_HOLIDAY_TOMORROW: Final = "holiday_tomorrow_entity"
CONF_CHLOE_WORK: Final = "chloe_work_calendar"
CONF_COWORK: Final = "cowork_calendar"
CONF_KIDS_CALENDARS: Final = "kids_calendars"
CONF_SALON_LIGHTS: Final = "salon_lights"
CONF_SALON_TV: Final = "salon_tv_entity"
CONF_TRIP_CALENDAR: Final = "trip_calendar"
CONF_SALON_WINDOWS: Final = "salon_windows"
# On: a guest sleeps in the bureau, which then lives as a bedroom.
CONF_GUEST: Final = "guest_entity"
CONF_PEOPLE: Final = "people_entities"
CONF_WOOSMAP_KEY: Final = "woosmap_key"
CONF_PLACE_CALENDARS: Final = "place_calendars"

# Detection knobs surfaced in the Options flow. Their defaults live in the
# logic dataclasses; see README.md for the traces they were measured from.
CONF_STEP_MIN: Final = "step_min_w"
CONF_STEP_MAX: Final = "step_max_w"
CONF_DISHWASHER_NOMINAL: Final = "dishwasher_nominal_minutes"
CONF_DRYER_NOMINAL: Final = "dryer_nominal_minutes"
CONF_DRYER_OFF_DELAY: Final = "dryer_off_delay_minutes"

# How often the watchers re-decide without a new reading. A meter that reports
# on change falls silent exactly when a cycle ends, so the clock has to ask.
TICK_SECONDS: Final = 30


def entry_value(entry: ConfigEntry, key: str, default: Any = None) -> Any:
    """Read a setting: Options first, then the original install data.

    The only way config is read in this integration — reaching into
    ``entry.data`` directly is how a value edited in Options silently stops
    being applied.
    """
    if key in entry.options:
        return entry.options[key]
    return entry.data.get(key, default)
