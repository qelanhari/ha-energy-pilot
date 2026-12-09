"""Stops outside the zones, what they are, and planned activities."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from logic.places import (STAY, Activity, Places, Poi, Stop, activity_at, back_from, zone_of,
                          poi_kind)
from logic.whereabouts import ELSEWHERE, ERRAND

TZ = ZoneInfo("Europe/Paris")
T0 = datetime(2026, 12, 12, 14, 0, tzinfo=TZ)
SHOP = (43.6477553, 3.8328768)
HALL = (43.701535, 3.86567)


def at(minute: float) -> datetime:
    return T0 + timedelta(minutes=minute)


def test_a_grocery_is_an_errand() -> None:
    assert poi_kind(["point_of_interest", "business.shop.grocery"]) == ERRAND


def test_a_hotel_is_a_stay() -> None:
    assert poi_kind(["point_of_interest", "hospitality.hotel"]) == STAY


def test_a_bare_address_is_elsewhere() -> None:
    assert poi_kind([]) == ELSEWHERE


def test_ten_minutes_in_place_is_a_stop() -> None:
    stop = Stop()
    stop.feed(SHOP, at(0))
    stop.feed((SHOP[0] + 0.0005, SHOP[1]), at(10))  # ~55 m: still there
    assert stop.due(at(10)) is True


def test_moving_on_is_no_stop() -> None:
    stop = Stop()
    stop.feed(SHOP, at(0))
    stop.feed((SHOP[0] + 0.01, SHOP[1]), at(10))  # ~1 km
    assert stop.due(at(10)) is False


def test_a_stop_is_looked_up_once() -> None:
    stop = Stop()
    stop.feed(SHOP, at(0))
    stop.looked_up = True
    assert stop.due(at(30)) is False


def test_a_cell_never_looked_up_is_unknown() -> None:
    assert Places().known(SHOP) is False


def test_a_cell_looked_up_is_remembered() -> None:
    places = Places()
    places.remember(SHOP, Poi("Carrefour", ERRAND))
    assert places.known((SHOP[0] + 0.0001, SHOP[1])) == Poi("Carrefour", ERRAND)


HAND = Activity("Hand Q & C", at(-60), at(60), HALL, "480 Rue du Mas d'Aussel")


def test_at_an_activity_under_way() -> None:
    assert activity_at([HAND], (HALL[0] + 0.001, HALL[1]), T0) is HAND


def test_far_from_the_activity_it_is_not_it() -> None:
    assert activity_at([HAND], SHOP, T0) is None


def test_after_the_activity_it_is_over() -> None:
    assert activity_at([HAND], HALL, at(61)) is None


def test_back_at_the_end_plus_the_drive() -> None:
    assert back_from(HAND, timedelta(minutes=18), 9) == at(78)


def test_without_a_drive_a_town_pace() -> None:
    """25 km at 50 km/h + 5 min."""
    assert back_from(HAND, None, 25) == at(60 + 35)


ZONES = {"Piscine Romy": (43.62, 3.81), "Ping-pong mercredi": (43.6935, 3.8068),
         "Ping-pong jeudi": (43.6927, 3.8002), "Carrefour": (43.64, 3.83)}
WEDNESDAY = datetime(2026, 12, 2, 18, 45, tzinfo=TZ)
THURSDAY = datetime(2026, 11, 26, 17, 30, tzinfo=TZ)
MONDAY = datetime(2026, 12, 1, 17, 30, tzinfo=TZ)


def test_an_event_named_like_a_place_is_there() -> None:
    assert zone_of("Piscine Romy", THURSDAY, ZONES) == (43.62, 3.81)


def test_the_weekday_picks_the_place() -> None:
    assert zone_of("Ping Pong Malo", WEDNESDAY, ZONES) == (43.6935, 3.8068)


def test_on_thursday_the_other_hall() -> None:
    assert zone_of("Ping Pong Malo", THURSDAY, ZONES) == (43.6927, 3.8002)


def test_no_place_for_that_day_is_left_to_the_address() -> None:
    assert zone_of("Ping Pong Malo", MONDAY, ZONES) is None


def test_an_unrelated_event_matches_nothing() -> None:
    assert zone_of("Hand Q & C", THURSDAY, ZONES) is None
