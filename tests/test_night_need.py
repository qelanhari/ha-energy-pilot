"""The coming night: from the sun's leaving to its return."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.night_need import house_kwh, night_need, night_window  # noqa: E402
from logic.solar_curve import Sky  # noqa: E402

TZ = timezone(timedelta(hours=1))
HOUSE = tuple([200.0] * 24)


def _day(d: int, hour: int) -> datetime:
    return datetime(2026, 12, d, hour, tzinfo=TZ)


def _sky() -> Sky:
    """Sun covers the house 10:00-16:00 on the 2nd and the 3rd; nothing else listed."""
    curve = {_day(d, h): 2000.0 for d in (2, 3) for h in range(10, 16)}
    return Sky(curve=curve, house_w=HOUSE)


def test_in_the_evening_the_night_starts_now():
    assert night_window(_sky(), _day(2, 21)) == (_day(2, 21), _day(3, 10))


def test_at_noon_the_night_starts_when_the_sun_stops_covering():
    assert night_window(_sky(), _day(2, 12)) == (_day(2, 16), _day(3, 10))


def test_no_sun_ahead_no_night():
    assert night_window(Sky(curve={}, house_w=HOUSE), _day(2, 21)) is None


def test_the_profile_is_integrated_by_the_hour():
    assert house_kwh(HOUSE, _day(2, 21), _day(3, 10)) == pytest.approx(13 * 0.2)


def test_partial_hours_count_their_share():
    start = _day(2, 21) + timedelta(minutes=30)
    assert house_kwh(HOUSE, start, _day(2, 22)) == pytest.approx(0.1)


def test_the_clim_is_added_over_the_night():
    need = night_need(_day(2, 21), _sky(), clim_w=1000.0, planned_kwh=1.5)
    assert need.total_kwh == pytest.approx(13 * 0.2 + 13 * 1.0 + 1.5)


def test_an_unknown_clim_is_an_unknown_need():
    assert night_need(_day(2, 21), _sky(), clim_w=None) is None
