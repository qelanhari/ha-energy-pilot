"""The clim hour by hour: levels from the bins, shape from the hours."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.clim_profile import (  # noqa: E402
    WEEKEND,
    WORKDAY,
    ClimProfile,
    day_type,
    draw_w,
    kwh_between,
)
from logic.climate_model import (  # noqa: E402
    HEAT,
    OFF,
    ClimModel,
    model_as_dict,
    model_from_dict,
)
from logic.day_heat import DayHeat, lasts_the_peak  # noqa: E402
from logic.energy_plan import peak_need_kwh  # noqa: E402
from logic.night_need import night_need  # noqa: E402
from logic.solar_curve import Sky  # noqa: E402

TZ = timezone(timedelta(hours=1))
MONDAY = datetime(2026, 12, 7, tzinfo=TZ)
SATURDAY = datetime(2026, 12, 12, tzinfo=TZ)
EVENING_SHAPE = tuple(3.0 if h == 18 else 1.0 for h in range(24))


def _feed_hour(model, start, watts, outdoor=4.0, mode=HEAT, step_s=600):
    at = start
    for _ in range(3600 // step_s):
        model.feed(at, outdoor, watts, mode, step_s)
        at += timedelta(seconds=step_s)


def _learned(days, hour, watts, base_w=1000.0):
    """Each of ``days``: three day hours at ``base_w``, then ``hour`` at ``watts``."""
    model = ClimModel()
    for day in days:
        for h in (8, 9, 10):
            _feed_hour(model, day.replace(hour=h), base_w)
        _feed_hour(model, day.replace(hour=hour), watts)
        model.feed(day.replace(hour=hour + 1), 4.0, watts, HEAT, 0)
    return model


# ---------------------------------------------------------------- the profile


def test_a_constant_is_its_own_draw():
    assert draw_w(500.0, MONDAY) == 500.0


def test_the_night_level_holds_at_night():
    profile = ClimProfile(day_w=400.0, night_w=900.0)
    assert profile.w(MONDAY.replace(hour=23)) == 900.0


def test_the_day_level_holds_by_day():
    profile = ClimProfile(day_w=400.0, night_w=900.0)
    assert profile.w(MONDAY.replace(hour=12)) == 400.0


def test_the_shape_scales_its_hour():
    profile = ClimProfile(400.0, 900.0, {WORKDAY: EVENING_SHAPE})
    assert profile.w(MONDAY.replace(hour=18)) == pytest.approx(1200.0)


def test_a_weekend_does_not_take_the_workday_shape():
    profile = ClimProfile(400.0, 900.0, {WORKDAY: EVENING_SHAPE})
    assert profile.w(SATURDAY.replace(hour=18)) == pytest.approx(400.0)


def test_saturday_is_a_weekend():
    assert day_type(SATURDAY) == WEEKEND


def test_the_draw_is_integrated_by_the_hour():
    profile = ClimProfile(400.0, 900.0, {WORKDAY: EVENING_SHAPE})
    start = MONDAY.replace(hour=17, minute=30)
    assert kwh_between(profile, start, MONDAY.replace(hour=19)) == pytest.approx(0.2 + 1.2)


def test_the_hours_of_a_day_type_are_shown():
    profile = ClimProfile(400.0, 900.0, {WORKDAY: EVENING_SHAPE})
    assert profile.hours(WORKDAY)[18] == pytest.approx(1200.0)


# ------------------------------------------------------------ learning a shape


def test_an_evening_that_draws_more_is_shaped_above_one():
    model = _learned([MONDAY + timedelta(days=d) for d in range(3)], 18, 2500.0)
    assert model.shape_of(WORKDAY)[18] > 1.5


def test_a_shape_hour_seen_twice_is_not_trusted():
    model = _learned([MONDAY + timedelta(days=d) for d in range(2)], 18, 2500.0)
    assert model.shape_of(WORKDAY)[18] == 1.0


def test_workdays_do_not_shape_the_weekend():
    model = _learned([MONDAY + timedelta(days=d) for d in range(3)], 18, 2500.0)
    assert model.shape_of(WEEKEND)[18] == 1.0


def test_a_ratio_is_capped():
    model = _learned([MONDAY + timedelta(days=d) for d in range(3)], 18, 50000.0)
    assert model.shape_of(WORKDAY)[18] <= 4.0


def test_no_shape_against_a_level_too_small_to_divide_by():
    model = _learned([MONDAY + timedelta(days=d) for d in range(3)], 18, 40.0, base_w=10.0)
    assert model.shape == {}


def test_the_shape_survives_a_restart():
    model = _learned([MONDAY + timedelta(days=d) for d in range(3)], 18, 2500.0)
    assert model_from_dict(model_as_dict(model)).shape_of(WORKDAY) == model.shape_of(WORKDAY)


def test_a_store_without_shape_still_reads():
    model = model_from_dict({"heat|2|jour": [800.0, 5]})
    assert model.expected_w(4.0, HEAT, night=False) == pytest.approx(800.0)


def test_a_shape_key_is_not_a_bin():
    model = _learned([MONDAY + timedelta(days=d) for d in range(3)], 18, 2500.0)
    assert all(not key.startswith("forme") for key in model_from_dict(model_as_dict(model)).bins)


# ---------------------------------------------------------- the model's profile


def test_no_day_level_no_profile():
    assert ClimModel().profile(4.0, HEAT, None) is None


def test_the_recent_draw_stands_in_for_an_unlearned_day():
    assert ClimModel().profile(4.0, HEAT, 700.0).day_w == pytest.approx(700.0)


def test_an_unknown_night_borrows_the_day():
    assert ClimModel().profile(4.0, HEAT, 700.0).night_w == pytest.approx(700.0)


def test_off_is_a_profile_of_nothing():
    assert ClimModel().profile(4.0, OFF, 700.0).w(MONDAY.replace(hour=12)) == 0.0


# ---------------------------------------------------------- where it is used


def _sky(pv_w=0.0):
    """No sun on Monday; Tuesday's 10:00-16:00 covers the house."""
    curve = {MONDAY + timedelta(hours=h): (2000.0 if 34 <= h < 40 else pv_w)
             for h in range(48)}
    return Sky(curve=curve, house_w=(200.0,) * 24)


def test_the_peak_need_follows_the_shape():
    flat = peak_need_kwh(_sky(), MONDAY.date(), ClimProfile(400.0, 900.0))
    shaped = peak_need_kwh(_sky(), MONDAY.date(),
                           ClimProfile(400.0, 900.0, {WORKDAY: EVENING_SHAPE}))
    assert shaped - flat == pytest.approx(0.8)


def test_the_night_need_follows_the_shape():
    profile = ClimProfile(400.0, 900.0, {WORKDAY: EVENING_SHAPE})
    need = night_need(MONDAY.replace(hour=17), _sky(), profile)
    assert need.clim_kwh == pytest.approx(night_need(MONDAY.replace(hour=17), _sky(),
                                                     ClimProfile(400.0, 900.0)).clim_kwh + 0.8)


def _ctx(clim):
    return DayHeat(usable_kwh=10.0, full=False, producing=True, sun_steady=True,
                   capacity_kwh=12.0, clim_w=clim)


def test_an_unknown_clim_does_not_last_the_peak():
    assert lasts_the_peak(_sky(), MONDAY.replace(hour=14), timedelta(hours=1),
                          _ctx(None), 2000.0) is False


def test_an_evening_clim_can_empty_the_battery():
    evening = ClimProfile(400.0, 900.0, {WORKDAY: tuple(20.0 if 17 <= h < 22 else 1.0
                                                         for h in range(24))})
    assert lasts_the_peak(_sky(), MONDAY.replace(hour=14), timedelta(hours=1),
                          _ctx(evening), 2000.0) is False


def test_the_same_battery_lasts_a_flat_clim():
    assert lasts_the_peak(_sky(), MONDAY.replace(hour=14), timedelta(hours=1),
                          _ctx(ClimProfile(400.0, 900.0)), 2000.0) is True
