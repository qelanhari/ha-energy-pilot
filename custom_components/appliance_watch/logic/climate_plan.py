"""What each room should be set to, from now until this time tomorrow.

Pure — no `homeassistant` import.

Built in quarter-hours from :mod:`logic.occupancy`, then two passes:

* **preheat** — a rise is moved earlier by the time the room needs to get
  there (its learned heating speed, from the temperature it will have
  drifted to by then), plus a quarter-hour: warm *at* 17:00, not after.
  Once started it runs until that rise, even warm enough before: stopping
  drops the room back to its night setpoint for a few minutes (25/12).
  The bureau never anticipates: it starts when I am back.
* **guest** — a guest sleeping in the bureau makes it a child's room: 19 °C
  day and night off school, no work heating, no Rouge cut. The children's own
  outings do not count.
* **trip** — away on holiday the salon holds 16 °C, the parents' room 18 °C,
  the others the frost guard. Warmer on the
  surplus of a full battery (now only: a surplus is not planned), then held
  while the battery stays above ``trip_hold_soc_pct`` and the sun produces:
  the climb from 12 °C draws ~3 kW, more than the surplus that started it.
  The return on the last day is a rise like any other, preheated.
* **cleaning** — on the cleaner's morning every room is at least 18 °C,
  preheated for her arrival; with the clim cooling, at most 27 °C.
* **Rouge** — on a Rouge day's peak hours (06:00–22:00) the salon and the
  bureau give up 1 °C, 2 °C while the battery runs below its trajectory
  (51 % at 18:00, +3 %/h before, −7 %/h after). Bedrooms never.

A floor is a setpoint (the zone stays on, set low); ``None`` is off.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from .occupancy import HouseSettings, Occupancy

STEP = timedelta(minutes=15)
HORIZON = timedelta(hours=24)
PREHEAT_MARGIN = timedelta(minutes=15)
# The slowest room learned (Malo, 0.7 °C/h): a zone not yet learned is
# assumed no faster, so its preheat starts early rather than late.
FALLBACK_RATE_C_H = 0.7
FALLBACK_LOSS_PER_H = 0.02
RED_PEAK = (6, 22)
# Away and warming on the sun: more than this from the grid stops it.
GRID_GUARD_W = 300

SALON = "salon"
BUREAU = "bureau"
PARENTS = "parents"
KIDS = "enfants"
ROLES = (SALON, BUREAU, PARENTS, KIDS)


@dataclass(frozen=True)
class Want:
    target_c: float | None
    reason: str
    # Only if I am there (the bureau, projected).
    conditional: bool = False
    # What the room must have reached when this starts, if less than the
    # target: the salon at 20 °C when the house gets up, 21 °C for a
    # return, 22 °C after.
    ready_c: float | None = None
    # Whether a rise is preheated (not the bureau: it starts when I am back).
    anticipate: bool = True
    # A preheat: the rise it runs for.
    preheat_for: datetime | None = None


@dataclass(frozen=True)
class Step:
    start: datetime
    want: Want


@dataclass(frozen=True)
class Room:
    """What the planner knows of one zone: learned, and read now."""

    role: str
    temp_c: float | None = None
    rate_c_h: float | None = None  # heating speed, learned
    loss_per_h: float | None = None  # drift towards outdoors, learned


@dataclass(frozen=True)
class Energy:
    rouge_today: bool = False
    rouge_tomorrow: bool = False
    soc_pct: float | None = None
    outdoor_c: float | None = None
    cooling: bool = False  # the master is cooling: summer
    surplus_w: float | None = None  # what goes out to the grid now
    battery_full: bool | None = None
    pv_w: float | None = None  # smoothed
    grid_import_w: float | None = None  # the raw meter, battery included
    # Away: the rooms warmed on the sun (see `trip_warm`).
    trip_warm: bool = False


@dataclass(frozen=True)
class ZonePlan:
    steps: tuple[Step, ...]

    @property
    def now(self) -> Want:
        return self.steps[0].want

    @property
    def next(self) -> Step | None:
        return self.steps[1] if len(self.steps) > 1 else None


def trajectory_pct(at: datetime) -> float:
    """The SoC a Rouge evening needs at ``at`` (the old automation's line)."""
    hour = at.hour + at.minute / 60
    return 23 + 7 * (22 - hour) if hour >= 18 else 51 + 3 * (18 - hour)


def rouge_on(day: date, energy: Energy, now: datetime) -> bool:
    """Whether the Tempo day starting at 06:00 on ``day`` is Rouge."""
    today = (now - timedelta(hours=6)).date()
    if day == today:
        return energy.rouge_today
    return day == today + timedelta(days=1) and energy.rouge_tomorrow


def rouge_cut(at: datetime, energy: Energy, settings: HouseSettings, now: datetime) -> float:
    """°C the salon and bureau give up at ``at``; 0 off a Rouge peak."""
    if (not RED_PEAK[0] <= at.hour < RED_PEAK[1]
            or not rouge_on(at.date(), energy, now)):
        return 0.0
    low = energy.soc_pct is not None and energy.soc_pct < trajectory_pct(now)
    return min(2.0 if low else 1.0, settings.rouge_max_cut_c)


# ------------------------------------------------------------------ wants


def salon_want(at: datetime, occ: Occupancy, energy: Energy) -> Want:
    settings = occ.settings
    absent = occ.absence(at, STEP)
    if absent >= timedelta(hours=settings.long_absence_h):
        return Want(settings.salon_floor_c, "absence longue")
    if absent >= timedelta(hours=settings.short_absence_h):
        return Want(settings.absence_c, "absence")
    day, clock = at.date(), at.time()
    wake = occ.wake(day)
    if 4 <= at.hour < 6 and rouge_on(day, energy, occ.now):
        return Want(settings.salon_c, "préchauffe en HC (jour rouge)")
    if at < wake:
        return Want(settings.salon_night_c, "nuit")
    if at - wake < STEP:
        return Want(settings.salon_c, f"lever {wake:%H:%M}", ready_c=settings.salon_wake_c)
    if at >= occ.salon_bedtime(day):
        return Want(settings.salon_night_c, "coucher")
    if clock >= settings.salon_evening:
        return Want(settings.salon_evening_c, "soirée")
    if not occ.chloe_home(at) and not occ.kids_home(at):
        return Want(settings.salon_alone_c, "Chloé et les enfants dehors")
    return Want(settings.salon_c, "confort",
                ready_c=settings.salon_c - settings.salon_arrival_cut_c)


def bureau_want(at: datetime, occ: Occupancy) -> Want:
    settings = occ.settings
    day, clock = at.date(), at.time()
    if not occ.workday(day) or not settings.work_start <= clock < settings.work_end:
        return Want(None, "hors travail")
    me = occ.me_home(at)
    if me is False:
        return Want(None, "cowork" if any(s.covers(at) for s in occ.inputs.cowork)
                    else "pas à la maison")
    projected = at > occ.now + STEP
    return Want(settings.bureau_c, "travail" + (" (si tu es là)" if projected else ""),
                conditional=projected, anticipate=False)


def bedroom_want(at: datetime, occ: Occupancy, kids: bool,
                 morning: dict[date, datetime] | None = None) -> Want:
    settings = occ.settings
    if occ.absence(at, STEP) >= timedelta(hours=settings.long_absence_h):
        return Want(settings.bedroom_floor_c, "absence longue")
    if kids:
        if any(span.covers(at) for span in occ.inputs.kids_away):
            return Want(settings.bedroom_floor_c, "enfants dehors")
        return _kids_room(at, occ, morning, "enfants à la maison")
    if _night(at, occ, morning):
        return Want(settings.bedroom_c, "nuit")
    # The parents' room is only lived in at night, weekends included (12/12).
    return Want(settings.bedroom_floor_c, "journée")


def morning_end(day: date, occ: Occupancy, morning: dict[date, datetime] | None) -> datetime:
    """When the bedrooms' night ends: at ``bedrooms_morning`` (06:00), or as
    the salon starts or the house wakes, if sooner."""
    cut = datetime.combine(day, occ.settings.bedrooms_morning, tzinfo=occ.now.tzinfo)
    return min(cut, (morning or {}).get(day) or occ.wake(day), occ.wake(day))


def _night(at: datetime, occ: Occupancy, morning: dict[date, datetime] | None) -> bool:
    return (at.time() >= occ.settings.bedrooms_evening
            or at < morning_end(at.date(), occ, morning))


def guest_want(at: datetime, occ: Occupancy,
               morning: dict[date, datetime] | None = None) -> Want:
    """The bureau with a guest: a child's room, whatever the children do."""
    if occ.absence(at, STEP) >= timedelta(hours=occ.settings.long_absence_h):
        return Want(occ.settings.bedroom_floor_c, "absence longue")
    return _kids_room(at, occ, morning, "invité")


def _kids_room(at: datetime, occ: Occupancy, morning: dict[date, datetime] | None,
               day_reason: str) -> Want:
    """Off from the morning on a school day until they are back; 19 °C
    otherwise."""
    settings, day = occ.settings, at.date()
    if occ.school_day(day) and morning_end(day, occ, morning) <= at < occ.kids_back(day):
        return Want(settings.bedroom_floor_c, "école")
    if _night(at, occ, morning):
        return Want(settings.bedroom_c, "nuit")
    # By day, off school: warm only while the house is lived in (someone
    # minding them on a Wednesday counts through the house's presence).
    if not occ.home(at):
        return Want(settings.bedroom_floor_c, "maison vide")
    return Want(settings.bedroom_c, day_reason)


def want(role: str, at: datetime, occ: Occupancy, energy: Energy,
         morning: dict[date, datetime] | None = None) -> Want:
    if occ.on_trip(at):
        wanted = trip_want(role, at, occ, energy)
    elif role == SALON:
        wanted = salon_want(at, occ, energy)
    elif role == BUREAU:
        wanted = guest_want(at, occ, morning) if occ.inputs.guest else bureau_want(at, occ)
    else:
        wanted = bedroom_want(at, occ, kids=role == KIDS, morning=morning)
    return cleaning_want(wanted, occ.settings, energy) if occ.cleaning(at) else wanted


def trip_warm(was_warm: bool, energy: Energy, settings: HouseSettings) -> bool:
    """Away: start on a full battery's export; then hold while the battery
    stays above its floor and the sun still produces — the climb draws more
    than the export that started it, and the battery covers the difference."""
    if energy.cooling:
        return False
    if not was_warm:
        return bool(energy.battery_full) and (energy.surplus_w or 0) >= settings.trip_surplus_w
    if energy.soc_pct is None or energy.pv_w is None:
        return True  # unread: kept as it is
    # Half the start's export: a passing cloud does not stop the climb.
    return (energy.soc_pct >= settings.trip_hold_soc_pct
            and energy.pv_w >= settings.trip_surplus_w / 2
            # The battery is not covering (alarm, passthrough): the grid is.
            and (energy.grid_import_w or 0) < GRID_GUARD_W)


def trip_base_c(role: str, settings: HouseSettings) -> float:
    """What a room holds away on holiday, without sun."""
    return {SALON: settings.trip_salon_c,
            PARENTS: settings.trip_parents_c}.get(role, settings.trip_c)


def trip_want(role: str, at: datetime, occ: Occupancy, energy: Energy) -> Want:
    """The room's holiday setpoint; warmer on the sun, now only."""
    settings = occ.settings
    if energy.cooling:
        return Want(None, "vacances")  # the empty house is not cooled
    base = trip_base_c(role, settings)
    if at < occ.now + STEP and energy.trip_warm:
        return Want(max(settings.trip_sun_c, base), "vacances · surplus solaire")
    return Want(base, "vacances")


def cleaning_want(wanted: Want, settings: HouseSettings, energy: Energy) -> Want:
    """At least 18 °C for the cleaner; cooling, at most 27 °C."""
    if energy.cooling:
        return Want(settings.cleaning_summer_c, "ménage")
    # The bureau projected (only if I am there) does not warm it for her.
    if wanted.target_c is not None and wanted.target_c >= settings.cleaning_c:
        if not wanted.conditional:
            return wanted
        return Want(settings.cleaning_c, f"ménage · {wanted.target_c:g} °C si tu es là")
    return Want(settings.cleaning_c, "ménage")


# ---------------------------------------------------------------- planning


def _slots(now: datetime) -> list[datetime]:
    start = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
    return [start + STEP * i for i in range(int(HORIZON / STEP) + 1)]


def _simulate(temp_c: float, wants: list[Want], room: Room, outdoor_c: float,
              until: int) -> float:
    """The room's temperature at slot ``until``, following ``wants``."""
    rate = room.rate_c_h or FALLBACK_RATE_C_H
    loss = room.loss_per_h if room.loss_per_h and room.loss_per_h > 0 else FALLBACK_LOSS_PER_H
    hours = STEP.total_seconds() / 3600
    for wanted in wants[:until]:
        target = wanted.target_c
        if target is not None and temp_c < target:
            temp_c = min(target, temp_c + rate * hours)
        else:
            drifted = temp_c + loss * (outdoor_c - temp_c) * hours
            temp_c = max(drifted, target) if target is not None and drifted < target else drifted
    return temp_c


def _preheat_start(i: int, ready_c: float, out: list[Want], room: Room,
                   outdoor_c: float | None) -> int | None:
    """The slot where the rise at ``i`` must start; None if none is needed."""
    if room.temp_c is None or outdoor_c is None:
        return None
    rate = room.rate_c_h or FALLBACK_RATE_C_H
    reached = _simulate(room.temp_c, out, room, outdoor_c, i)
    start = i
    for _ in range(2):  # the temperature where the preheat starts, then again
        lead = (max(ready_c - reached, 0) / rate) * 3600 + PREHEAT_MARGIN.total_seconds()
        start = max(1, i - int(lead // STEP.total_seconds()))
        reached = _simulate(room.temp_c, out, room, outdoor_c, start)
    return start if ready_c - reached > 0.2 else None


def _preheat(slots: list[datetime], wants: list[Want], room: Room,
             outdoor_c: float | None, running_for: datetime | None = None) -> list[Want]:
    """``running_for``: the rise a preheat already under way runs for."""
    out = list(wants)
    for i in range(1, len(slots)):
        rise = out[i].target_c
        before = out[i - 1].target_c
        if rise is None or not out[i].anticipate or (before is not None and before >= rise):
            continue
        ready = min(out[i].ready_c or rise, rise)
        start = (1 if slots[i] == running_for
                 else _preheat_start(i, ready, out, room, outdoor_c))
        if start is None:
            continue
        preheat = Want(rise, f"préchauffe pour {slots[i]:%H:%M} ({out[i].reason})",
                       preheat_for=slots[i])
        for j in range(0 if start <= 1 else start, i):
            current = out[j].target_c
            if current is None or current < rise:
                out[j] = preheat
    return out


def _cut(slots: list[datetime], wants: list[Want], role: str, energy: Energy,
         settings: HouseSettings, now: datetime) -> list[Want]:
    if role not in (SALON, BUREAU):
        return wants
    out = []
    for at, wanted in zip(slots, wants):
        cut = rouge_cut(at, energy, settings, now)
        if cut and wanted.target_c is not None and wanted.target_c > settings.absence_c:
            target = max(wanted.target_c - cut, settings.absence_c)
            wanted = replace(wanted, target_c=target,
                             reason=f"{wanted.reason}, rouge −{wanted.target_c - target:g} °C")
        out.append(wanted)
    return out


def _compress(slots: list[datetime], wants: list[Want], now: datetime) -> ZonePlan:
    steps: list[Step] = []
    for at, wanted in zip(slots, wants):
        if not steps or steps[-1].want != wanted:
            steps.append(Step(max(at, now) if not steps else at, wanted))
    return ZonePlan(tuple(steps))


def plan_house(now: datetime, occ: Occupancy, rooms: Mapping[str, Room],
               energy: Energy, previous: Mapping[str, ZonePlan] | None = None
               ) -> dict[str, ZonePlan]:
    """Each zone's steps from ``now`` (the first one in force now).

    ``previous``: the plan before this one, whose running preheats go on.
    """
    slots = _slots(now)
    plans: dict[str, ZonePlan] = {}
    morning: dict[date, datetime] = {}
    # The salon first: the bedrooms' night ends when it starts in the morning.
    for zone, room in sorted(rooms.items(), key=lambda item: item[1].role != SALON):
        wants = [want(room.role, at, occ, energy, morning) for at in slots]
        if not (room.role == BUREAU and occ.inputs.guest):
            wants = _cut(slots, wants, room.role, energy, occ.settings, now)
        if not energy.cooling:
            before = (previous or {}).get(zone)
            wants = _preheat(slots, wants, room, energy.outdoor_c,
                             before.now.preheat_for if before else None)
        if room.role == SALON:
            morning = _salon_mornings(slots, wants, occ)
        plans[zone] = _compress(slots, wants, now)
    return {zone: plans[zone] for zone in rooms}


def _salon_mornings(slots: list[datetime], wants: list[Want], occ: Occupancy
                    ) -> dict[date, datetime]:
    """Each morning, when the salon starts heating towards the wake."""
    mornings: dict[date, datetime] = {}
    floor = occ.settings.salon_night_c
    for i in range(1, len(slots)):
        at, day = slots[i], slots[i].date()
        if day in mornings or not 5 <= at.hour or at > occ.wake(day):
            continue
        if (wants[i].target_c or 0) > floor and (wants[i - 1].target_c or 0) <= floor:
            mornings[day] = at
    return mornings


