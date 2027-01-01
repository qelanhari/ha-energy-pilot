"""Who is home, when: from presence, calendars and the school week.

Pure — no `homeassistant` import.

Only what is *known* now is read as fact: the house's presence and mine. The
rest of the day is projected from the calendars and the household's rules:

* Chloé is away during her work events, plus her commute on each side;
* the children are at school on Mondays, Tuesdays, Thursdays and Fridays
  outside the holidays (an unread holiday flag means school, as the old
  automations did), from ``school_leave`` until they come back with Chloé —
  the end of her work plus her commute, never before ``kids_back_early`` nor
  after ``kids_back_late`` — and during their own calendar's events;
* I am away during a « Cowork » event; otherwise I am taken to be home;
* a trip (:mod:`logic.vacation`) empties the house until its return;
* the cleaner comes on ``cleaning_day`` (Tuesday) from ``cleaning_start`` to
  ``cleaning_end``, trips included.

While the house is empty now, it stays empty until someone is due back: the
end of Chloé's work or the children's return. Unannounced, it stays empty.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta

# Mondays, Tuesdays, Thursdays and Fridays: no school on Wednesdays.
SCHOOL_DAYS = frozenset({0, 1, 3, 4})


@dataclass(frozen=True)
class HouseSettings:
    """The household's clock and setpoints, all settable from Home Assistant.

    Defaults are the old automations' (08:00 bureau, 17:00 bedrooms, 22:00
    salon 19 °C, Chloé's salon 30 min before her work ends) and the owner's
    rules of 09/12: bureau 23 °C, absence floors, and the house up when Chloé
    is — 1 h 30 before her work, 07:30 at the latest — the salon at 20 °C by
    then, the bedrooms at 19 °C until the salon starts.
    """

    wake_weekday: time = time(7, 30)
    wake_weekend: time = time(7, 30)
    chloe_wake_lead_min: float = 90
    work_start: time = time(8, 0)
    work_end: time = time(18, 0)
    school_leave: time = time(8, 30)
    bedrooms_evening: time = time(17, 0)
    # The bedrooms' night ends here (end of off-peak), or as the salon starts
    # if sooner: off, they lose 0-0.5 °C by 07:30 (26/11-09/12), held at 19 °C
    # the clim would restart one morning in two, at peak price, for 0.3 °C.
    bedrooms_morning: time = time(6, 0)
    kids_back_early: time = time(17, 0)
    kids_back_late: time = time(18, 30)
    salon_evening: time = time(22, 0)
    salon_bed: time = time(23, 30)
    evening_start: time = time(20, 0)
    chloe_commute_min: float = 30
    lights_off_min: float = 5
    short_absence_h: float = 1
    long_absence_h: float = 6
    salon_c: float = 22
    salon_wake_c: float = 20
    # A return is preheated to 1 °C under the salon's target, the rest once
    # there: a full 22 °C meant 2 h 15 of heating an empty house (17/12).
    salon_arrival_cut_c: float = 1
    bureau_c: float = 23
    bedroom_c: float = 19
    salon_alone_c: float = 20
    salon_evening_c: float = 19
    # Held all night: the salon loses ~0.25 °C/h, so 18 °C saved little and
    # its reheat ran after 06:00, in peak hours and flat out (09/12).
    salon_night_c: float = 19
    absence_c: float = 19
    salon_floor_c: float = 18
    bedroom_floor_c: float = 16
    rouge_max_cut_c: float = 2
    # Away on holiday: the salon and the parents' room held at their own
    # setpoint, the others at the frost guard; more on a full battery's
    # surplus, back warm on the last day at trip_back.
    trip_back: time = time(18, 0)
    trip_c: float = 12
    trip_salon_c: float = 16
    trip_parents_c: float = 18
    trip_sun_c: float = 20
    trip_surplus_w: float = 1000
    # Once started on the surplus, the clim draws ~3 kW to climb from 12 °C:
    # the battery covers the climb, down to this, while the sun produces.
    trip_hold_soc_pct: float = 80
    # Everyone located beyond this (iCloud, Proximity): away as on holiday.
    trip_far_km: float = 100
    # Someone within this (the shops, the gym): the absence tiers wait, up
    # to near_hold_h after the house emptied, if the week has the family home.
    near_km: float = 10
    near_hold_h: float = 8
    # The cleaner: 1 = Monday … 7 = Sunday, 0 = never.
    cleaning_day: float = 2
    cleaning_start: time = time(9, 0)
    cleaning_end: time = time(12, 0)
    cleaning_c: float = 18
    cleaning_summer_c: float = 27
    cleaning_water_c: float = 50

    @property
    def commute(self) -> timedelta:
        return timedelta(minutes=self.chloe_commute_min)


@dataclass(frozen=True)
class Span:
    start: datetime
    end: datetime

    def covers(self, at: datetime) -> bool:
        return self.start <= at < self.end


@dataclass(frozen=True)
class HouseInputs:
    """What is read now. ``None`` is unread, never "no"."""

    home: bool | None
    home_since: datetime | None  # when the house's presence last changed
    me_home: bool | None
    workday_today: bool | None = None
    holiday_today: bool | None = None
    holiday_tomorrow: bool | None = None
    chloe_work: tuple[Span, ...] = ()
    cowork: tuple[Span, ...] = ()
    kids_away: tuple[Span, ...] = ()
    salon_dark_since: datetime | None = None  # every salon light off since
    tv_on: bool = False
    trips: tuple[Span, ...] = ()  # away on holiday, until the return
    arriving: datetime | None = None  # someone located on their way home
    # Someone located close to home: "course" (a known errand place) or
    # "ailleurs" (somewhere unknown); None otherwise.
    near: str | None = None
    expected: datetime | None = None  # someone at an activity: back at its end
    guest: bool = False  # someone sleeps in the bureau


def cleaning_airing(at: datetime, settings: HouseSettings) -> bool:
    """Her day until she leaves: preheat included, she may come early."""
    return (at.isoweekday() == int(settings.cleaning_day)
            and at.time() < settings.cleaning_end)


def cleaning_morning(at: datetime, settings: HouseSettings) -> bool:
    """Her day, before she comes: the night that readies the tank."""
    return (at.isoweekday() == int(settings.cleaning_day)
            and at.time() < settings.cleaning_start)


def _at(day: date, clock: time, tz: object) -> datetime:
    return datetime.combine(day, clock, tzinfo=tz)  # type: ignore[arg-type]


class Occupancy:
    """Answers "who is home at ``at``" for the next day and a half."""

    def __init__(self, now: datetime, inputs: HouseInputs, settings: HouseSettings) -> None:
        self.now = now
        self.inputs = inputs
        self.settings = settings
        # The house's presence does not count me (Apple Home): I am home, it is.
        if inputs.home is False and inputs.me_home is True:
            self.inputs = inputs = replace(inputs, home=True)
        self._return = self._announced_return() if inputs.home is False else None

    # ------------------------------------------------------------ the week

    def workday(self, day: date) -> bool:
        if day == self.now.date() and self.inputs.workday_today is not None:
            return self.inputs.workday_today
        return day.weekday() < 5

    def school_day(self, day: date) -> bool:
        if day.weekday() not in SCHOOL_DAYS:
            return False
        if day == self.now.date():
            return self.inputs.holiday_today is not True
        if day == self.now.date() + timedelta(days=1):
            return self.inputs.holiday_tomorrow is not True
        return True

    def wake(self, day: date) -> datetime:
        """When the house gets up: with Chloé, ahead of her work, at the latest
        at the usual hour."""
        settings, tz = self.settings, self.now.tzinfo
        usual = _at(day, settings.wake_weekday if self.workday(day) else settings.wake_weekend, tz)
        starts = [span.start for span in self.inputs.chloe_work if span.start.date() == day]
        if not starts:
            return usual
        return min(usual, min(starts) - timedelta(minutes=settings.chloe_wake_lead_min))

    # -------------------------------------------------------------- people

    def chloe_work_on(self, day: date) -> Span | None:
        spans = [span for span in self.inputs.chloe_work if span.end.date() == day]
        return max(spans, key=lambda span: span.end) if spans else None

    def chloe_home(self, at: datetime) -> bool:
        commute = self.settings.commute
        return not any(span.start - commute <= at < span.end + commute
                       for span in self.inputs.chloe_work)

    def kids_back(self, day: date) -> datetime:
        """When the children are back from school, with Chloé."""
        settings, tz = self.settings, self.now.tzinfo
        early = _at(day, settings.kids_back_early, tz)
        late = _at(day, settings.kids_back_late, tz)
        work = self.chloe_work_on(day)
        if work is None:
            return early
        return min(max(work.end + settings.commute, early), late)

    def kids_home(self, at: datetime) -> bool:
        day = at.date()
        if any(span.covers(at) for span in self.inputs.kids_away):
            return False
        if not self.school_day(day):
            return True
        return not _at(day, self.settings.school_leave, at.tzinfo) <= at < self.kids_back(day)

    def me_home(self, at: datetime) -> bool | None:
        """Mine is read now; later, only a cowork says I am out."""
        if any(span.covers(at) for span in self.inputs.cowork):
            return False
        if at <= self.now + timedelta(minutes=15):
            return self.inputs.me_home
        return True

    # ------------------------------------------------------------ the house

    def on_trip(self, at: datetime) -> bool:
        """Away on holiday at ``at`` — until someone located on their way
        home is due back."""
        arriving = self.inputs.arriving
        if arriving is not None and at >= arriving:
            return False
        return any(span.covers(at) for span in self.inputs.trips)

    def cleaning(self, at: datetime) -> bool:
        """The cleaner is here (holidays included)."""
        settings = self.settings
        return (at.isoweekday() == int(settings.cleaning_day)
                and settings.cleaning_start <= at.time() < settings.cleaning_end)

    def _announced_return(self) -> datetime | None:
        """While the house is empty: the first time someone is due back."""
        now, arriving = self.now, self.inputs.arriving
        due = [when for when in (arriving, self.inputs.expected) if when is not None]
        trip = [span.end for span in self.inputs.trips if span.covers(now)]
        if trip:
            return min([max(trip), *due])
        for span in self.inputs.chloe_work:
            if span.end + self.settings.commute > now:
                due.append(span.end + self.settings.commute)
        for offset in (0, 1):
            day = now.date() + timedelta(days=offset)
            if self.school_day(day):
                back = self.kids_back(day)
                if back > now and not _at(day, self.settings.school_leave, now.tzinfo) > now:
                    due.append(back)
        return min(due) if due else None

    def near_hold(self, at: datetime) -> bool:
        """Out nearby: lived in as if home, up to ``near_hold_h``. On an
        errand (shops, sport…) always; somewhere unknown, only when the week
        has the family home (not Chloé at work with the children at school)."""
        inputs = self.inputs
        if inputs.near is None or inputs.home is not False or inputs.home_since is None:
            return False
        if at - inputs.home_since >= timedelta(hours=self.settings.near_hold_h):
            return False
        return inputs.near == "course" or self.chloe_home(at) or self.kids_home(at)

    def home(self, at: datetime) -> bool:
        if self.inputs.home is False:
            if self.near_hold(at):
                return True
            if self._return is None or at < self._return:
                return False
        elif at <= self.now + timedelta(minutes=15):
            return self.inputs.home is not False
        return self.chloe_home(at) or self.kids_home(at) or self.me_home(at) is not False

    def away_since(self, at: datetime, step: timedelta) -> datetime | None:
        """When the empty house that ``at`` falls in began; None if someone is home."""
        if self.home(at):
            return None
        start = at
        while start > self.now:
            before = start - step
            if before < self.now or self.home(before):
                break
            start = before
        if start <= self.now + step and self.inputs.home is False:
            return self.inputs.home_since or self.now
        return start

    def absence(self, at: datetime, step: timedelta) -> timedelta:
        since = self.away_since(at, step)
        return timedelta(0) if since is None else at - since

    # ------------------------------------------------------------ the salon

    def salon_bedtime(self, day: date) -> datetime:
        """Its lights out after the evening began (TV off), or the limit."""
        settings, tz = self.settings, self.now.tzinfo
        limit = _at(day, settings.salon_bed, tz)
        dark = self.inputs.salon_dark_since
        if (dark is not None and not self.inputs.tv_on and day == self.now.date()
                and dark >= _at(day, settings.evening_start, tz)):
            out = dark + timedelta(minutes=settings.lights_off_min)
            if out <= self.now:
                return min(out, limit)
        return limit
