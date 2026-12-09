"""The clim hour by hour: each hour of the routine, in watts per degree."""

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
    COOL,
    HEAT,
    OFF,
    ClimModel,
    degrees,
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


def routine(hour: int) -> float:
    """A day of the house: 900 W at night, 500 W by day, 2 kW in the evening."""
    if 17 <= hour < 22:
        return 2000.0
    return 500.0 if 6 <= hour < 17 else 900.0


def _learned(days: int = 21, outdoor: float = 4.0, start: datetime = MONDAY - timedelta(days=21),
             draw=routine, step_s: int = 600) -> ClimModel:
    """``days`` of the same routine, fed every ``step_s`` as the coordinator does."""
    model, at = ClimModel(), start
    for _ in range(days * 24 * 3600 // step_s):
        model.feed(at, outdoor, draw(at.hour), HEAT, step_s)
        at += timedelta(seconds=step_s)
    model.feed(at, outdoor, draw(at.hour), HEAT, 0)
    return model


def _flat(day_w: float, night_w: float) -> ClimProfile:
    hours = tuple(night_w if h >= 22 or h < 6 else day_w for h in range(24))
    return ClimProfile({WORKDAY: hours, WEEKEND: hours})


def _dark() -> Sky:
    curve = {MONDAY + timedelta(hours=h): 0.0 for h in range(72)}
    return Sky(curve=curve, house_w=(0.0,) * 24)


def _sky() -> Sky:
    """No sun on Monday; Tuesday's 10:00-16:00 covers the house."""
    curve = {MONDAY + timedelta(hours=h): (2000.0 if 34 <= h < 40 else 0.0)
             for h in range(72)}
    return Sky(curve=curve, house_w=(0.0,) * 24)


# ---------------------------------------------------------------- the profile


def test_a_constant_is_its_own_draw():
    assert draw_w(500.0, MONDAY) == 500.0


def test_an_hour_reads_its_day_type():
    profile = ClimProfile({WORKDAY: (100.0,) * 24, WEEKEND: (300.0,) * 24})
    assert profile.w(SATURDAY.replace(hour=9)) == 300.0


def test_saturday_is_a_weekend():
    assert day_type(SATURDAY) == WEEKEND


def test_the_floor_holds_the_hour_under_way():
    profile = ClimProfile({WORKDAY: (100.0,) * 24, WEEKEND: (100.0,) * 24},
                          MONDAY.replace(hour=18), 1500.0)
    assert profile.w(MONDAY.replace(hour=18, minute=40)) == 1500.0


def test_the_floor_does_not_reach_the_next_hour():
    profile = ClimProfile({WORKDAY: (100.0,) * 24, WEEKEND: (100.0,) * 24},
                          MONDAY.replace(hour=18), 1500.0)
    assert profile.w(MONDAY.replace(hour=19)) == 100.0


def test_the_draw_is_integrated_by_the_hour():
    profile = _flat(400.0, 900.0)
    start = MONDAY.replace(hour=21, minute=30)
    assert kwh_between(profile, start, MONDAY.replace(hour=23)) == pytest.approx(0.2 + 0.9)


# ------------------------------------------------------------ the gap

def test_heating_works_against_the_gap_to_20():
    assert degrees(HEAT, 4.0) == 16.0


def test_cooling_works_against_the_gap_to_22():
    assert degrees(COOL, 32.0) == 10.0


def test_a_mild_hour_counts_three_degrees():
    assert degrees(HEAT, 19.0) == 3.0


# ------------------------------------------------------------ learning a routine


def test_three_weeks_of_a_routine_give_back_its_evening():
    model = _learned()
    assert model.hour_w(HEAT, WORKDAY, 18) == pytest.approx(2000.0)


@pytest.mark.parametrize("planned_at", [6, 10, 16, 21, 23])
def test_the_peak_need_is_right_whatever_the_hour_it_is_planned(planned_at):
    # Fable's review of 0.21.0: a shape learned against a trailing level
    # planned 26 kWh at 23:00 for a true 15.5.
    model = _learned()
    now = MONDAY.replace(hour=planned_at)
    profile = model.profile(now, 4.0, HEAT, routine(planned_at))
    need = peak_need_kwh(_dark(), (MONDAY + timedelta(days=1)).date(), profile)
    assert need == pytest.approx(11 * 0.5 + 5 * 2.0, rel=0.15)


def test_the_recent_draw_is_not_counted_twice():
    model = _learned()
    profile = model.profile(MONDAY.replace(hour=18), 4.0, HEAT, 2000.0)
    assert profile.w(MONDAY.replace(hour=18)) == pytest.approx(2000.0)


def test_a_milder_day_scales_the_routine():
    now = MONDAY.replace(hour=18)
    assert _learned().profile(now, 12.0, HEAT, None).w(now) == pytest.approx(1000.0)


def test_no_extrapolation_beyond_half_the_gap_seen():
    now = MONDAY.replace(hour=18)
    assert _learned().profile(now, 19.0, HEAT, None).w(now) == pytest.approx(1000.0)


def test_today_s_cold_shifts_the_other_hours_too():
    now = MONDAY.replace(hour=14)
    assert _learned().profile(now, 0.0, HEAT, None).w(MONDAY.replace(hour=18)) == \
        pytest.approx(2000.0 * 20 / 16)


def diurnal(hour: int) -> float:
    """2 °C at night, 7 °C in the shoulders, 12 °C from 11:00 to 18:00."""
    if 11 <= hour < 18:
        return 12.0
    return 7.0 if 6 <= hour < 11 or 18 <= hour < 22 else 2.0


def _diurnal_model(draw) -> ClimModel:
    model, at = ClimModel(), MONDAY - timedelta(days=21)
    for _ in range(21 * 24 * 6):
        model.feed(at, diurnal(at.hour), draw(at.hour), HEAT, 600)
        at += timedelta(seconds=600)
    model.feed(at, diurnal(at.hour), draw(at.hour), HEAT, 0)
    return model


def _by_the_cold(hour: int) -> float:
    """A routine whose draw follows the gap to 20 °C."""
    return routine(hour) / 16 * (20.0 - diurnal(hour))


@pytest.mark.parametrize("draw", [routine, _by_the_cold], ids=["fixed", "by_the_cold"])
@pytest.mark.parametrize("planned_at", [3, 6, 14, 16, 23])
def test_a_day_colder_at_night_is_planned_alike_at_any_hour(planned_at, draw):
    # Fable's review of 0.21.1: every hour at the outdoor of the moment
    # planned +46 % at night and −32 % in the afternoon.
    model = _diurnal_model(draw)
    profile = model.profile(MONDAY.replace(hour=planned_at), diurnal(planned_at), HEAT, None)
    truth = sum(draw(h) for h in range(6, 22)) / 1000
    need = peak_need_kwh(_dark(), (MONDAY + timedelta(days=1)).date(), profile)
    assert need == pytest.approx(truth, rel=0.15)


def test_a_corrupt_gap_in_the_store_is_dropped():
    model = model_from_dict({"heure|heat|semaine|18": [100.0, 5, 0.0]})
    assert model.hours == {}


def test_two_days_are_not_a_routine():
    assert _learned(days=2).hour_w(HEAT, WORKDAY, 18) is None


def test_workdays_do_not_teach_the_weekend():
    model = _learned(days=5, start=MONDAY)
    assert model.hour_w(HEAT, WEEKEND, 18) is None


def test_an_unlearned_hour_reads_its_bin():
    model = _learned(days=5, start=MONDAY)
    profile = model.profile(MONDAY + timedelta(days=5), 4.0, HEAT, None)
    assert profile.w(SATURDAY.replace(hour=18)) == pytest.approx(
        model.expected_w(4.0, HEAT, night=False))


def test_the_routine_survives_a_restart():
    model = _learned()
    again = model_from_dict(model_as_dict(model))
    assert again.hour_w(HEAT, WORKDAY, 18) == model.hour_w(HEAT, WORKDAY, 18)


def test_an_hour_key_is_not_a_bin():
    assert all(key.startswith(("heat", "cool"))
               for key in model_from_dict(model_as_dict(_learned())).bins)


def test_a_0_21_0_shape_in_the_store_is_dropped():
    model = model_from_dict({"heat|2|jour": [800.0, 5], "forme|semaine|18": [2.0, 4]})
    assert (len(model.bins), model.hours) == (1, {})


def test_a_store_without_hours_still_reads():
    model = model_from_dict({"heat|2|jour": [800.0, 5]})
    assert model.expected_w(4.0, HEAT, night=False) == pytest.approx(800.0)


# ---------------------------------------------------------- the model's profile


def test_nothing_known_no_profile():
    assert ClimModel().profile(MONDAY, 4.0, HEAT, None) is None


def test_the_recent_draw_stands_in_for_an_unlearned_model():
    assert ClimModel().profile(MONDAY, 4.0, HEAT, 700.0).w(MONDAY.replace(hour=20)) == 700.0


def test_an_unread_outdoor_plans_a_usual_day():
    assert _learned().profile(MONDAY, None, HEAT, 700.0).w(MONDAY.replace(hour=18)) == \
        pytest.approx(2000.0)


def test_an_unread_outdoor_and_nothing_learned_falls_back_on_the_recent_draw():
    assert ClimModel().profile(MONDAY, None, HEAT, 700.0).w(MONDAY.replace(hour=18)) == 700.0


def test_off_is_a_profile_of_nothing():
    assert ClimModel().profile(MONDAY, 4.0, OFF, 700.0).w(MONDAY.replace(hour=12)) == 0.0


def test_an_unknown_mode_is_unknown():
    assert _learned().profile(MONDAY, 4.0, None, 700.0) is None


# ---------------------------------------------------------- where it is used


def test_the_night_need_follows_the_profile():
    profile = _learned().profile(MONDAY.replace(hour=17), 4.0, HEAT, None)
    need = night_need(MONDAY.replace(hour=17), _sky(), profile)
    # 17:00-22:00 at 2 kW, then 22:00-06:00 at 900 W, then 06:00-10:00 at 500 W.
    assert need.clim_kwh == pytest.approx(5 * 2.0 + 8 * 0.9 + 4 * 0.5)


def _ctx(clim):
    return DayHeat(usable_kwh=10.0, full=False, producing=True, sun_steady=True,
                   capacity_kwh=12.0, clim_w=clim)


def test_an_unknown_clim_does_not_last_the_peak():
    assert lasts_the_peak(_sky(), MONDAY.replace(hour=14), timedelta(hours=1),
                          _ctx(None), 2000.0) is False


def test_the_learned_evening_empties_the_battery():
    profile = _learned().profile(MONDAY.replace(hour=14), 4.0, HEAT, None)
    assert lasts_the_peak(_sky(), MONDAY.replace(hour=14), timedelta(hours=1),
                          _ctx(profile), 2000.0) is False


def test_a_flat_clim_of_the_same_day_level_lasts():
    assert lasts_the_peak(_sky(), MONDAY.replace(hour=14), timedelta(hours=1),
                          _ctx(_flat(500.0, 900.0)), 2000.0) is True


def test_the_night_is_known_once_its_hours_are_learned():
    assert _learned().knows_night(MONDAY.replace(hour=13), HEAT)


def test_the_night_is_not_known_before():
    assert not ClimModel().knows_night(MONDAY.replace(hour=13), HEAT)


def test_by_day_the_night_need_comes_from_the_learned_hours():
    # 08/12: the night bin at noon's outdoor never seen, the need unknown all day.
    model = _learned()
    noon = MONDAY.replace(hour=13)
    assert model.expected_w(12.0, HEAT, night=True) is None
    profile = model.profile(noon, 12.0, HEAT, None)
    assert night_need(noon, _sky(), profile) is not None
