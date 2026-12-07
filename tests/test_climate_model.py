"""The clim's draw, learned by outdoor temperature."""

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.climate_model import (  # noqa: E402
    COOL,
    HEAT,
    OFF,
    RECENT_TAU_S,
    ClimModel,
    clim_floor,
    mode_of,
    model_as_dict,
    model_from_dict,
    smooth,
)

NIGHT = datetime(2026, 12, 2, 23, 0)


def _hours(model, start, n, *, watts=1000.0, outdoor=4.0, mode=HEAT, step_s=600):
    """Feed ``n`` whole hours, then roll into the next."""
    at = start
    for _ in range(n * 3600 // step_s):
        model.feed(at, outdoor, watts, mode, step_s)
        at += timedelta(seconds=step_s)
    model.feed(at, outdoor, watts, mode, 0)
    return model


def test_three_hours_make_a_bin():
    model = _hours(ClimModel(), NIGHT, 3)
    assert model.expected_w(4.5, HEAT, night=True) == pytest.approx(1000.0)


def test_two_hours_are_not_enough():
    model = _hours(ClimModel(), NIGHT, 2)
    assert model.expected_w(4.5, HEAT, night=True) is None


def test_the_day_is_learned_apart_from_the_night():
    model = _hours(ClimModel(), NIGHT, 3)
    assert model.expected_w(4.5, HEAT, night=False) is None


def test_cooling_is_learned_apart_from_heating():
    model = _hours(ClimModel(), NIGHT, 3)
    assert model.expected_w(4.5, COOL, night=True) is None


def test_a_neighbouring_bin_stands_in():
    model = _hours(ClimModel(), NIGHT, 3)
    assert model.expected_w(1.0, HEAT, night=True) == pytest.approx(1000.0)


def test_too_far_a_bin_does_not():
    model = _hours(ClimModel(), NIGHT, 3)
    assert model.expected_w(12.0, HEAT, night=True) is None


def test_off_draws_nothing_known():
    assert ClimModel().expected_w(None, OFF, night=True) == 0.0


def test_an_unread_temperature_is_unknown():
    model = _hours(ClimModel(), NIGHT, 3)
    assert model.expected_w(None, HEAT, night=True) is None


def test_a_half_watched_hour_teaches_nothing():
    model = ClimModel()
    model.feed(NIGHT, 4.0, 1000.0, HEAT, 1200)
    model.feed(NIGHT + timedelta(hours=1), 4.0, 1000.0, HEAT, 0)
    assert model.bins == {}


def test_unread_readings_teach_nothing():
    model = _hours(ClimModel(), NIGHT, 3, watts=None)
    assert model.bins == {}


def test_off_hours_teach_nothing():
    model = _hours(ClimModel(), NIGHT, 3, mode=OFF)
    assert model.bins == {}


def test_later_hours_move_the_bin():
    model = _hours(ClimModel(), NIGHT, 3)
    _hours(model, NIGHT + timedelta(hours=3), 1, watts=2000.0)
    assert model.expected_w(4.5, HEAT, night=True) == pytest.approx(1200.0)


@pytest.mark.parametrize("state, mode", [
    ("heat", HEAT), ("cool", COOL), ("off", OFF), ("auto", None), (None, None)])
def test_modes(state, mode):
    assert mode_of(state) == mode


def test_the_model_survives_a_restart():
    model = _hours(ClimModel(), NIGHT, 3)
    assert model_from_dict(model_as_dict(model)).bins == model.bins


def test_an_unreadable_model_starts_afresh():
    assert model_from_dict({"heat|2|nuit": ["x"]}).bins == {}


# ------------------------------------------------------------ the day floor


def test_an_unlearned_model_is_not_a_clim_that_draws_nothing():
    # 07/12: the model lost on a reload read 0 W while the clim drew 1 kW.
    assert clim_floor(None, HEAT, 1000.0) == 1000.0


def test_the_measured_draw_is_a_floor_under_the_model():
    assert clim_floor(200.0, HEAT, 1000.0) == 1000.0


def test_the_model_stands_above_a_quiet_moment():
    assert clim_floor(1000.0, HEAT, 150.0) == 1000.0


def test_a_clim_switched_off_plans_on_the_model():
    assert clim_floor(0.0, OFF, 1000.0) == 0.0


def test_nothing_known_stays_unknown():
    assert clim_floor(None, HEAT, None) is None


def test_the_smoothing_starts_on_the_first_reading():
    assert smooth(None, 900.0, 0.0, RECENT_TAU_S) == 900.0


def test_the_smoothing_moves_by_the_elapsed_share():
    assert smooth(1000.0, 0.0, RECENT_TAU_S / 10, RECENT_TAU_S) == 900.0


def test_an_unread_reading_keeps_the_mean():
    assert smooth(800.0, None, 60.0, RECENT_TAU_S) == 800.0
