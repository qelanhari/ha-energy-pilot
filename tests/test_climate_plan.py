"""The clim planner: who is home, and each room's setpoint, quarter by quarter."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from logic.clim_watch import ClimWatch
from logic.climate_plan import (
    BUREAU,
    KIDS,
    PARENTS,
    SALON,
    Energy,
    Room,
    ZonePlan,
    plan_house,
    trajectory_pct,
    trip_warm,
)
from logic.occupancy import (
    HouseInputs,
    HouseSettings,
    Occupancy,
    Span,
)

TZ = ZoneInfo("Europe/Paris")
# Tuesday 08/12/2026 (school), Wednesday 09/12 (no school).
TUESDAY = datetime(2026, 12, 8, tzinfo=TZ)
WEDNESDAY = datetime(2026, 12, 9, tzinfo=TZ)
ROOMS = {
    "salon": Room(SALON, temp_c=20.0, rate_c_h=1.2, loss_per_h=0.02),
    "bureau": Room(BUREAU, temp_c=19.0, rate_c_h=1.8, loss_per_h=0.01),
    "parents": Room(PARENTS, temp_c=19.5, loss_per_h=0.02),
    "malo": Room(KIDS, temp_c=17.0, rate_c_h=0.7, loss_per_h=0.004),
}


def at(day: datetime, hour: int, minute: int = 0) -> datetime:
    return day.replace(hour=hour, minute=minute)


def work(day: datetime, start: tuple[int, int], end: tuple[int, int]) -> Span:
    return Span(at(day, *start), at(day, *end))


# The cleaner off, except in her own tests: most of these are on a Tuesday.
NO_CLEANER = HouseSettings(cleaning_day=0)


def plan(now: datetime, energy: Energy | None = None, settings: HouseSettings = NO_CLEANER,
         **inputs: object) -> dict[str, ZonePlan]:
    values: dict[str, object] = {"home": True, "home_since": None, "me_home": True,
                                 "workday_today": now.weekday() < 5}
    values.update(inputs)
    occ = Occupancy(now, HouseInputs(**values), settings)  # type: ignore[arg-type]
    return plan_house(now, occ, ROOMS, energy or Energy(outdoor_c=8.0))


def target(zone_plan: ZonePlan, when: datetime) -> float | None:
    current = zone_plan.steps[0].want
    for step in zone_plan.steps:
        if step.start > when:
            break
        current = step.want
    return current.target_c


def reason(zone_plan: ZonePlan, when: datetime) -> str:
    current = zone_plan.steps[0].want
    for step in zone_plan.steps:
        if step.start > when:
            break
        current = step.want
    return current.reason


# ------------------------------------------------------------------ children


def test_school_day_kids_rooms_are_warm_when_chloe_brings_them_back() -> None:
    """Chloé 10:30-18:00: back at 18:30 (the late bound), room at 19 by then."""
    plans = plan(at(TUESDAY, 12), chloe_work=(work(TUESDAY, (10, 30), (18, 0)),))
    assert target(plans["malo"], at(TUESDAY, 12)) == 16
    assert target(plans["malo"], at(TUESDAY, 18, 30)) == 19


def test_kids_room_preheats_before_their_return() -> None:
    plans = plan(at(TUESDAY, 12), chloe_work=(work(TUESDAY, (10, 30), (18, 0)),))
    assert "préchauffe" in reason(plans["malo"], at(TUESDAY, 17, 30))


def test_early_work_still_brings_them_back_at_17() -> None:
    """Chloé 08:30-16:00: back at 17:00, not 16:30."""
    plans = plan(at(TUESDAY, 9), chloe_work=(work(TUESDAY, (8, 30), (16, 0)),))
    assert target(plans["malo"], at(TUESDAY, 17)) == 19
    assert "17:00" in reason(plans["malo"], at(TUESDAY, 16, 45))


def test_wednesday_kids_are_home_all_day() -> None:
    plans = plan(at(WEDNESDAY, 9))
    assert target(plans["malo"], at(WEDNESDAY, 11)) == 19


def test_holidays_kids_are_home() -> None:
    plans = plan(at(TUESDAY, 9), holiday_today=True)
    assert target(plans["malo"], at(TUESDAY, 11)) == 19


# ------------------------------------------------------------------- morning


def test_up_with_chloe_90_min_before_her_work() -> None:
    """Chloé at 08:30: up at 07:00, salon at 20 °C by then."""
    plans = plan(at(TUESDAY, 1), chloe_work=(work(TUESDAY, (8, 30), (16, 0)),))
    assert reason(plans["salon"], at(TUESDAY, 7)) == "lever 07:00"


def test_up_at_0730_otherwise() -> None:
    plans = plan(at(TUESDAY, 1), chloe_work=(work(TUESDAY, (10, 30), (18, 0)),))
    assert reason(plans["salon"], at(TUESDAY, 7, 30)) == "lever 07:30"


def test_salon_needs_only_20_by_the_wake() -> None:
    """Held at 19 °C overnight, 19 → 20 °C at 1.2 °C/h is 50 min (+15):
    from 06:30 for 07:30, not from 04:45 as 22 °C would need."""
    room = ROOMS["salon"]
    ROOMS["salon"] = Room(SALON, temp_c=18.0, rate_c_h=1.2, loss_per_h=0.0001)
    try:
        plans = plan(at(TUESDAY, 1), chloe_work=(work(TUESDAY, (10, 30), (18, 0)),))
    finally:
        ROOMS["salon"] = room
    assert (target(plans["salon"], at(TUESDAY, 6, 15)),
            target(plans["salon"], at(TUESDAY, 6, 30))) == (19, 22)


def salon_at(now: datetime, temp_c: float | None, previous: dict[str, ZonePlan] | None = None,
             **inputs: object) -> dict[str, ZonePlan]:
    values: dict[str, object] = {"home": True, "home_since": None, "me_home": True,
                                 "workday_today": True,
                                 "chloe_work": (work(TUESDAY, (10, 30), (18, 0)),)}
    values.update(inputs)
    occ = Occupancy(now, HouseInputs(**values), NO_CLEANER)  # type: ignore[arg-type]
    rooms = {"salon": Room(SALON, temp_c=temp_c, rate_c_h=0.8, loss_per_h=0.02)}
    return plan_house(now, occ, rooms, Energy(outdoor_c=6.0), previous=previous)


def test_a_running_preheat_does_not_stop_once_nearly_warm() -> None:
    """25/12: at 19.9 °C at 07:09 the salon fell back to 19 °C for 20 min."""
    started = salon_at(at(TUESDAY, 6, 30), 19.4)
    later = salon_at(at(TUESDAY, 7, 9), 19.9, started)
    assert (started["salon"].now.target_c, later["salon"].now.target_c) == (22, 22)


def test_a_running_preheat_survives_an_unread_thermostat() -> None:
    started = salon_at(at(TUESDAY, 6, 30), 19.4)
    assert salon_at(at(TUESDAY, 7, 9), None, started)["salon"].now.target_c == 22


def test_a_preheat_not_started_is_not_forced() -> None:
    idle = salon_at(at(TUESDAY, 6, 30), 20.5)
    assert salon_at(at(TUESDAY, 6, 45), 20.4, idle)["salon"].now.target_c == 19


def test_a_running_preheat_hands_over_to_the_wake() -> None:
    started = salon_at(at(TUESDAY, 7, 15), 19.4)
    assert salon_at(at(TUESDAY, 7, 30), 20.1, started)["salon"].now.reason == "lever 07:30"


def test_a_running_preheat_stops_when_its_rise_moves_away() -> None:
    """Chloé's work found to start later: judged afresh."""
    early = salon_at(at(TUESDAY, 5, 15), 19.4,
                     chloe_work=(work(TUESDAY, (8, 0), (14, 0)),))
    moved = salon_at(at(TUESDAY, 5, 30), 19.9, early)
    assert (early["salon"].now.target_c, moved["salon"].now.target_c) == (22, 19)


def test_bedrooms_night_ends_at_06_even_if_the_salon_starts_later() -> None:
    """Off, they lose 0-0.5 °C by 07:30: not worth a restart at peak price."""
    plans = plan(at(TUESDAY, 1), chloe_work=(work(TUESDAY, (10, 30), (18, 0)),))
    assert (target(plans["parents"], at(TUESDAY, 5, 45)),
            target(plans["parents"], at(TUESDAY, 6))) == (19, 16)


def test_bedrooms_night_ends_with_an_earlier_wake() -> None:
    """Chloé at 06:00: up at 04:30, the bedrooms' night ends then."""
    plans = plan(at(TUESDAY, 1), chloe_work=(work(TUESDAY, (6, 0), (14, 0)),))
    assert (target(plans["parents"], at(TUESDAY, 4, 15)),
            target(plans["parents"], at(TUESDAY, 4, 30))) == (19, 16)


def test_parents_room_unheated_on_a_weekend_day() -> None:
    """Lived in only at night, weekends included: floor by day, 19 °C from 17:00."""
    saturday = datetime(2026, 12, 12, tzinfo=TZ)
    plans = plan(at(saturday, 1))
    assert (target(plans["parents"], at(saturday, 11)),
            target(plans["parents"], at(saturday, 18))) == (16, 19)


# -------------------------------------------------------------------- bureau


def test_bureau_heats_only_once_i_am_back() -> None:
    plans = plan(at(TUESDAY, 8, 40), me_home=True)
    assert target(plans["bureau"], at(TUESDAY, 8, 40)) == 23


def test_bureau_does_not_anticipate_my_return() -> None:
    plans = plan(at(TUESDAY, 8, 10), me_home=False)
    assert target(plans["bureau"], at(TUESDAY, 8, 10)) is None


def test_cowork_keeps_the_bureau_off_even_home() -> None:
    plans = plan(at(TUESDAY, 9), cowork=(work(TUESDAY, (8, 0), (18, 0)),))
    assert target(plans["bureau"], at(TUESDAY, 10)) is None


def test_with_a_guest_on_holiday_the_bureau_holds_19_all_day() -> None:
    plans = plan(at(TUESDAY, 0, 30), guest=True, holiday_today=True)
    assert [target(plans["bureau"], at(TUESDAY, hour)) for hour in (1, 7, 10, 14, 18, 23)] == [19] * 6


def test_with_a_guest_on_a_school_day_the_bureau_is_off_by_day() -> None:
    plans = plan(at(TUESDAY, 0, 30), guest=True)
    assert (target(plans["bureau"], at(TUESDAY, 1)), target(plans["bureau"], at(TUESDAY, 10)),
            target(plans["bureau"], at(TUESDAY, 23))) == (19, 16, 19)


def test_the_children_out_do_not_cool_the_guest() -> None:
    plans = plan(at(TUESDAY, 9), guest=True, holiday_today=True,
                 kids_away=(work(TUESDAY, (8, 0), (20, 0)),))
    assert (target(plans["bureau"], at(TUESDAY, 12)),
            target(plans["malo"], at(TUESDAY, 12))) == (19, 16)


def test_with_a_guest_rouge_does_not_cool_the_bureau() -> None:
    plans = plan(at(TUESDAY, 12), Energy(outdoor_c=8.0, rouge_today=True, soc_pct=30.0),
                 guest=True)
    assert target(plans["bureau"], at(TUESDAY, 21)) == 19


def test_bureau_projected_is_conditional() -> None:
    plans = plan(at(TUESDAY, 6))
    assert "si tu es là" in reason(plans["bureau"], at(TUESDAY, 9))


# --------------------------------------------------------------------- salon


def test_salon_return_preheats_to_21_only() -> None:
    """Back at 16:30, the salon at 20 °C: 20 → 21 °C at 1.2 °C/h is 50 min
    (+15), from 15:30, not from 14:45 as 22 °C would need."""
    plans = plan(at(TUESDAY, 10), chloe_work=(work(TUESDAY, (8, 30), (16, 0)),))
    assert (target(plans["salon"], at(TUESDAY, 15, 15)),
            target(plans["salon"], at(TUESDAY, 15, 30))) == (20, 22)


def test_salon_alone_at_home_holds_20() -> None:
    plans = plan(at(TUESDAY, 10), chloe_work=(work(TUESDAY, (8, 30), (16, 0)),))
    assert target(plans["salon"], at(TUESDAY, 10)) == 20


def test_salon_comfortable_when_chloe_is_back() -> None:
    plans = plan(at(TUESDAY, 10), chloe_work=(work(TUESDAY, (8, 30), (16, 0)),))
    assert target(plans["salon"], at(TUESDAY, 16, 30)) == 22


def test_salon_lights_out_is_bedtime() -> None:
    now = at(TUESDAY, 21, 30)
    plans = plan(now, salon_dark_since=at(TUESDAY, 21, 20))
    assert reason(plans["salon"], now) == "coucher"


def test_salon_holds_19_overnight() -> None:
    plans = plan(at(TUESDAY, 21))
    assert target(plans["salon"], at(TUESDAY, 23) + timedelta(hours=4)) == 19


def test_salon_lights_out_with_the_tv_on_is_not_bedtime() -> None:
    now = at(TUESDAY, 21, 30)
    plans = plan(now, salon_dark_since=at(TUESDAY, 21, 20), tv_on=True)
    assert reason(plans["salon"], now) == "confort"


# ------------------------------------------------------------------- absence


def test_me_home_is_the_house_home() -> None:
    """09/12: the house read away at 14:49 while I was home."""
    now = at(WEDNESDAY, 17)
    plans = plan(now, home=False, home_since=now - timedelta(hours=3), me_home=True)
    assert target(plans["salon"], now) == 22


def test_short_absence_changes_nothing() -> None:
    now = at(WEDNESDAY, 14)
    plans = plan(now, home=False, home_since=now - timedelta(minutes=45), me_home=False)
    assert target(plans["salon"], now) == 22


def test_absence_of_three_hours_lowers_the_salon_only() -> None:
    now = at(WEDNESDAY, 14)
    plans = plan(now, home=False, home_since=now - timedelta(hours=3), me_home=False)
    # A Wednesday with the house empty: the bedrooms wait for the evening.
    assert (target(plans["salon"], now), target(plans["malo"], now)) == (19, 16)


def test_wednesday_someone_home_keeps_the_kids_rooms_warm() -> None:
    plans = plan(at(WEDNESDAY, 14), home=True, me_home=False)
    assert target(plans["malo"], at(WEDNESDAY, 14)) == 19


def test_long_absence_keeps_floors() -> None:
    now = at(WEDNESDAY, 20)
    plans = plan(now, home=False, home_since=now - timedelta(hours=7), me_home=False)
    assert (target(plans["salon"], now), target(plans["malo"], now)) == (18, 16)


def test_announced_return_ends_the_absence() -> None:
    """Out with Chloé at work: back at the end of her work and commute."""
    now = at(WEDNESDAY, 14)
    plans = plan(now, home=False, home_since=at(WEDNESDAY, 8), me_home=False,
                 chloe_work=(work(WEDNESDAY, (8, 0), (16, 0)),))
    assert target(plans["salon"], at(WEDNESDAY, 16, 30)) == 22


# --------------------------------------------------------------------- rouge


def test_rouge_cuts_salon_by_one_with_the_battery_on_track() -> None:
    plans = plan(at(TUESDAY, 9), Energy(rouge_today=True, soc_pct=90, outdoor_c=8.0))
    assert target(plans["salon"], at(TUESDAY, 19)) == 21


def test_rouge_cuts_by_two_below_the_trajectory() -> None:
    plans = plan(at(TUESDAY, 9), Energy(rouge_today=True, soc_pct=40, outdoor_c=8.0))
    assert target(plans["salon"], at(TUESDAY, 19)) == 20


def test_rouge_never_cuts_bedrooms() -> None:
    plans = plan(at(TUESDAY, 9), Energy(rouge_today=True, soc_pct=40, outdoor_c=8.0))
    assert target(plans["malo"], at(TUESDAY, 20)) == 19


def test_rouge_eve_preheats_the_salon_in_off_peak() -> None:
    plans = plan(at(TUESDAY, 23), Energy(rouge_tomorrow=True, soc_pct=90, outdoor_c=8.0))
    assert target(plans["salon"], at(TUESDAY, 23) + timedelta(hours=5, minutes=30)) == 22


def test_trajectory_is_the_old_automations() -> None:
    assert (trajectory_pct(at(TUESDAY, 18)), trajectory_pct(at(TUESDAY, 22))) == (51, 23)


# --------------------------------------------------------------- clim watch


def test_clim_drawing_without_demand_for_15_min_alerts() -> None:
    watch, now = ClimWatch(), at(TUESDAY, 20)
    watch.feed(now, 900, calling=False)
    watch.feed(now + timedelta(minutes=15), 900, calling=False)
    assert watch.alert(now + timedelta(minutes=15))


def test_a_zone_calling_clears_it() -> None:
    watch, now = ClimWatch(), at(TUESDAY, 20)
    watch.feed(now, 900, calling=False)
    watch.feed(now + timedelta(minutes=10), 900, calling=True)
    assert not watch.alert(now + timedelta(minutes=20))


# ------------------------------------------------------------------ holidays

CLEANER = HouseSettings()
# Away from Saturday 05/12 to Tuesday 15/12, back at 18:00.
TRIP = Span(datetime(2026, 12, 5, tzinfo=TZ), datetime(2026, 12, 15, 18, tzinfo=TZ))


def test_away_every_room_holds_its_holiday_setpoint() -> None:
    plans = plan(at(WEDNESDAY, 10), home=False, trips=(TRIP,))
    assert {zone: target(p, at(WEDNESDAY, 14)) for zone, p in plans.items()} == {
        "salon": 16, "bureau": 12, "parents": 18, "malo": 12}


def test_away_warm_on_the_sun_now_only() -> None:
    plans = plan(at(WEDNESDAY, 13), Energy(outdoor_c=8.0, trip_warm=True),
                 home=False, trips=(TRIP,))
    assert (target(plans["salon"], at(WEDNESDAY, 13)),
            target(plans["salon"], at(WEDNESDAY, 15))) == (20, 16)


def test_away_the_sun_never_lowers_a_room() -> None:
    plans = plan(at(WEDNESDAY, 13), Energy(outdoor_c=8.0, trip_warm=True),
                 home=False, trips=(TRIP,), settings=HouseSettings(trip_sun_c=17))
    assert target(plans["parents"], at(WEDNESDAY, 13)) == 18


def test_away_a_rouge_day_cuts_no_holiday_setpoint() -> None:
    plans = plan(at(WEDNESDAY, 10), Energy(outdoor_c=5.0, rouge_today=True, soc_pct=20),
                 home=False, trips=(TRIP,))
    assert target(plans["salon"], at(WEDNESDAY, 14)) == 16


def test_away_the_empty_house_is_not_cooled() -> None:
    plans = plan(at(WEDNESDAY, 10), Energy(outdoor_c=30.0, cooling=True),
                 home=False, trips=(TRIP,))
    assert target(plans["parents"], at(WEDNESDAY, 14)) is None


def test_trip_warm_starts_on_a_full_battery_exporting() -> None:
    energy = Energy(surplus_w=1500, battery_full=True, soc_pct=100, pv_w=2500)
    assert trip_warm(False, energy, NO_CLEANER)


def test_trip_warm_does_not_start_while_the_battery_charges() -> None:
    energy = Energy(surplus_w=1500, battery_full=False, soc_pct=97, pv_w=2500)
    assert not trip_warm(False, energy, NO_CLEANER)


def test_trip_warm_holds_while_the_battery_covers_the_climb() -> None:
    """The clim draws 3 kW from 12 °C: importing, battery no longer full."""
    energy = Energy(surplus_w=-1500, battery_full=False, soc_pct=94, pv_w=1500)
    assert trip_warm(True, energy, NO_CLEANER)


def test_trip_warm_stops_at_the_battery_floor() -> None:
    energy = Energy(surplus_w=-1500, battery_full=False, soc_pct=79, pv_w=1500)
    assert not trip_warm(True, energy, NO_CLEANER)


def test_trip_warm_stops_when_the_sun_goes() -> None:
    energy = Energy(surplus_w=-2500, battery_full=False, soc_pct=95, pv_w=300)
    assert not trip_warm(True, energy, NO_CLEANER)


def test_the_last_day_is_warm_by_the_return() -> None:
    plans = plan(datetime(2026, 12, 15, 8, tzinfo=TZ), home=False, trips=(TRIP,),
                 settings=NO_CLEANER)
    salon = plans["salon"]
    assert (target(salon, datetime(2026, 12, 15, 18, tzinfo=TZ)) == 22
            and "préchauffe" in reason(salon, datetime(2026, 12, 15, 17, tzinfo=TZ)))


# ------------------------------------------------------------------ cleaner


def test_cleaner_finds_every_room_at_18() -> None:
    plans = plan(at(TUESDAY, 6), settings=CLEANER, me_home=False)
    assert all(target(p, at(TUESDAY, 9)) >= 18 for p in plans.values())


def test_cleaner_a_cold_room_is_preheated_for_9() -> None:
    """Away, the bedroom drifted to 14 °C: 4 °C at 0.7 °C/h starts before 03:30."""
    occ = Occupancy(at(TUESDAY, 1), HouseInputs(home=False, home_since=None, me_home=False,
                                                trips=(TRIP,)), CLEANER)
    cold = {"malo": Room(KIDS, temp_c=14.0, rate_c_h=0.7, loss_per_h=0.004)}
    malo = plan_house(at(TUESDAY, 1), occ, cold, Energy(outdoor_c=8.0))["malo"]
    assert (target(malo, at(TUESDAY, 3, 30)), target(malo, at(TUESDAY, 13))) == (18, 12)


def test_cleaner_while_away() -> None:
    plans = plan(at(TUESDAY, 6), settings=CLEANER, home=False, trips=(TRIP,))
    assert (target(plans["salon"], at(TUESDAY, 10)),
            target(plans["salon"], at(TUESDAY, 13))) == (18, 16)


def test_cleaner_in_summer_at_most_27() -> None:
    plans = plan(at(TUESDAY, 6), Energy(outdoor_c=30.0, cooling=True), settings=CLEANER)
    assert reason(plans["salon"], at(TUESDAY, 10)) == "ménage" and target(
        plans["salon"], at(TUESDAY, 10)) == 27


def test_cleaner_keeps_a_warmer_salon() -> None:
    plans = plan(at(TUESDAY, 6), settings=CLEANER, chloe_work=(work(TUESDAY, (8, 30), (18, 0)),))
    assert target(plans["salon"], at(TUESDAY, 10)) == 20


def test_cleaner_bureau_projected_still_says_if_i_am_there() -> None:
    plans = plan(at(TUESDAY, 6), settings=CLEANER)
    assert reason(plans["bureau"], at(TUESDAY, 10)) == "ménage · 23 °C si tu es là"


def test_trip_warm_stops_when_the_grid_covers_the_clim() -> None:
    energy = Energy(soc_pct=95, pv_w=1500, grid_import_w=2500)
    assert not trip_warm(True, energy, NO_CLEANER)


def test_trip_warm_survives_a_passing_cloud() -> None:
    energy = Energy(soc_pct=95, pv_w=700, grid_import_w=0)
    assert trip_warm(True, energy, NO_CLEANER)


def test_away_in_summer_the_house_is_not_cooled() -> None:
    plans = plan(at(WEDNESDAY, 13), Energy(outdoor_c=30.0, cooling=True, trip_warm=True),
                 home=False, trips=(TRIP,))
    assert target(plans["salon"], at(WEDNESDAY, 13)) is None
