"""Trips away, read from the family calendar (``calendar.commun``'s titles)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

from datetime import date, datetime, time  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

import pytest  # noqa: E402
from logic.vacation import Trip, current_or_next, is_trip, merged, trip_of  # noqa: E402

TZ = ZoneInfo("Europe/Paris")
BACK = time(18, 0)


@pytest.mark.parametrize("title", [
    "Vacances Saint Sauves D’Auverge", "Vacances Saint Sauves D'Auverge",
    "vacances à la mer", "VACANCES Bretagne", "Vacances à Etel"])
def test_a_trip(title: str) -> None:
    assert is_trip(title)


@pytest.mark.parametrize("title", [
    "Vacances chloé", "Vacances Chloé", "Vacances de Noël", "Vacances de la Toussaint",
    "Vacances de printemps", "Vacances d'hiver", "Vacances d’été", "Vacances scolaires",
    "Vacances de février", "Vacances de Pâques", "Vacances zone C",
    "Londres", "Pas en vacances", ""])
def test_not_a_trip(title: str) -> None:
    assert not is_trip(title)


LEAVES, RETURNS = datetime(2026, 4, 25, 12, tzinfo=TZ), datetime(2026, 5, 3, 16, tzinfo=TZ)


def test_an_event_with_hours_gives_the_departure_and_the_return() -> None:
    timed = trip_of("Vacances Bretagne", LEAVES, RETURNS)
    assert timed is not None and timed.away(BACK, TZ) == (LEAVES, RETURNS)


def test_an_hour_in_the_day_is_a_reminder() -> None:
    assert trip_of("Vacances : réserver", LEAVES, LEAVES.replace(hour=13)) is None


def test_half_timed_is_not_read() -> None:
    assert trip_of("Vacances Bretagne", LEAVES, date(2026, 5, 3)) is None


def test_home_between_two_trips_with_hours() -> None:
    first = trip_of("Vacances Bretagne", LEAVES, RETURNS)
    then = trip_of("Vacances Alpes", date(2026, 5, 4), date(2026, 5, 8))
    assert merged([then, first]) == [first, then]


def test_overlapping_trips_keep_the_last_return() -> None:
    first = trip_of("Vacances Bretagne", LEAVES, RETURNS)
    inside = trip_of("Vacances Brest", date(2026, 4, 28), date(2026, 5, 1))
    assert merged([first, inside]) == [first]


def test_same_last_day_the_known_hour_wins() -> None:
    timed = trip_of("Vacances Bretagne", LEAVES, RETURNS)
    all_day = trip_of("Vacances", date(2026, 4, 25), date(2026, 5, 4))
    stay = merged([all_day, timed])
    assert [(trip.leaves, trip.returns) for trip in stay] == [(LEAVES, RETURNS)]


def test_end_is_exclusive() -> None:
    trip = trip_of("Vacances Bretagne", date(2026, 4, 25), date(2026, 5, 3))
    assert trip == Trip(date(2026, 4, 25), date(2026, 5, 2), "Vacances Bretagne")


def test_away_until_the_last_day_at_18() -> None:
    start, end = Trip(date(2026, 4, 25), date(2026, 5, 2)).away(BACK, TZ)
    assert (start, end) == (datetime(2026, 4, 25, tzinfo=TZ), datetime(2026, 5, 2, 18, tzinfo=TZ))


def test_back_to_back_trips_are_one_stay() -> None:
    trips = merged([Trip(date(2026, 5, 3), date(2026, 5, 5)),
                    Trip(date(2026, 4, 25), date(2026, 5, 2))])
    assert trips == [Trip(date(2026, 4, 25), date(2026, 5, 5))]


def test_current_or_next_skips_the_past() -> None:
    trips = [Trip(date(2026, 4, 25), date(2026, 5, 2)), Trip(date(2026, 7, 5), date(2026, 7, 12))]
    now = datetime(2026, 5, 2, 19, tzinfo=TZ)
    assert current_or_next(trips, now, BACK) == trips[1]
