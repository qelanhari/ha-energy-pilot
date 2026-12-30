"""Home Assistant side of the home battery and the clim: read, learn, plan —
and, while « Pilotage batterie » is on, move the ESS's two levers.

The judgement is in :mod:`logic.battery`, :mod:`logic.climate_model`,
:mod:`logic.night_need`, :mod:`logic.energy_plan`, :mod:`logic.day_heat` and
:mod:`logic.battery_control`. This reads the GX, the MultiPlus, the clim's
meter and the Tempo colours, keeps what was learned, publishes the night's
plan, and tells the router what the battery hides from the meter.

Two levers, both the GX's own, both safe if Home Assistant dies:

* the grid setpoint — a few tens of watts either side of zero, bounded in
  ``battery_control``, put back to its relaxed value when the integration
  unloads or Home Assistant stops;
* one scheduled-charge slot — the GX ends it by itself, at its SoC or at the
  end (05:55).

Off, nothing is written: the plan and the wanted setpoint are only shown.

What survives a restart: the learned efficiencies, their counter anchors, the
day of the last full charge, the clim model and the switch. Not the hour
being watched, nor the plan, nor the sun's steadiness: all rebuilt in minutes.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BATT_AC_IN,
    CONF_BATT_AC_OUT,
    CONF_BATT_AC_POWER_IN,
    CONF_BOOST,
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
    CONF_CLIM_MODE,
    CONF_CLIM_POWER,
    CONF_CLIM_ZONES,
    CONF_CONTACTOR,
    CONF_ESS_CHARGE_W,
    CONF_ESS_RELAXED_W,
    CONF_ESS_SETPOINT,
    CONF_ESS_SLOT_DURATION,
    CONF_ESS_SLOT_ENABLED,
    CONF_ESS_SLOT_SOC,
    CONF_ESS_SLOT_START,
    CONF_ESS_STRICT_W,
    CONF_OUTDOOR_TEMP,
    CONF_SOLAR,
    CONF_TEMPO_HC,
    DOMAIN,
    STORAGE_VERSION,
    entry_value,
)
from .logic.battery import (
    DEFAULT_BALANCE_DAYS,
    BatteryMemory,
    BatterySpec,
    Health,
    ac_power_w,
    balance_due,
    cell_spread_mv,
    counters,
    effective_spec,
    headroom_kwh,
    healthy,
    is_full,
    memory_as_dict,
    memory_from_dict,
    usable_kwh,
)
from .logic.battery_control import (
    BatteryView,
    ChargeRate,
    Setpoint,
    SetpointConfig,
    SunWatch,
    WriteBudget,
    battery_first,
    bounded,
    held_soc,
    hold_start,
    is_peak,
    keep_start,
    latest_start,
    needs_write,
    slot_minutes,
    slot_soc,
    slot_wanted,
    wanted_setpoint,
)
from .logic.clim_profile import ClimDraw, ClimProfile
from .logic.climate_model import (
    RECENT_TAU_S,
    ClimModel,
    mode_of,
    model_as_dict,
    model_from_dict,
    smooth,
)
from .logic.day_heat import DayHeat, SunSteadiness
from .logic.energy_plan import CHARGE_MODES, HOLD, SLOT_MODES, BatteryOrder, PlanInputs, plan
from .logic.history_replay import Replayed
from .logic.night_need import NightNeed, night_need
from .logic.tempo import is_rouge
from .logic.vacant import feed_idle, vacant_clim, vacant_sky
from .logic.zone_thermal import (ZoneReading, ZoneThermal, reading_of, thermal_as_dict,
                                 thermal_from_dict)
from .readings import Reader, Readings
from .solar_router import SolarRouter

_LOGGER = logging.getLogger(__name__)
EVENT_BATTERY = f"{DOMAIN}_batterie"
SAVE_DELAY_S = 60
# After a start, how long an unread Tempo colour leaves the GX setpoint alone.
STARTUP_GRACE = timedelta(minutes=10)


class BatteryManager:
    """Reads the battery and the clim; learns; plans; drives the ESS if asked."""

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
        self.driving = False
        self.soc_pct: float | None = None
        self.power_w: float | None = None
        self.healthy = False
        self.clim_night_w: float | None = None
        self.clim_recent_w: float | None = None  # the clim's draw, smoothed
        self.clim_idle_w = 0.0  # away, no room warmed; persisted
        self.clim_profile: ClimProfile | None = None
        self.zones: dict[str, ZoneThermal] = {}
        self.need: NightNeed | None = None
        self.order: BatteryOrder | None = None
        self.setpoint: Setpoint | None = None
        self.view = BatteryView()
        # Away on holiday (set by the clim planner): the battery is served
        # before the heater, which runs on what it cannot take.
        self.vacation = False
        # Away until the eve of the return: the night is planned on the empty
        # house (`logic.vacant`), and no balancing is finished on the grid.
        self.vacation_night = False
        # The hours the clim plan warms a room (set by the clim planner after
        # each plan); None until it has planned once.
        self.warmed_hours: frozenset[datetime] | None = None
        self.sun = SunWatch()
        self._started = dt_util.now()
        self.steadiness = SunSteadiness()
        self._budget = WriteBudget()
        self._last_at: datetime | None = None

    # ------------------------------------------------------------ settings

    @property
    def has_battery(self) -> bool:
        return self._read.entity(CONF_BATT_SOC) is not None

    @property
    def has_clim(self) -> bool:
        return self._read.entity(CONF_CLIM_POWER) is not None

    @property
    def zone_ids(self) -> list[str]:
        return list(entry_value(self.entry, CONF_CLIM_ZONES, []) or [])

    @property
    def configured(self) -> bool:
        return self.has_battery or self.has_clim or bool(self.zone_ids)

    @property
    def measures_power(self) -> bool:
        """The battery's power can be put back into the meter."""
        return self.has_battery and (
            self._read.entity(CONF_BATT_POWER) is not None or self._measures_ac)

    @property
    def _measures_ac(self) -> bool:
        return (self._read.entity(CONF_BATT_AC_POWER_IN) is not None
                and self._read.entity(CONF_BATT_AC_POWER_OUT) is not None)

    @property
    def can_drive(self) -> bool:
        """At least one lever is configured: the switch has something to do."""
        return self.has_battery and bool(
            self._read.entity(CONF_ESS_SETPOINT) or self._read.entity(CONF_ESS_SLOT_ENABLED))

    def base_spec(self) -> BatterySpec:
        base = BatterySpec()
        return BatterySpec(
            capacity_kwh=float(entry_value(self.entry, CONF_BATT_CAPACITY, base.capacity_kwh)),
            floor_pct=float(entry_value(self.entry, CONF_BATT_FLOOR, base.floor_pct)),
            ceiling_pct=float(entry_value(self.entry, CONF_BATT_CEILING, base.ceiling_pct)),
        )

    @property
    def balance_due(self) -> bool:
        days = float(entry_value(self.entry, CONF_BATT_BALANCE_DAYS, DEFAULT_BALANCE_DAYS))
        return balance_due(self.memory.since, dt_util.now().date(), days,
                           self.memory.top_spread_mv)

    def spec(self) -> BatterySpec:
        """The battery with today's ceiling: 100 % on Rouge, its eve, or when
        a full charge is due."""
        rouge = is_rouge(self.router.tempo_today()) or is_rouge(self.router.tempo_tomorrow())
        return effective_spec(self.base_spec(), rouge=rouge, balancing=self.balance_due)

    def setpoint_config(self) -> SetpointConfig:
        base = SetpointConfig()
        return SetpointConfig(
            strict_w=float(entry_value(self.entry, CONF_ESS_STRICT_W, base.strict_w)),
            relaxed_w=float(entry_value(self.entry, CONF_ESS_RELAXED_W, base.relaxed_w)))

    def charge_rate(self) -> ChargeRate:
        return ChargeRate(bulk_w=float(entry_value(
            self.entry, CONF_ESS_CHARGE_W, ChargeRate().bulk_w)))

    def charge_start(self, local: datetime) -> datetime | None:
        """When tonight's charge must begin to end at 05:55; None without one."""
        order, soc = self.order, self.soc_pct
        if order is None or order.mode not in CHARGE_MODES or order.soc_pct is None or soc is None:
            return None
        return latest_start(local, soc, order.soc_pct, self.base_spec(), self.memory.eff,
                            self.charge_rate())

    # --------------------------------------------------------- persistence

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        try:
            self.clim_idle_w = max(0.0, float(data.get("clim_vide_w") or 0.0))
        except (TypeError, ValueError):
            self.clim_idle_w = 0.0
        self.memory = memory_from_dict(data.get("batterie"))
        self.clim = model_from_dict(data.get("clim"))
        self.zones = {entity_id: thermal_from_dict(zone)
                      for entity_id, zone in (data.get("zones") or {}).items()}
        self.driving = bool(data.get("pilotage", False))
        self._budget = WriteBudget.from_dict(data.get("ecritures_gx"))

    def _as_dict(self) -> dict[str, Any]:
        return {"batterie": memory_as_dict(self.memory), "clim_vide_w": self.clim_idle_w,
                "clim": model_as_dict(self.clim),
                "zones": {entity_id: thermal_as_dict(zone)
                          for entity_id, zone in self.zones.items()
                          if entity_id in self.zone_ids},
                "pilotage": self.driving, "ecritures_gx": self._budget.as_dict()}

    def _save(self) -> None:
        self._store.async_delay_save(self._as_dict, SAVE_DELAY_S)

    async def async_adopt(self, learned: Replayed) -> None:
        """What history taught replaces what was learned: the clim's hours and
        bins (with a meter), and each configured room. A model history taught
        nothing (no statistics, no rows) never wipes the one learned live.
        Saved at once."""
        if learned.clim is not None and self.has_clim and learned.clim.hours:
            self.clim = learned.clim
        for entity_id, zone in learned.zones.items():
            if entity_id in self.zone_ids and (zone.rates or zone.free_samples):
                self.zones[entity_id] = zone
        await self.async_flush()

    async def async_flush(self) -> None:
        """Written now: a delayed save is only flushed when HA stops, and a
        reload would read back a stale file (07/12: the clim model lost)."""
        await self._store.async_save(self._as_dict())

    async def async_set_driving(self, enabled: bool) -> None:
        """Off hands the ESS back as it was found: relaxed, slot disarmed."""
        if not enabled and self.driving:
            await self.async_release(slot=True)
        self.driving = enabled
        await self._store.async_save(self._as_dict())

    # ------------------------------------------------------------- reading

    @property
    def usable_kwh(self) -> float | None:
        return usable_kwh(self.soc_pct, self.spec(), self.memory.eff)

    @property
    def headroom_kwh(self) -> float | None:
        return headroom_kwh(self.soc_pct, self.spec(), self.memory.eff)

    @property
    def cell_spread_mv(self) -> float | None:
        cells = entry_value(self.entry, CONF_BATT_CELLS, []) or []
        return cell_spread_mv([self._number_of(entity) for entity in cells])

    def _number_of(self, entity_id: str) -> float | None:
        try:
            return float(self._read.text_of(entity_id))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    def _health(self) -> Health:
        alarms = tuple(self._read.text_of(entity)
                       for entity in entry_value(self.entry, CONF_BATT_ALARMS, []) or [])
        return Health(connected=self._read.is_on(CONF_BATT_CONNECTED), alarms=alarms)

    def _ac_power(self) -> float | None:
        """Measured at the MultiPlus when both sides are given; else from DC."""
        if self._measures_ac:
            ac_in = self._read.watts(CONF_BATT_AC_POWER_IN)
            ac_out = self._read.watts(CONF_BATT_AC_POWER_OUT)
            return None if ac_in is None or ac_out is None else ac_in - ac_out
        return ac_power_w(self._read.watts(CONF_BATT_POWER), self.memory.eff)

    def _clim_draw(self, local: datetime) -> ClimDraw | None:
        """The clim hour by hour (the hour under way never below what it
        draws lately). 0 without a clim; None while unknown."""
        if not self.has_clim:
            return 0.0
        mode = mode_of(self._read.text(CONF_CLIM_MODE))
        return self.clim.profile(local, self._read.number(CONF_OUTDOOR_TEMP), mode,
                                 self.clim_recent_w)

    def _pv_w(self) -> float | None:
        smooth = self.router.memory.pv_smooth_w
        return smooth if smooth is not None else self._read.watts(CONF_SOLAR)

    def _is_hc(self) -> bool | None:
        return self._read.is_on(CONF_TEMPO_HC)

    # ------------------------------------------------------------- the tick

    def observe(self, now: datetime) -> BatteryView:
        """Before the router: what the battery does, and what the day allows."""
        if not self.has_battery:
            return self.view
        local = dt_util.as_local(now)
        self._read_battery(local)
        pv = self._pv_w()
        producing = self.sun.feed(local, pv, self.setpoint_config())
        sky = self.router.sky
        self.steadiness.feed(local, pv, sky.pv_w(local) if sky else None)
        full = is_full(self.soc_pct, self.spec())
        heat = DayHeat(usable_kwh=self.usable_kwh, full=full,
                       producing=producing, sun_steady=self.steadiness.steady,
                       sun_ratio=self.steadiness.ratio,
                       charging_w=max(self.power_w or 0.0, 0.0),
                       capacity_kwh=usable_kwh(100.0, replace(self.base_spec(), ceiling_pct=100.0),
                                               self.memory.eff),
                       round_trip=self.memory.eff.round_trip,
                       clim_w=self._clim_draw(local),
                       boost=bool(entry_value(self.entry, CONF_BOOST)),
                       asap=self.router.return_at is not None)
        today = self.router.tempo_today()
        driven = self.driving and self.healthy
        self.view = BatteryView(
            ac_w=self.power_w if self.measures_power else None,
            first=self.vacation or battery_first(local, today, self._is_hc()),
            # A day known Rouge gives way to nothing; a full battery stores
            # nothing the pump could take.
            pool_ahead=self.vacation and not is_rouge(today) and not full,
            # The heater counts on the battery only when it is driven and well,
            # and never away: what it stores is for the clim and the return.
            day_heat=heat if driven and not self.vacation else None,
            away=driven and self.vacation,
            # Unread, the pump is left to its own rules.
            full=full if self.measures_power and self.soc_pct is not None else None)
        return self.view

    async def process(self, now: datetime) -> None:
        """After the router: learn, plan, and drive if asked."""
        if not self.configured:
            return
        local = dt_util.as_local(now)
        self._learn_clim(local, now)
        self._plan(local)
        if self.has_battery:
            await self._drive(local)
        self._last_at = now
        self._save()

    def _learn_clim(self, local: datetime, now: datetime) -> None:
        elapsed = (now - self._last_at).total_seconds() if self._last_at else 0.0
        outdoor = self._read.number(CONF_OUTDOOR_TEMP)
        mode = mode_of(self._read.text(CONF_CLIM_MODE))
        if self.has_clim:
            watts = self._read.watts(CONF_CLIM_POWER)
            self.clim.feed(local, outdoor, watts, mode, elapsed)
            self.clim_recent_w = smooth(self.clim_recent_w, watts, elapsed, RECENT_TAU_S)
            self.clim_idle_w = feed_idle(self.clim_idle_w, local, watts, elapsed,
                                         away=self.vacation_night,
                                         warmed=self.warmed_hours or frozenset())
            self.clim_night_w = self.clim.expected_w(outdoor, mode, night=True)
        pv = self._pv_w()
        for entity_id in self.zone_ids:
            self.zones.setdefault(entity_id, ZoneThermal()).feed(
                local, self._zone_reading(entity_id), outdoor, pv, mode, elapsed)

    def _zone_reading(self, entity_id: str) -> ZoneReading:
        """A zone through its own thermostat: on (auto, heat, cool) or off."""
        state = self._read.state_of(entity_id)
        if state is None:
            return ZoneReading(None, None, None)
        return reading_of(state.state, state.attributes)

    def _read_battery(self, local: datetime) -> None:
        self.soc_pct = self._read.number(CONF_BATT_SOC)
        self.power_w = self._ac_power()
        self.healthy = healthy(self._health())
        self.memory.saw(self.soc_pct, local.date(), self.cell_spread_mv)
        self.memory.feed(counters(self._read.number(CONF_BATT_DC_IN),
                                  self._read.number(CONF_BATT_DC_OUT),
                                  self._read.total(CONF_BATT_AC_IN),
                                  self._read.total(CONF_BATT_AC_OUT)))

    def _plan(self, local: datetime) -> None:
        sky = self.router.sky
        draw = self._clim_draw(local)
        if self.vacation_night:
            # After a start, neither the clim's plan nor the forecast is there
            # yet: no order, an armed slot stays (a charge raised to the
            # ceiling meanwhile would not come down).
            if self.warmed_hours is None or (
                    (sky is None or draw is None) and local - self._started < STARTUP_GRACE):
                return
            sky = vacant_sky(sky)
            draw = vacant_clim(draw, self.warmed_hours, self.clim_idle_w)
        self.clim_profile = draw if isinstance(draw, ClimProfile) else None
        mode = mode_of(self._read.text(CONF_CLIM_MODE))
        known = self.clim_night_w is not None or self.clim.knows_night(local, mode)
        night = draw if known else None
        self.need = night_need(local, sky, night) if sky else None
        if not self.has_battery:
            return
        order = plan(PlanInputs(
            now=local, soc_pct=self.soc_pct, healthy=self.healthy,
            today=self.router.tempo_today(), tomorrow=self.router.tempo_tomorrow(),
            clim_day_w=draw, sky=sky,
            balance_due=self.balance_due and not self.vacation_night,
            away=self.vacation_night,
            export_w=max(0.0, -self.setpoint_config().strict_w),
        ), self.base_spec(), self.memory.eff)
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

    # ------------------------------------------------------------- driving

    async def _drive(self, local: datetime) -> None:
        """The wanted setpoint is always worked out, for display; written
        and the slot moved only while driving."""
        heating = (self._read.is_on(CONF_CONTACTOR) is True
                   and self.view.day_heat is not None)
        self.setpoint = wanted_setpoint(
            local, healthy=self.healthy, producing=self.sun.producing,
            colour=self.router.tempo_today(), is_hc=self._is_hc(), heating=heating,
            cfg=self.setpoint_config())
        if not self.driving:
            return
        if (self.router.tempo_today() is None and local - self._started < STARTUP_GRACE
                and self._colour_matters(local, heating)):
            # Tempo still loading after a restart: its colour taken for Rouge
            # spent two GX writes for one tick. The GX keeps what it has.
            await self._drive_slot(local)
            return
        await self._drive_setpoint(local, self.setpoint)
        await self._drive_slot(local)

    def _colour_matters(self, local: datetime, heating: bool) -> bool:
        """Whether Rouge and Bleu would want different setpoints now."""
        def wanted(colour: str) -> float:
            return wanted_setpoint(
                local, healthy=self.healthy, producing=self.sun.producing, colour=colour,
                is_hc=self._is_hc(), heating=heating, cfg=self.setpoint_config()).watts
        return wanted("Rouge") != wanted("Bleu")

    async def _drive_setpoint(self, local: datetime, wanted: Setpoint) -> None:
        entity = self._read.entity(CONF_ESS_SETPOINT)
        actual = self._read.number(CONF_ESS_SETPOINT)
        if (entity is None or not needs_write(wanted.watts, actual)
                or not self._budget.allows(local, self.setpoint_config(), wanted.watts)):
            return
        # Spent even when refused: a GX that says no is not asked every tick.
        self._budget.spend(local)
        await self._call("number", "set_value",
                         {"entity_id": entity, "value": wanted.watts}, wanted.reason)

    def hold_start(self, local: datetime) -> datetime | None:
        """From when tonight's battery is held, before its charge or kept for
        tomorrow; None without."""
        order, soc = self.order, self.soc_pct
        if order is None or order.mode not in SLOT_MODES or order.soc_pct is None or soc is None:
            return None
        if order.mode == HOLD:
            return keep_start(local, soc, order.soc_pct)
        return hold_start(local, soc, order.soc_pct)

    def off_peak(self, local: datetime) -> bool:
        return not is_peak(local, self._is_hc())

    @property
    def slot_charging(self) -> bool:
        """The slot is armed above the SoC: charging, not merely holding."""
        target = self._read.number(CONF_ESS_SLOT_SOC)
        return (self._read.is_on(CONF_ESS_SLOT_ENABLED) is True and self.soc_pct is not None
                and target is not None and target > self.soc_pct)

    def _slot_target(self, local: datetime, order: BatteryOrder) -> float | None:
        start, soc = self.charge_start(local), self.soc_pct
        if order.mode == HOLD:
            return None if soc is None or order.soc_pct is None else held_soc(soc, order.soc_pct)
        if start is None or soc is None or order.soc_pct is None:
            return order.soc_pct
        return slot_soc(local, soc, order.soc_pct, start)

    async def _drive_slot(self, local: datetime) -> None:
        entity = self._read.entity(CONF_ESS_SLOT_ENABLED)
        enabled = self._read.is_on(CONF_ESS_SLOT_ENABLED)
        order = self.order
        starts = [t for t in (self.hold_start(local), self.charge_start(local)) if t]
        wanted = slot_wanted(local, order.mode if order else None, enabled,
                             min(starts) if starts else None)
        if entity is None or wanted is None:
            return
        if wanted and enabled:
            await self._raise_slot(local, order)
            return
        if wanted == enabled:
            return
        if not wanted:
            await self._call("switch", "turn_off", {"entity_id": entity},
                             "fin des heures creuses : créneau de charge désarmé")
            return
        target = self._slot_target(local, order) if order else None
        if order is None or target is None or not await self._prepare_slot(local, target, order):
            return
        reason = (order.reason if order.mode == HOLD or target == order.soc_pct
                  else "batterie tenue jusqu'à la charge")
        await self._call("switch", "turn_on", {"entity_id": entity}, reason)

    async def _raise_slot(self, local: datetime, order: BatteryOrder | None) -> None:
        """A held battery gets its target once the charge must begin."""
        if order is None or order.mode not in CHARGE_MODES or order.soc_pct is None:
            return
        entity, actual = self._read.entity(CONF_ESS_SLOT_SOC), self._read.number(CONF_ESS_SLOT_SOC)
        if entity is None or actual is None or actual >= order.soc_pct:
            return
        if self._slot_target(local, order) == order.soc_pct:
            await self._call("number", "set_value",
                             {"entity_id": entity, "value": order.soc_pct}, order.reason)

    async def _prepare_slot(self, local: datetime, target: float, order: BatteryOrder) -> bool:
        """The slot from this minute to 05:55, to ``target``. Each value
        is written only if it differs; any refusal leaves the slot disarmed."""
        begins, minutes = f"{local:%H:%M}:00", slot_minutes(local)
        start = self._read.entity(CONF_ESS_SLOT_START)
        duration = self._read.entity(CONF_ESS_SLOT_DURATION)
        soc = self._read.entity(CONF_ESS_SLOT_SOC)
        if start is None or duration is None or soc is None:
            return False
        if self._read.text(CONF_ESS_SLOT_START) != begins and not await self._call(
                "time", "set_value", {"entity_id": start, "time": begins}, order.reason):
            return False
        if self._read.number(CONF_ESS_SLOT_DURATION) != minutes and not await self._call(
                "number", "set_value", {"entity_id": duration, "value": minutes}, order.reason):
            return False
        if self._read.number(CONF_ESS_SLOT_SOC) == target:
            return True
        return await self._call("number", "set_value", {
            "entity_id": soc, "value": target}, order.reason)

    async def async_release(self, *, slot: bool = False) -> None:
        """Hand the ESS back: the relaxed setpoint, whatever the write budget,
        and the slot disarmed. Only when the switch goes off: over a restart
        the GX keeps its setpoint, which is bounded
        (``battery_control.SETPOINT_BOUND_W``)."""
        if not self.driving:
            return
        relaxed = bounded(self.setpoint_config().relaxed_w)
        entity = self._read.entity(CONF_ESS_SETPOINT)
        if entity and needs_write(relaxed, self._read.number(CONF_ESS_SETPOINT)):
            await self._call("number", "set_value", {"entity_id": entity, "value": relaxed},
                             "pilotage batterie rendu : consigne au repos")
        enabled = self._read.entity(CONF_ESS_SLOT_ENABLED)
        if slot and enabled and self._read.is_on(CONF_ESS_SLOT_ENABLED):
            await self._call("switch", "turn_off", {"entity_id": enabled},
                             "pilotage batterie rendu : créneau désarmé")

    async def _call(self, domain: str, service: str, data: dict[str, Any],
                    reason: str) -> bool:
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.warning("Batterie : %s.%s refusé (%s) : %s", domain, service, reason, err)
            return False
        _LOGGER.info("Batterie : %s.%s %s — %s", domain, service, data, reason)
        self.hass.bus.async_fire(EVENT_BATTERY, {
            "type": "commande", "service": f"{domain}.{service}", **data, "raison": reason})
        return True
