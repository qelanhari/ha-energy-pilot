"""The ESS's two levers, and the meter the router reads behind a battery."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.battery_control import (  # noqa: E402
    SETPOINT_BOUND_W,
    SetpointConfig,
    SunWatch,
    WriteBudget,
    battery_first,
    bounded,
    needs_write,
    router_grid_w,
    slot_wanted,
    wanted_setpoint,
)
from logic.energy_plan import AUTO, BALANCE_CHARGE, GRID_CHARGE  # noqa: E402

TZ = timezone(timedelta(hours=1))
CFG = SetpointConfig()


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 7, hour, minute, tzinfo=TZ)


def setpoint(hour: int = 13, **kw) -> float:
    base = dict(healthy=True, producing=False, colour="Bleu", is_hc=None)
    base.update(kw)
    return wanted_setpoint(at(hour), **base).watts


# ------------------------------------------------------------- the setpoint


def test_while_the_panels_produce_nothing_is_drawn():
    assert setpoint(producing=True) == CFG.strict_w


def test_rouge_peak_hours_draw_nothing_sun_or_not():
    assert setpoint(hour=19, colour="Rouge") == CFG.strict_w


def test_rouge_off_peak_is_relaxed():
    assert setpoint(hour=23, colour="Rouge") == CFG.relaxed_w


def test_a_bleu_evening_is_relaxed_so_the_battery_is_not_exported():
    assert setpoint(hour=19) == CFG.relaxed_w


def test_an_unread_colour_is_taken_for_rouge_on_peak_hours():
    assert setpoint(hour=19, colour=None) == CFG.strict_w


def test_the_tariff_sensor_outranks_the_clock():
    assert setpoint(hour=19, colour="Rouge", is_hc=True) == CFG.relaxed_w


def test_a_battery_in_alarm_is_left_relaxed():
    assert setpoint(producing=True, colour="Rouge", healthy=False) == CFG.relaxed_w


def test_a_day_heat_on_the_battery_draws_nothing_even_under_a_cloud():
    assert setpoint(heating=True) == CFG.strict_w


def test_a_night_heat_is_not_a_reason():
    assert setpoint(hour=1, heating=True) == CFG.relaxed_w


@pytest.mark.parametrize("asked, written", [(-5000, -SETPOINT_BOUND_W), (5000, SETPOINT_BOUND_W),
                                            (-54, -50), (33, 30)])
def test_a_setpoint_is_bounded_and_in_tens(asked, written):
    assert bounded(asked) == written


def test_a_configured_export_is_never_written_beyond_the_bound():
    cfg = SetpointConfig(strict_w=-3000)
    assert wanted_setpoint(at(13), healthy=True, producing=True, colour="Bleu",
                           is_hc=None, cfg=cfg).watts == -SETPOINT_BOUND_W


# --------------------------------------------------- the panels "producing"


def feed(watch: SunWatch, start: datetime, minutes: int, pv_w: float | None) -> bool:
    for step in range(minutes * 2 + 1):
        watch.feed(start + timedelta(seconds=30 * step), pv_w, CFG)
    return watch.producing


def test_production_must_hold_before_it_counts():
    watch = SunWatch()
    assert feed(watch, at(8), 9, 150.0) is False
    assert feed(watch, at(8), 10, 150.0) is True


def test_a_cloud_does_not_end_the_day():
    watch = SunWatch(producing=True)
    assert feed(watch, at(13), 20, 20.0) is True


def test_dusk_ends_it_after_half_an_hour():
    watch = SunWatch(producing=True)
    assert feed(watch, at(17), 30, 20.0) is False


def test_a_level_between_the_thresholds_changes_nothing():
    watch = SunWatch()
    assert feed(watch, at(8), 120, 80.0) is False
    watch = SunWatch(producing=True)
    assert feed(watch, at(8), 120, 80.0) is True


def test_a_flicker_restarts_the_clock():
    watch = SunWatch()
    feed(watch, at(8), 8, 150.0)
    feed(watch, at(8, 9), 1, 20.0)
    assert feed(watch, at(8, 11), 8, 150.0) is False


def test_an_unread_meter_leaves_things_as_they_are():
    watch = SunWatch(producing=True)
    assert feed(watch, at(13), 60, None) is True


# --------------------------------------------------------- the write budget


def test_two_writes_are_kept_apart():
    budget = WriteBudget()
    assert budget.allows(at(8), CFG)
    budget.spend(at(8))
    assert not budget.allows(at(8, 29), CFG)
    assert budget.allows(at(8, 30), CFG)


def test_a_day_has_a_quota():
    budget, now = WriteBudget(), at(0)
    for _ in range(CFG.max_writes_per_day):
        assert budget.allows(now, CFG)
        budget.spend(now)
        now += CFG.dwell
    assert not budget.allows(now, CFG)
    assert budget.allows(now.replace(hour=0) + timedelta(days=1), CFG)


@pytest.mark.parametrize("actual, write", [(None, False), (-50.0, False), (30.0, True)])
def test_only_a_read_and_different_setpoint_is_written(actual, write):
    assert needs_write(-50.0, actual) is write


# ----------------------------------------------------------- the charge slot


@pytest.mark.parametrize("mode", [GRID_CHARGE, BALANCE_CHARGE])
def test_the_slot_is_armed_the_evening_the_plan_asks(mode):
    assert slot_wanted(at(21, 5), mode, False) is True


def test_not_before_the_evening():
    assert slot_wanted(at(15), GRID_CHARGE, False) is False


def test_an_autonomous_night_leaves_it_off():
    assert slot_wanted(at(23), AUTO, False) is False


def test_once_charged_the_slot_holds_until_the_peak():
    # The plan says "enough" at 02:00: disarming would spend the charge off-peak.
    assert slot_wanted(at(2), AUTO, True) is True


def test_it_is_disarmed_by_day_whoever_armed_it():
    assert slot_wanted(at(6), GRID_CHARGE, True) is False


def test_an_unread_slot_is_left_alone():
    assert slot_wanted(at(23), GRID_CHARGE, None) is None


# ------------------------------------------------- the meter behind a battery


def test_loads_first_the_stored_surplus_is_surplus():
    assert router_grid_w(-50.0, 800.0, first=False) == -850.0


def test_a_discharge_is_a_draw():
    assert router_grid_w(-50.0, -1000.0, first=False) == 950.0


def test_battery_first_its_charge_stays_hidden():
    assert router_grid_w(-50.0, 800.0, first=True) == -50.0


def test_battery_first_a_discharge_is_still_a_draw():
    assert router_grid_w(-50.0, -1000.0, first=True) == 950.0


def test_battery_first_a_full_battery_lets_the_export_show():
    assert router_grid_w(-900.0, 0.0, first=True) == -900.0


def test_an_unread_battery_leaves_the_meter_as_it_is():
    assert router_grid_w(-50.0, None, first=False) == -50.0


def test_the_battery_comes_first_only_on_known_rouge_peak_hours():
    assert battery_first(at(13), "Rouge", None) is True
    assert battery_first(at(23), "Rouge", None) is False
    assert battery_first(at(13), "Bleu", None) is False
    assert battery_first(at(13), None, None) is False
