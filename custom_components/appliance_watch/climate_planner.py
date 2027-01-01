"""Home Assistant side of the clim planner — observation only.

The judgement is in :mod:`logic.occupancy`, :mod:`logic.climate_plan` and
:mod:`logic.clim_watch`. This reads presence, the calendars, the zones and
what the battery learned of each room, keeps the household's settings, and
publishes the plan. **Nothing is written to the clim**: the old automations
keep driving it while the plan is compared with what they do.

It also reads the trips away (:mod:`logic.vacation`) and the cleaner's
morning, which the water heater and the battery act on now: away, the heater
runs on the sun's surplus alone and the battery is served first; the night
before the cleaner, the tank is filled.

The day can be forced by hand, for today only: a school day though the
calendar says holidays (no child home), or the reverse. It goes back to the
calendar at midnight.

What survives a restart: the settings, the holiday mode and today's forced
day. Not the plan
(rebuilt on the first tick), nor the calendars (read again at once, then
every half-hour).
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict, fields, replace
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .battery_manager import BatteryManager
from .const import (
    CONF_CHLOE_WORK,
    CONF_CLIM_MODE,
    CONF_CLIM_POWER,
    CONF_COWORK,
    CONF_PEOPLE,
    CONF_PLACE_CALENDARS,
    CONF_WOOSMAP_KEY,
    CONF_GUEST,
    CONF_HOLIDAY_TODAY,
    CONF_HOLIDAY_TOMORROW,
    CONF_KIDS_CALENDARS,
    CONF_ME,
    CONF_OUTDOOR_TEMP,
    CONF_PRESENCE,
    CONF_SALON_LIGHTS,
    CONF_SALON_TV,
    CONF_TRIP_CALENDAR,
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
from .logic.climate_plan import (
    BUREAU,
    KIDS,
    PARENTS,
    SALON,
    Energy,
    Room,
    ZonePlan,
    plan_house,
    trip_base_c,
    trip_warm,
)
from .logic.occupancy import HouseInputs, HouseSettings, Occupancy, Span, cleaning_morning
from .logic.tempo import is_rouge
from .logic.vacant import warmed_hours
from .logic.vacation import Trip, current_or_next, trip_of
from .logic.whereabouts import FAR, NEAR, Whereabouts, kind_while, place_kind
from .logic.places import Activity, Places, Poi, activity_at, back_from, poi_kind, zone_of
from .woosmap import geocode, nearest_poi, route_seconds
from .logic.zone_thermal import HEAT, ZONE_ACTION
from .readings import Reader, Readings

_LOGGER = logging.getLogger(__name__)

CALENDAR_EVERY = timedelta(minutes=30)
CALENDAR_AHEAD = timedelta(hours=48)
CALENDAR_RETRY = timedelta(minutes=2)
# The holiday sensor's word for a school day.
NOT_HOLIDAY = "Pas en vacances"
COWORK_WORD = "cowork"
TRIP_AHEAD = timedelta(days=60)
# Away for an unknown time: the stay is pushed forward on every tick.
OPEN_TRIP = timedelta(days=7)
# The heater's holiday ends the evening before the last day: the night refills it.
WATER_BACK = time(22, 0)
VACATION_AUTO, VACATION_ON, VACATION_OFF = "auto", "on", "off"
VACATION_MODES = (VACATION_AUTO, VACATION_ON, VACATION_OFF)
# Today's day, by hand: as the calendar says, a school day, or holidays.
DAY_AUTO, DAY_SCHOOL, DAY_HOLIDAY = "auto", "ecole", "vacances"
DAY_MODES = (DAY_AUTO, DAY_SCHOOL, DAY_HOLIDAY)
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
        self.vacation_mode = VACATION_AUTO
        self._day: tuple[str, str] | None = None  # (ISO date, forced day)
        self.trip: Trip | None = None  # the stay under way, else the next one
        self.away = False
        self.water_vacation = False
        self.water_return = False
        self.trip_warm = False  # away, the rooms warmed on the sun
        self.where = Whereabouts()
        self.far = False  # everyone located far from home
        self.near = False  # someone located close to home
        self._routes: set[str] = set()  # route requests under way
        self.places = Places()
        self._activity_events: list[dict[str, Any]] = []
        self._drives: dict[str, float] = {}  # activity address → seconds home
        self.expected: datetime | None = None  # back from an activity
        self.activity: dict[str, str] = {}  # person → activity under way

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
        if data.get("vacances") in VACATION_MODES:
            self.vacation_mode = data["vacances"]
        self.trip = _trip_from_dict(data.get("sejour"))
        day = data.get("journee") or {}
        if day.get("mode") in DAY_MODES:
            self._day = (str(day.get("jour")), day["mode"])
        self._load_places(data.get("lieux") or {})
        people = entry_value(self.entry, CONF_PEOPLE, []) or []
        self.where.load_slept({person: float(km)
                               for person, km in (data.get("nuits") or {}).items()
                               if person in people})
        self.roles = self.zone_roles()

    def _as_dict(self) -> dict[str, Any]:
        trip = self.trip
        return {"reglages": settings_as_dict(self.settings), "vacances": self.vacation_mode,
                "sejour": None if trip is None else {
                    "du": trip.first_day.isoformat(), "au": trip.last_day.isoformat(),
                    "nom": trip.name,
                    "depart": trip.leaves.isoformat() if trip.leaves else None,
                    "retour": trip.returns.isoformat() if trip.returns else None},
                "lieux": self._places_as_dict(), "nuits": self.where.slept(),
                "journee": None if self._day is None else {
                    "jour": self._day[0], "mode": self._day[1]}}

    def _places_as_dict(self) -> dict[str, Any]:
        places = self.places
        return {"poi": {key: None if poi is None else [poi.name, poi.kind]
                        for key, poi in places.pois.items()},
                "adresses": {address: None if point is None else list(point)
                             for address, point in places.addresses.items()},
                "trajets": dict(self._drives)}

    def _load_places(self, data: dict[str, Any]) -> None:
        places = self.places
        for key, poi in (data.get("poi") or {}).items():
            places.pois[key] = Poi(str(poi[0]), str(poi[1])) if poi else None
        for address, point in (data.get("adresses") or {}).items():
            places.addresses[address] = (float(point[0]), float(point[1])) if point else None
        self._drives = {str(k): float(v) for k, v in (data.get("trajets") or {}).items()}

    async def async_set_vacation_mode(self, mode: str) -> None:
        self.vacation_mode = mode
        await self._store.async_save(self._as_dict())
        now = dt_util.utcnow()
        self._observe_house(now)
        self._plan(now)

    def day_mode(self, today: date | None = None) -> str:
        """Today's forced day; ``auto`` once its day is over."""
        today = today or dt_util.now().date()
        if self._day is None or self._day[0] != today.isoformat():
            return DAY_AUTO
        return self._day[1]

    async def async_set_day_mode(self, mode: str) -> None:
        self._day = (dt_util.now().date().isoformat(), mode)
        await self._store.async_save(self._as_dict())
        self._plan(dt_util.utcnow())

    def _holiday_today(self, local: datetime) -> bool | None:
        mode = self.day_mode(local.date())
        if mode != DAY_AUTO:
            return mode == DAY_HOLIDAY
        return _holiday(self._read.text(CONF_HOLIDAY_TODAY))

    async def async_set(self, name: str, value: time | float) -> None:
        """A setting changed from its entity: kept at once, planned again."""
        self.settings = replace(self.settings, **{name: value})  # type: ignore[arg-type]
        await self._store.async_save(self._as_dict())
        self._plan(dt_util.utcnow())

    async def async_flush(self) -> None:
        await self._store.async_save(self._as_dict())

    # ------------------------------------------------------------- process

    async def observe(self, now: datetime) -> None:
        """Before the battery and the router: holidays and the cleaner."""
        if not self.configured:
            return
        if self._events_at is None or now - self._events_at >= CALENDAR_EVERY:
            await self._read_calendars(now)
        self._observe_house(now)

    def _observe_house(self, now: datetime) -> None:
        local = dt_util.as_local(now)
        # Someone home (still packing, or back early) cancels the stay.
        empty = not self._someone_home()
        self._locate(local)
        band = self.where.locate(local, self.settings.near_km, self.settings.trip_far_km)
        self.far, self.near = empty and band == FAR, empty and band == NEAR
        start, end = self._away_span(local, self.settings.trip_back)
        # Far by location is a stay for the clim and the battery's day; the
        # water heater and the night keep to the calendar (return unknown).
        # One of us close during a stay: we are coming back.
        self.away = self.far or (empty and not self.near and start is not None
                                 and start <= local < end)
        water_start, water_end = self._away_span(local, WATER_BACK, eve=True)
        self.water_vacation = (empty and water_start is not None
                               and water_start <= local < water_end)
        self.battery.vacation_night = self.water_vacation
        # From the eve's night to the return: hot water first, not the battery.
        self.water_return = (empty and start is not None and self.vacation_mode == VACATION_AUTO
                             and max(start, water_end) <= local < end)
        self.battery.vacation = self.away and not self.water_return
        router = self.battery.router
        router.vacation = self.water_vacation
        router.return_at = end if self.water_return else None
        router.cleaning_floor_c = (self.settings.cleaning_water_c
                                   if cleaning_morning(local, self.settings) else None)

    def _away_span(self, local: datetime, back: time, *, eve: bool = False
                   ) -> tuple[datetime | None, datetime]:
        """The stay in force or next; ``eve``: ending the evening before."""
        if self.vacation_mode == VACATION_OFF:
            return None, local
        if self.vacation_mode == VACATION_ON:
            return local - OPEN_TRIP, local + OPEN_TRIP
        if self.trip is None:
            return None, local
        start, end = self.trip.away(back, local.tzinfo)
        if eve:
            end = datetime.combine(self.trip.last_day - timedelta(days=1), back,
                                   tzinfo=local.tzinfo)
        return start, end

    async def process(self, now: datetime) -> None:
        if not self.configured:
            return
        self.watch.feed(now, self._read.watts(CONF_CLIM_POWER), self._calling())
        self._plan(now)

    def _plan(self, now: datetime) -> None:
        local = dt_util.as_local(now)
        self.occupancy = Occupancy(local, self._inputs(local), self.settings)
        energy = self._energy()
        self.trip_warm = self.away and trip_warm(self.trip_warm, energy, self.settings)
        energy = replace(energy, trip_warm=self.trip_warm)
        self.plans = plan_house(local, self.occupancy, self._rooms(), energy,
                                previous=self.plans)
        self.battery.warmed_hours = warmed_hours(
            (plan, trip_base_c(self.roles[zone], self.settings))
            for zone, plan in self.plans.items())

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
        water = router.snapshot.water if router.snapshot else None
        # What the heater has claimed is not there for the clim.
        claimed = router.allocation.claimed_by_water_w if router.allocation else 0.0
        return Energy(rouge_today=is_rouge(router.tempo_today()),
                      rouge_tomorrow=is_rouge(router.tempo_tomorrow()),
                      soc_pct=self.battery.soc_pct,
                      outdoor_c=self._read.number(CONF_OUTDOOR_TEMP),
                      cooling=self._read.text(CONF_CLIM_MODE) == "cool",
                      surplus_w=-water.grid_smooth_w - claimed if water else None,
                      grid_import_w=water.grid_import_w if water else None,
                      battery_full=self.battery.view.full,
                      pv_w=router.memory.pv_smooth_w)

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
            guest=self._read.is_on(CONF_GUEST) is True,
            workday_today=self._read.is_on(CONF_WORKDAY),
            holiday_today=self._holiday_today(local),
            holiday_tomorrow=_holiday(self._read.text(CONF_HOLIDAY_TOMORROW)),
            chloe_work=self._events.get(CONF_CHLOE_WORK, ()),
            cowork=self._events.get(CONF_COWORK, ()),
            kids_away=self._events.get(CONF_KIDS_CALENDARS, ()),
            salon_dark_since=self._salon_dark_since(),
            tv_on=self._read.text(CONF_SALON_TV) == "playing",
            trips=self._trips(local),
            arriving=self.arriving(local),
            near=(self.where.nearby(local, self.settings.near_km)
                  if self.near else None),
            expected=None if self._someone_home() else self.expected)

    def arriving(self, local: datetime) -> datetime | None:
        """Someone on their way home; during a stay, once they really left it."""
        if self._someone_home():
            return None
        start, end = self._away_span(local, self.settings.trip_back)
        return self.where.arriving(local, stay=start is not None and start <= local < end)

    def _trips(self, local: datetime) -> tuple[Span, ...]:
        if self._someone_home() or self.near:
            return ()
        start, end = self._away_span(local, self.settings.trip_back)
        trips = () if start is None else (Span(start, end),)
        # Far, off the calendar: the return is unknown until someone is seen
        # coming back. A stay under way says when: its hour is preheated.
        if self.far and not any(span.covers(local) for span in trips):
            trips += (Span(local - timedelta(minutes=1), local + OPEN_TRIP),)
        return trips

    def _locate(self, local: datetime) -> None:
        """Each person: distance to home, freshness, the place they are in;
        a route time asked when someone heads home or leaves a place."""
        home = (self.hass.config.latitude, self.hass.config.longitude)
        for person in entry_value(self.entry, CONF_PEOPLE, []) or []:
            state = self._read.state_of(person)
            at, km = _located(state, home)
            zone = state.state if state is not None else None
            icon = self._zone_icon(zone)
            point = _point(state) if zone == "not_home" else None
            stop = self.places.stop_of(person)
            stop.feed(point, local)
            kind = place_kind(zone, icon)
            if stop.poi is not None:
                kind = stop.poi.kind
            kind = kind_while(kind, self._working(person, local))
            self.where.feed(person, km, at or local, seen=_seen(state), zone=zone, kind=kind)
            if km is not None and self.where.wants_route(person, local):
                self._ask_route(person, state, home, local)
            if stop.due(local):
                self._look_up(stop)
        self._expect(local, home)

    def _working(self, person: str, local: datetime) -> bool:
        """Its work calendar covers now: cowork for me, Chloé's for the others."""
        mine = person == entry_value(self.entry, CONF_ME)
        spans = self._events.get(CONF_COWORK if mine else CONF_CHLOE_WORK, ())
        return any(span.covers(local) for span in spans)

    def _look_up(self, stop: Any) -> None:
        """A stop outside the zones: what is there (cached by ~100 m)."""
        stop.looked_up = True
        anchor = stop.anchor
        known = self.places.known(anchor)
        if known is not False:
            stop.poi = known
            return
        key = entry_value(self.entry, CONF_WOOSMAP_KEY)
        if not key:
            return

        async def ask() -> None:
            found = await nearest_poi(async_get_clientsession(self.hass), key, anchor)
            poi = None if found is None else Poi(found[0], poi_kind(found[1]))
            self.places.remember(anchor, poi)
            if stop.anchor == anchor:
                stop.poi = poi
            await self._store.async_save(self._as_dict())

        self.hass.async_create_background_task(ask(), f"{DOMAIN} lieu")

    def _activities(self) -> list[Activity]:
        zones = {state.name: (state.attributes["latitude"], state.attributes["longitude"])
                 for state in self.hass.states.async_all("zone")
                 if state.entity_id != "zone.home" and "latitude" in state.attributes}
        found = []
        for event in self._activity_events:
            point = (zone_of(event["summary"], event["start"], zones)
                     or self.places.addresses.get(event["location"]))
            if point is not None:
                found.append(Activity(event["summary"], event["start"], event["end"], point,
                                      event["location"]))
        return found

    def _expect(self, local: datetime, home: tuple[float, float]) -> None:
        """Someone at an activity under way: back at its end plus the drive."""
        activities = self._activities()
        due, self.activity = [], {}
        for person in entry_value(self.entry, CONF_PEOPLE, []) or []:
            point = _point(self._read.state_of(person))
            activity = activity_at(activities, point, local) if point else None
            if activity is None:
                continue
            self.activity[person] = activity.name
            drive = self._drives.get(activity.address)
            if drive is None:
                self._ask_drive(activity.address, activity.point, home)
            due.append(back_from(activity, None if drive is None else timedelta(seconds=drive),
                                 distance_km(activity.point, home)))
        self.expected = min(due) if due else None

    def _ask_drive(self, address: str, point: tuple[float, float],
                   home: tuple[float, float]) -> None:
        key = entry_value(self.entry, CONF_WOOSMAP_KEY)
        if not key or address in self._routes:
            return
        self._routes.add(address)

        async def ask() -> None:
            try:
                seconds = await route_seconds(async_get_clientsession(self.hass), key,
                                              point, home)
                if seconds is not None:
                    self._drives[address] = seconds
                    await self._store.async_save(self._as_dict())
            finally:
                self._routes.discard(address)

        self.hass.async_create_background_task(ask(), f"{DOMAIN} trajet activité")

    def _zone_icon(self, zone: str | None) -> str | None:
        if zone in (None, "home", "not_home"):
            return None
        for state in self.hass.states.async_all("zone"):
            if state.name == zone:
                return state.attributes.get("icon")
        return None

    def _ask_route(self, person: str, state: Any, home: tuple[float, float],
                   local: datetime) -> None:
        key = entry_value(self.entry, CONF_WOOSMAP_KEY)
        if not key or person in self._routes:
            return
        self.where.route_asked(person, local)
        origin = (state.attributes["latitude"], state.attributes["longitude"])
        self._routes.add(person)

        async def ask() -> None:
            try:
                seconds = await route_seconds(async_get_clientsession(self.hass), key,
                                              origin, home)
                if seconds is not None:
                    self.where.set_route(person, seconds, dt_util.as_local(dt_util.utcnow()))
            finally:
                self._routes.discard(person)

        self.hass.async_create_background_task(ask(), f"{DOMAIN} route {person}")

    def _someone_home(self) -> bool:
        """Read now; unread is not home: the calendar decides."""
        return self._read.text(CONF_PRESENCE) == "on" or self._read.text(CONF_ME) in ("home", "on")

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
        await self._read_activities(start, now)
        if calendar := self._read.entity(CONF_TRIP_CALENDAR):
            events = await self._fetch(calendar, start, now + TRIP_AHEAD)
            if events is None:
                # Unread (an error, a restart): the last stay read holds.
                self._events_at = now - CALENDAR_EVERY + CALENDAR_RETRY
                return
            trips = [trip for event in events if (trip := _trip(event)) is not None]
            trip = current_or_next(trips, dt_util.as_local(now), self.settings.trip_back)
            if trip != self.trip:
                self.trip = trip
                await self._store.async_save(self._as_dict())

    async def _read_activities(self, start: datetime, now: datetime) -> None:
        """Events with an address (sport, family): where and when; each new
        address geocoded once."""
        events: list[dict[str, Any]] = []
        for calendar in entry_value(self.entry, CONF_PLACE_CALENDARS, []) or []:
            for event in await self._fetch(calendar, start, now + CALENDAR_AHEAD) or []:
                begin, finish = _when(event.get("start")), _when(event.get("end"))
                location = " ".join(str(event.get("location") or "").split())
                if begin is None or finish is None or not location:
                    continue
                events.append({"summary": str(event.get("summary") or ""), "start": begin,
                               "end": finish, "location": location})
        self._activity_events = events
        key = entry_value(self.entry, CONF_WOOSMAP_KEY)
        new = {e["location"] for e in events} - set(self.places.addresses)
        if not key or not new:
            return
        session = async_get_clientsession(self.hass)
        for address in sorted(new):
            self.places.addresses[address] = await geocode(session, key, address)
        await self._store.async_save(self._as_dict())

    async def _fetch(self, calendar: str, start: datetime, end: datetime
                     ) -> list[dict[str, Any]] | None:
        """The calendar's events; None when it cannot be read."""
        try:
            response = await self.hass.services.async_call(
                "calendar", "get_events",
                {"entity_id": calendar, "start_date_time": start, "end_date_time": end},
                blocking=True, return_response=True)
        except HomeAssistantError as err:
            _LOGGER.warning("Calendrier %s illisible : %s", calendar, err)
            return None
        found = response.get(calendar) if isinstance(response, dict) else None
        events = found.get("events") if isinstance(found, dict) else None
        if not isinstance(events, list):
            return None
        return [event for event in events if isinstance(event, dict)]

    async def _events_of(self, calendar: str, start: datetime, end: datetime, *,
                         cowork_only: bool) -> list[Span]:
        spans = []
        for event in await self._fetch(calendar, start, end) or []:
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


def _trip_from_dict(data: Any) -> Trip | None:
    if not isinstance(data, dict):
        return None
    first, last = dt_util.parse_date(str(data.get("du"))), dt_util.parse_date(str(data.get("au")))
    if not first or not last:
        return None
    return Trip(first, last, str(data.get("nom", "")),
                _when(data.get("depart")), _when(data.get("retour")))


def _trip(event: dict[str, Any]) -> Trip | None:
    """A « Vacances … » event: an all-day one's dates come without a time."""
    begin, finish = (_when(text) if "T" in text else dt_util.parse_date(text)
                     for text in (str(event.get(key) or "") for key in ("start", "end")))
    if begin is None or finish is None:
        return None
    return trip_of(str(event.get("summary", "")), begin, finish)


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



def _located(state: Any, home: tuple[float, float]) -> tuple[datetime | None, float | None]:
    """When and how far from home a person was located; None if unread."""
    if state is None or state.state in ("unknown", "unavailable"):
        return None, None
    at = dt_util.as_local(state.last_updated)  # a move updates the coordinates only
    if state.state == "home":
        return at, 0.0
    lat, lon = state.attributes.get("latitude"), state.attributes.get("longitude")
    if lat is None or lon is None:
        return None, None
    return at, distance_km((float(lat), float(lon)), home)


def _point(state: Any) -> tuple[float, float] | None:
    if state is None:
        return None
    lat, lon = state.attributes.get("latitude"), state.attributes.get("longitude")
    return None if lat is None or lon is None else (float(lat), float(lon))


def _seen(state: Any) -> datetime | None:
    """Last reading, even unchanged (a phone still at the shops is fresh)."""
    if state is None:
        return None
    return dt_util.as_local(getattr(state, "last_reported", None) or state.last_updated)


def distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * 6371.0 * math.asin(math.sqrt(h))
