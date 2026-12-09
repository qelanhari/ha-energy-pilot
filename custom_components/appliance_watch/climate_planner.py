"""Home Assistant side of the clim planner — observation only.

The judgement is in :mod:`logic.occupancy`, :mod:`logic.climate_plan` and
:mod:`logic.clim_watch`. This reads presence, the calendars, the zones and
what the battery learned of each room, keeps the household's settings, and
publishes the plan. **Nothing is written to the clim**: the old automations
keep driving it while the plan is compared with what they do.

What survives a restart: the settings. Not the plan (rebuilt on the first
tick), nor the calendars (read again at once, then every half-hour).
"""

from __future__ import annotations

import logging
from dataclasses import asdict, fields, replace
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .battery_manager import BatteryManager
from .const import (
    CONF_CHLOE_WORK,
    CONF_CLIM_POWER,
    CONF_COWORK,
    CONF_HOLIDAY_TODAY,
    CONF_HOLIDAY_TOMORROW,
    CONF_KIDS_CALENDARS,
    CONF_ME,
    CONF_OUTDOOR_TEMP,
    CONF_PRESENCE,
    CONF_SALON_LIGHTS,
    CONF_SALON_TV,
    CONF_WORKDAY,
    CONF_ZONE_BUREAU,
    CONF_ZONE_KIDS,
    CONF_ZONE_PARENTS,
    CONF_ZONE_SALON,
    DOMAIN,
    STORAGE_VERSION,
    entry_value,
)
from .logic.clim_watch import ClimWatch
from .logic.climate_plan import BUREAU, KIDS, PARENTS, SALON, Energy, Room, ZonePlan, plan_house
from .logic.occupancy import HouseInputs, HouseSettings, Occupancy, Span
from .logic.tempo import is_rouge
from .logic.zone_thermal import HEAT, ZONE_ACTION
from .readings import Reader, Readings

_LOGGER = logging.getLogger(__name__)

CALENDAR_EVERY = timedelta(minutes=30)
CALENDAR_AHEAD = timedelta(hours=48)
# The holiday sensor's word for a school day.
NOT_HOLIDAY = "Pas en vacances"
COWORK_WORD = "cowork"
SAVE_DELAY_S = 10

TIME_SETTINGS = tuple(f.name for f in fields(HouseSettings) if f.type in (time, "time"))
NUMBER_SETTINGS = tuple(f.name for f in fields(HouseSettings) if f.type in (float, "float"))


class ClimatePlanner:
    """Reads the house, plans each zone; writes nothing to the clim."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, state: Reader,
                 battery: BatteryManager) -> None:
        self.hass = hass
        self.entry = entry
        self.battery = battery
        self._read = Readings(entry, state)
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.climat")
        self.settings = HouseSettings()
        self.plans: dict[str, ZonePlan] = {}
        self.roles: dict[str, str] = {}
        self.watch = ClimWatch()
        self.occupancy: Occupancy | None = None
        self._events: dict[str, tuple[Span, ...]] = {}
        self._events_at: datetime | None = None

    # ------------------------------------------------------------ settings

    @property
    def configured(self) -> bool:
        return bool(self._read.entity(CONF_ZONE_SALON))

    def zone_roles(self) -> dict[str, str]:
        roles: dict[str, str] = {}
        for key, role in ((CONF_ZONE_SALON, SALON), (CONF_ZONE_BUREAU, BUREAU),
                          (CONF_ZONE_PARENTS, PARENTS)):
            if zone := self._read.entity(key):
                roles[zone] = role
        for zone in entry_value(self.entry, CONF_ZONE_KIDS, []) or []:
            roles[zone] = KIDS
        return roles

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.settings = settings_from_dict(data.get("reglages"))
        self.roles = self.zone_roles()

    def _as_dict(self) -> dict[str, Any]:
        return {"reglages": settings_as_dict(self.settings)}

    async def async_set(self, name: str, value: time | float) -> None:
        """A setting changed from its entity: kept at once, planned again."""
        self.settings = replace(self.settings, **{name: value})  # type: ignore[arg-type]
        await self._store.async_save(self._as_dict())
        self._plan(dt_util.utcnow())

    async def async_flush(self) -> None:
        await self._store.async_save(self._as_dict())

    # ------------------------------------------------------------- process

    async def process(self, now: datetime) -> None:
        if not self.configured:
            return
        if self._events_at is None or now - self._events_at >= CALENDAR_EVERY:
            await self._read_calendars(now)
        self.watch.feed(now, self._read.watts(CONF_CLIM_POWER), self._calling())
        self._plan(now)

    def _plan(self, now: datetime) -> None:
        local = dt_util.as_local(now)
        self.occupancy = Occupancy(local, self._inputs(local), self.settings)
        self.plans = plan_house(local, self.occupancy, self._rooms(), self._energy())

    def _rooms(self) -> dict[str, Room]:
        rooms = {}
        for zone, role in self.roles.items():
            state = self._read.state_of(zone)
            temp = _float(state.attributes.get("current_temperature")) if state else None
            learned = self.battery.zones.get(zone)
            drift = learned.drift() if learned else None
            rooms[zone] = Room(role, temp_c=temp,
                               rate_c_h=learned.rate_c_h(HEAT) if learned else None,
                               loss_per_h=drift[0] if drift else None)
        return rooms

    def _energy(self) -> Energy:
        router = self.battery.router
        return Energy(rouge_today=is_rouge(router.tempo_today()),
                      rouge_tomorrow=is_rouge(router.tempo_tomorrow()),
                      soc_pct=self.battery.soc_pct,
                      outdoor_c=self._read.number(CONF_OUTDOOR_TEMP))

    def _calling(self) -> bool | None:
        """Some zone conditions its room (ha-atlantic ≥ 1.4.6); None if unread."""
        actions = []
        for zone in self.roles:
            state = self._read.state_of(zone)
            action = state.attributes.get("hvac_action") if state else None
            actions.append(ZONE_ACTION.get(str(action)) if action is not None else None)
        if any(actions):
            return True
        return None if not actions or None in actions else False

    def _inputs(self, local: datetime) -> HouseInputs:
        presence = self._read.state_of(self._read.entity(CONF_PRESENCE))
        me = self._read.text(CONF_ME)
        return HouseInputs(
            home=None if presence is None else presence.state == "on",
            home_since=dt_util.as_local(presence.last_changed) if presence else None,
            me_home=None if me is None else me in ("home", "on"),
            workday_today=self._read.is_on(CONF_WORKDAY),
            holiday_today=_holiday(self._read.text(CONF_HOLIDAY_TODAY)),
            holiday_tomorrow=_holiday(self._read.text(CONF_HOLIDAY_TOMORROW)),
            chloe_work=self._events.get(CONF_CHLOE_WORK, ()),
            cowork=self._events.get(CONF_COWORK, ()),
            kids_away=self._events.get(CONF_KIDS_CALENDARS, ()),
            salon_dark_since=self._salon_dark_since(),
            tv_on=self._read.text(CONF_SALON_TV) == "playing")

    def _salon_dark_since(self) -> datetime | None:
        lights = entry_value(self.entry, CONF_SALON_LIGHTS, []) or []
        states = [self._read.state_of(light) for light in lights]
        if not states or any(state is None or state.state != "off" for state in states):
            return None
        return dt_util.as_local(max(state.last_changed for state in states))

    # ----------------------------------------------------------- calendars

    async def _read_calendars(self, now: datetime) -> None:
        self._events_at = now
        start = dt_util.start_of_local_day()
        for key in (CONF_CHLOE_WORK, CONF_COWORK, CONF_KIDS_CALENDARS):
            setting = entry_value(self.entry, key)
            calendars = [setting] if isinstance(setting, str) else list(setting or [])
            spans: list[Span] = []
            for calendar in calendars:
                spans += await self._events_of(calendar, start, now + CALENDAR_AHEAD,
                                               cowork_only=key == CONF_COWORK)
            self._events[key] = tuple(spans)

    async def _events_of(self, calendar: str, start: datetime, end: datetime, *,
                         cowork_only: bool) -> list[Span]:
        try:
            response = await self.hass.services.async_call(
                "calendar", "get_events",
                {"entity_id": calendar, "start_date_time": start, "end_date_time": end},
                blocking=True, return_response=True)
        except HomeAssistantError as err:
            _LOGGER.warning("Calendrier %s illisible : %s", calendar, err)
            return []
        found = response.get(calendar) if isinstance(response, dict) else None
        events = found.get("events", []) if isinstance(found, dict) else []
        spans = []
        for event in events if isinstance(events, list) else []:
            if not isinstance(event, dict):
                continue
            if cowork_only and COWORK_WORD not in str(event.get("summary", "")).casefold():
                continue
            begin, finish = _when(event.get("start")), _when(event.get("end"))
            if begin is not None and finish is not None:
                spans.append(Span(begin, finish))
        return spans


def _when(value: Any) -> datetime | None:
    if not value:
        return None
    parsed = dt_util.parse_datetime(str(value))
    if parsed is None:
        day = dt_util.parse_date(str(value))
        if day is None:
            return None
        parsed = datetime.combine(day, time(0), tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_local(parsed)


def _holiday(text: str | None) -> bool | None:
    return None if text is None else text != NOT_HOLIDAY


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def settings_as_dict(settings: HouseSettings) -> dict[str, Any]:
    return {name: (value.strftime("%H:%M") if isinstance(value, time) else value)
            for name, value in asdict(settings).items()}


def settings_from_dict(data: dict[str, Any] | None) -> HouseSettings:
    """Stored settings over the defaults; an unknown or broken one is dropped."""
    settings, changes = HouseSettings(), dict[str, Any]()
    for name, value in (data or {}).items():
        if name in TIME_SETTINGS:
            parsed = dt_util.parse_time(str(value))
            if parsed is not None:
                changes[name] = parsed
        elif name in NUMBER_SETTINGS and isinstance(value, (int, float)):
            changes[name] = float(value)
    return replace(settings, **changes)
