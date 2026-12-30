"""Where the household is: close, on the way, far, and when back home."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from logic.occupancy import HouseInputs, HouseSettings, Occupancy, Span
from logic.whereabouts import (ELSEWHERE, ERRAND, FAMILY, FAR, MID, NEAR, UNKNOWN, WORK,
                               Whereabouts, place_kind)

TZ = ZoneInfo("Europe/Paris")
T0 = datetime(2026, 12, 12, 14, 0, tzinfo=TZ)  # a Saturday
TUESDAY = datetime(2026, 12, 15, 11, 0, tzinfo=TZ)


def at(minute: float) -> datetime:
    return T0 + timedelta(minutes=minute)


def where(*fixes: tuple[str, float, float]) -> Whereabouts:
    w = Whereabouts()
    for person, km, minute in fixes:
        w.feed(person, km, at(minute))
    return w


def band(w: Whereabouts, minute: float = 0) -> str:
    return w.locate(at(minute), 10, 100)


# ----------------------------------------------------------------- bands


def test_the_closest_within_reach_is_near() -> None:
    assert band(where(("q", 4, 0), ("c", 300, 0))) == NEAR


def test_near_holds_a_little_beyond_its_reach() -> None:
    w = where(("q", 4, 0))
    band(w)
    w.feed("q", 11, at(5))
    assert band(w, 5) == NEAR


def test_near_is_left_beyond_its_margin() -> None:
    w = where(("q", 4, 0))
    band(w)
    w.feed("q", 13, at(5))
    assert band(w, 5) == MID


def test_an_old_fix_is_unknown() -> None:
    assert band(where(("q", 4, 0)), 180) == UNKNOWN


def test_a_phone_still_at_the_shops_stays_fresh() -> None:
    w = where(("q", 4, 0))
    w.feed("q", 4, at(170), seen=at(170))
    assert band(w, 180) == NEAR


def test_one_unread_of_two_is_never_far() -> None:
    w = where(("q", 300, 0))
    w.feed("c", None, at(0))
    assert band(w) == MID


def test_everyone_far_is_far() -> None:
    assert band(where(("q", 300, 0), ("c", 310, 0))) == FAR


def test_far_holds_a_little_within_its_reach() -> None:
    w = where(("q", 300, 0))
    band(w)
    w.feed("q", 95, at(5))
    assert band(w, 5) == FAR


def test_far_is_left_within_its_margin() -> None:
    w = where(("q", 300, 0))
    band(w)
    w.feed("q", 85, at(5))
    assert band(w, 5) == MID


def test_far_survives_a_silent_valley() -> None:
    w = where(("q", 300, 0))
    band(w)
    assert band(w, 6 * 60) == FAR


def test_far_ends_after_a_day_without_news() -> None:
    w = where(("q", 300, 0))
    band(w)
    assert band(w, 25 * 60) == UNKNOWN


# --------------------------------------------------------------- arrival


def test_coming_closer_gives_the_arrival_at_that_pace() -> None:
    """300 → 250 km in 30 min: 100 km/h, home 2 h 30 later."""
    w = where(("q", 300, 0), ("q", 250, 30))
    assert w.arriving(at(30)) == at(180)


def test_the_pace_is_clamped_to_the_road() -> None:
    w = where(("q", 300, 0), ("q", 100, 10))
    assert w.arriving(at(10)) == at(10) + timedelta(hours=100 / 110)


def test_the_last_kilometres_keep_the_arrival() -> None:
    """Fixes close together near home: the armed approach holds."""
    w = where(("q", 20, 0), ("q", 10, 10), ("q", 3.5, 16), ("q", 2.2, 18))
    assert w.arriving(at(18)) is not None


def test_turning_back_releases_the_arrival() -> None:
    w = where(("q", 20, 0), ("q", 10, 10), ("q", 13, 20))
    assert w.arriving(at(20)) is None


def test_an_arrival_long_past_is_released() -> None:
    w = where(("q", 60, 0), ("q", 40, 15))
    w.feed("q", 40, at(15), seen=at(120))
    assert w.arriving(at(15 + 30 + 31)) is None  # 80 km/h: due at +45 min


def test_moving_away_gives_no_arrival() -> None:
    assert where(("q", 10, 0), ("q", 30, 20)).arriving(at(20)) is None


def test_gps_noise_gives_no_arrival() -> None:
    assert where(("q", 10, 0), ("q", 9, 20)).arriving(at(20)) is None


def test_the_earliest_of_us_counts() -> None:
    w = where(("q", 300, 0), ("q", 250, 30), ("c", 20, 0), ("c", 10, 10))
    assert w.arriving(at(30)) < at(60)


def test_a_route_time_replaces_the_pace() -> None:
    w = where(("q", 60, 0), ("q", 40, 15))
    w.set_route("q", 50 * 60, at(15))
    assert w.arriving(at(15)) == at(65)


# ---------------------------------------------------------- during a stay


def slept(km: float) -> Whereabouts:
    """Slept ``km`` from home, the night before ``T0``."""
    w = Whereabouts()
    w.feed("q", km, at(-60))
    w.locate(T0.replace(hour=3), 10, 100)
    return w


def test_an_outing_during_a_stay_is_no_return() -> None:
    """Measured: 322 → 317 km, then a route time of 5 h 08."""
    w = slept(322.1)
    w.feed("q", 317.5, at(2))
    w.set_route("q", 308 * 60, at(3))
    w.feed("q", 314.4, at(18))
    assert w.arriving(at(18), stay=True) is None


def test_an_outing_is_no_return_even_after_a_restart() -> None:
    """Where we slept is not known: the start of the approach counts."""
    w = where(("q", 322.1, 0), ("q", 317.5, 2))
    assert w.arriving(at(2), stay=True) is None


def test_leaving_a_place_during_a_stay_is_no_return() -> None:
    w = where(("q", 322, 0))
    w.set_route("q", 300 * 60, at(0))
    assert w.arriving(at(0), stay=True) is None


def test_back_from_a_trip_farther_is_no_return() -> None:
    """Slept at 322 km, 390 for the day: back to the hotel."""
    w = slept(322)
    w.feed("q", 390, at(0))
    w.feed("q", 325, at(60))
    assert w.arriving(at(60), stay=True) is None


def test_fifty_kilometres_closer_is_the_return() -> None:
    w = slept(322)
    w.feed("q", 300, at(0))
    w.feed("q", 272, at(20))
    assert w.arriving(at(20), stay=True) is not None


def test_a_return_with_a_turn_back_still_counts() -> None:
    w = slept(322)
    for km, minute in ((300, 0), (304, 5), (290, 15), (271, 30)):
        w.feed("q", km, at(minute))
    assert w.arriving(at(30), stay=True) is not None


def test_a_stay_nearby_ends_half_way() -> None:
    w = slept(60)
    w.feed("q", 45, at(10))
    before = w.arriving(at(10), stay=True)
    w.feed("q", 29, at(25))
    assert (before, w.arriving(at(25), stay=True) is not None) == (None, True)


def test_a_return_driven_at_three_keeps_its_arrival() -> None:
    w = slept(322)
    for km, minute in ((250, 720), (130, 795)):  # 02:00, 03:15
        w.feed("q", km, at(minute))
        w.locate(at(minute), 10, 100)
    assert w.arriving(at(795), stay=True) is not None


def test_slept_away_off_the_calendar_an_outing_is_no_return() -> None:
    w = slept(322)
    w.feed("q", 317, at(2))
    assert w.arriving(at(2)) is None


def test_back_home_forgets_where_one_slept() -> None:
    w = slept(9)
    for km, minute in ((0.1, 0), (9, 60), (6.5, 65)):
        w.feed("q", km, at(minute))
    assert w.arriving(at(65)) is not None


def test_where_one_slept_survives_a_restart() -> None:
    w = Whereabouts()
    w.load_slept(slept(322).slept())
    w.feed("q", 385, at(0))
    w.feed("q", 325, at(60))
    assert w.arriving(at(60), stay=True) is None


def test_a_night_at_home_is_no_stay() -> None:
    w = slept(0.1)
    w.feed("q", 322, at(0))
    w.feed("q", 317, at(5))
    assert w.arriving(at(5), stay=True) is None


def test_an_unread_phone_keeps_where_it_slept() -> None:
    w = slept(322)
    w.feed("q", None, at(0))
    w.feed("q", 390, at(5))
    w.feed("q", 325, at(65))
    assert w.arriving(at(65), stay=True) is None


# ---------------------------------------------------------------- routes


def test_leaving_a_place_asks_for_a_route() -> None:
    w = Whereabouts()
    w.feed("c", 9, at(0), zone="Parents Chloé", kind=FAMILY)
    w.feed("c", 9.2, at(5), zone="not_home")
    assert w.wants_route("c", at(5)) is True


def test_sitting_still_asks_for_nothing() -> None:
    w = Whereabouts()
    w.feed("c", 9, at(0), zone="Parents Chloé", kind=FAMILY)
    assert w.wants_route("c", at(5)) is False


def test_a_route_is_not_asked_twice_in_ten_minutes() -> None:
    w = where(("q", 60, 0), ("q", 40, 15))
    w.route_asked("q", at(15))
    w.feed("q", 35, at(20))
    assert w.wants_route("q", at(20)) is False


# ---------------------------------------------------------------- places


def test_a_shop_is_an_errand() -> None:
    assert place_kind("Carrefour", "mdi:cart") == ERRAND


def test_a_briefcase_is_work() -> None:
    assert place_kind("Travail Chloé", "mdi:briefcase") == WORK


def test_out_of_any_place_is_elsewhere() -> None:
    assert place_kind("not_home", None) == ELSEWHERE


def test_at_work_nearby_keeps_nothing_warm() -> None:
    w = Whereabouts()
    w.feed("c", 6, at(0), zone="Travail Chloé", kind=WORK)
    band(w)
    assert w.nearby(at(0), 10) is None


def test_at_the_shops_nearby_is_an_errand() -> None:
    w = Whereabouts()
    w.feed("c", 6, at(0), zone="Travail Chloé", kind=WORK)
    w.feed("q", 4, at(0), zone="Carrefour", kind=ERRAND)
    band(w)
    assert w.nearby(at(0), 10) == ERRAND


# -------------------------------------------------------------- the house


def occupancy(now: datetime, **inputs) -> Occupancy:
    base = {"home": False, "home_since": now - timedelta(hours=3), "me_home": False}
    return Occupancy(now, HouseInputs(**{**base, **inputs}), HouseSettings())


def test_the_arrival_times_the_return_of_an_empty_house() -> None:
    back = T0 + timedelta(hours=2)
    occ = occupancy(T0, arriving=back)
    assert (occ.home(back - timedelta(minutes=15)), occ.home(back)) == (False, True)


def test_an_arrival_before_the_trips_end_brings_the_return_forward() -> None:
    back = T0 + timedelta(hours=2)
    occ = occupancy(T0, trips=(Span(T0 - timedelta(days=2), T0 + timedelta(days=7)),),
                    arriving=back)
    assert occ.home(back) is True


def test_the_stay_ends_at_the_arrival() -> None:
    back = T0 + timedelta(hours=2)
    occ = occupancy(T0, trips=(Span(T0 - timedelta(days=2), T0 + timedelta(days=7)),),
                    arriving=back)
    assert (occ.on_trip(T0), occ.on_trip(back)) == (True, False)


def test_out_shopping_the_house_is_lived_in() -> None:
    assert occupancy(T0, near="course").home(T0) is True


def test_out_shopping_past_the_hold_the_absence_counts() -> None:
    assert occupancy(T0, near="course", home_since=T0 - timedelta(hours=9)).home(T0) is False


def test_somewhere_unknown_on_a_workday_nothing_is_held() -> None:
    """Tuesday 11:00, Chloé at work, the children at school."""
    work = (Span(TUESDAY.replace(hour=8), TUESDAY.replace(hour=17)),)
    assert occupancy(TUESDAY, near="ailleurs", chloe_work=work).home(TUESDAY) is False


def test_somewhere_unknown_on_a_saturday_is_held() -> None:
    assert occupancy(T0, near="ailleurs").home(T0) is True


def test_a_work_event_makes_any_place_work():
    from logic.whereabouts import ERRAND, WORK, kind_while
    assert kind_while(ERRAND, True) == WORK


def test_off_work_the_place_keeps_its_kind():
    from logic.whereabouts import ERRAND, kind_while
    assert kind_while(ERRAND, False) == ERRAND
