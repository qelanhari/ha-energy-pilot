"""Where the household is: far away, or on the way home."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from logic.occupancy import HouseInputs, HouseSettings, Occupancy, Span
from logic.whereabouts import Whereabouts

TZ = ZoneInfo("Europe/Paris")
T0 = datetime(2026, 12, 12, 14, 0, tzinfo=TZ)  # a Saturday


def where(*fixes: tuple[str, float, int]) -> Whereabouts:
    w = Whereabouts()
    for person, km, minute in fixes:
        w.feed(person, km, T0 + timedelta(minutes=minute))
    return w


def test_everyone_far_is_far() -> None:
    assert where(("q", 300, 0), ("c", 310, 0)).far(100) is True


def test_one_of_us_near_is_not_far() -> None:
    assert where(("q", 300, 0), ("c", 4, 0)).far(100) is False


def test_nobody_located_is_not_far() -> None:
    assert Whereabouts().far(100) is False


def test_an_unread_person_is_forgotten() -> None:
    w = where(("q", 300, 0))
    w.feed("q", None, T0)
    assert w.far(100) is False


def test_coming_closer_gives_the_arrival_at_that_pace() -> None:
    """300 → 250 km in 30 min: 100 km/h, home 2 h 30 later."""
    w = where(("q", 300, 0), ("q", 250, 30))
    assert w.arriving(T0 + timedelta(minutes=30)) == T0 + timedelta(hours=3)


def test_the_pace_is_clamped_to_the_road() -> None:
    """A jump of 200 km in 10 min is not 1200 km/h: 110 at most."""
    w = where(("q", 300, 0), ("q", 100, 10))
    assert w.arriving(T0 + timedelta(minutes=10)) == T0 + timedelta(minutes=10) + timedelta(hours=100 / 110)


def test_moving_away_gives_no_arrival() -> None:
    assert where(("q", 10, 0), ("q", 30, 20)).arriving(T0 + timedelta(minutes=20)) is None


def test_gps_noise_gives_no_arrival() -> None:
    assert where(("q", 10, 0), ("q", 9, 20)).arriving(T0 + timedelta(minutes=20)) is None


def test_an_old_fix_says_nothing() -> None:
    assert where(("q", 300, 0), ("q", 250, 30)).arriving(T0 + timedelta(hours=3)) is None


def test_the_earliest_of_us_counts() -> None:
    w = where(("q", 300, 0), ("q", 250, 30), ("c", 20, 0), ("c", 10, 10))
    assert w.arriving(T0 + timedelta(minutes=30)) < T0 + timedelta(hours=1)


def test_the_arrival_times_the_return_of_an_empty_house() -> None:
    back = T0 + timedelta(hours=2)
    occ = Occupancy(T0, HouseInputs(home=False, home_since=T0 - timedelta(hours=8),
                                    me_home=False, arriving=back), HouseSettings())
    assert (occ.home(back - timedelta(minutes=15)), occ.home(back)) == (False, True)


def test_an_arrival_before_the_trips_end_brings_the_return_forward() -> None:
    back = T0 + timedelta(hours=2)
    trip = Span(T0 - timedelta(days=2), T0 + timedelta(days=7))
    occ = Occupancy(T0, HouseInputs(home=False, home_since=T0 - timedelta(days=2),
                                    me_home=False, trips=(trip,), arriving=back),
                    HouseSettings())
    assert occ.home(back) is True


def test_the_stay_ends_at_the_arrival() -> None:
    back = T0 + timedelta(hours=2)
    trip = Span(T0 - timedelta(days=2), T0 + timedelta(days=7))
    occ = Occupancy(T0, HouseInputs(home=False, home_since=T0 - timedelta(days=2),
                                    me_home=False, trips=(trip,), arriving=back),
                    HouseSettings())
    assert (occ.on_trip(T0), occ.on_trip(back)) == (True, False)
