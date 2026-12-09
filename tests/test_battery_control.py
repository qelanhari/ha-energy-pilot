"""The ESS's two levers, and the meter the router reads behind a battery."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.battery import BatterySpec, Efficiency  # noqa: E402
from logic.battery_control import (  # noqa: E402
    SETPOINT_BOUND_W,
    ChargeRate,
    SetpointConfig,
    SunWatch,
    WriteBudget,
    battery_first,
    bounded,
    held_soc,
    keep_start,
    charge_time,
    latest_start,
    needs_write,
    router_grid_w,
    slot_minutes,
    slot_wanted,
    wanted_setpoint,
)
from logic.energy_plan import AUTO, BALANCE_CHARGE, GRID_CHARGE, HOLD  # noqa: E402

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


def test_after_a_start_the_first_level_is_taken_as_it_is():
    # A restart in full sun no longer waits the on-hold relaxed.
    assert feed(SunWatch(), at(13), 0, 2000.0) is True


def test_after_a_start_a_dark_level_is_not_production():
    assert feed(SunWatch(), at(13), 0, 20.0) is False


def test_production_must_hold_before_it_counts():
    watch = SunWatch(read=True)
    assert feed(watch, at(8), 9, 200.0) is False
    assert feed(watch, at(8), 10, 200.0) is True


def test_a_passing_dip_does_not_end_the_day():
    watch = SunWatch(producing=True, read=True)
    assert feed(watch, at(13), 4, 20.0) is True


def test_dusk_ends_it_within_five_minutes():
    """06/12: 30 min under 50 W left the battery exporting at dusk."""
    watch = SunWatch(producing=True, read=True)
    assert feed(watch, at(17), 5, 80.0) is False


def test_it_stops_before_the_export_exceeds_the_panels():
    cfg = SetpointConfig()
    assert cfg.pv_off_w > abs(cfg.strict_w)


def test_a_level_between_the_thresholds_changes_nothing():
    watch = SunWatch(read=True)
    assert feed(watch, at(8), 120, 120.0) is False
    watch = SunWatch(producing=True, read=True)
    assert feed(watch, at(8), 120, 120.0) is True


def test_a_flicker_restarts_the_clock():
    watch = SunWatch(read=True)
    feed(watch, at(8), 8, 200.0)
    feed(watch, at(8, 9), 1, 20.0)
    assert feed(watch, at(8, 11), 8, 200.0) is False


def test_an_unread_meter_leaves_things_as_they_are():
    watch = SunWatch(producing=True, read=True)
    assert feed(watch, at(13), 60, None) is True


# --------------------------------------------------------- the write budget


STRICT, RELAXED = CFG.strict_w, CFG.relaxed_w


def test_two_writes_are_kept_apart():
    budget = WriteBudget()
    assert budget.allows(at(8), CFG, STRICT)
    budget.spend(at(8))
    assert not budget.allows(at(8, 4), CFG, RELAXED)
    assert budget.allows(at(8, 5), CFG, RELAXED)


def spend_all_but(budget: WriteBudget, now: datetime, keep: int) -> datetime:
    for _ in range(CFG.max_writes_per_day - keep):
        budget.spend(now)
        now += CFG.dwell
    return now


def test_the_last_write_is_kept_for_the_night():
    budget = WriteBudget()
    now = spend_all_but(budget, at(8), keep=1)
    assert not budget.allows(now, CFG, STRICT)
    assert budget.allows(now, CFG, RELAXED)


def test_a_day_has_a_quota():
    budget = WriteBudget()
    now = spend_all_but(budget, at(8), keep=0)
    assert not budget.allows(now, CFG, RELAXED)
    assert budget.allows(now.replace(hour=0) + timedelta(days=1), CFG, STRICT)


def test_the_quota_is_six():
    assert CFG.max_writes_per_day == 6


def test_the_budget_survives_a_restart():
    budget = WriteBudget()
    spend_all_but(budget, at(8), keep=1)
    again = WriteBudget.from_dict(budget.as_dict())
    assert again == budget


def test_an_unreadable_budget_starts_afresh():
    assert WriteBudget.from_dict({"count": "x"}) == WriteBudget()


@pytest.mark.parametrize("actual, write", [(None, False), (-50.0, False), (30.0, True)])
def test_only_a_read_and_different_setpoint_is_written(actual, write):
    assert needs_write(-50.0, actual) is write


# ----------------------------------------------------------- the charge slot

SPEC = BatterySpec(capacity_kwh=16.0, floor_pct=20.0, ceiling_pct=95.0)
EFF = Efficiency(charge=0.94, discharge=0.92)


def test_a_charge_takes_its_energy_at_a_cautious_power_plus_margins():
    # 30 → 90 %: 9.6 kWh DC, 10.21 AC, 3.40 h at 3 kW, × 1.15, + 15 min.
    expected = timedelta(hours=9.6 / 0.94 / 3 * 1.15, minutes=15)
    assert charge_time(30, 90, SPEC, EFF).total_seconds() == pytest.approx(
        expected.total_seconds())


def test_the_top_of_the_charge_is_counted_slower():
    # 95 → 100 %: 0.85 kWh AC at 1 kW, against 0.28 h at 3 kW.
    top = charge_time(95, 100, SPEC, EFF).total_seconds()
    assert top == pytest.approx(0.8 / 0.94 * 1.15 * 3600 + 900)
    assert charge_time(30, 100, SPEC, EFF).total_seconds() == pytest.approx(
        charge_time(30, 95, SPEC, EFF).total_seconds() + top - 900)


def test_nothing_to_charge_takes_no_time():
    assert charge_time(90, 90, SPEC, EFF) == timedelta()


def test_a_lower_charge_limit_starts_earlier():
    assert (charge_time(30, 90, SPEC, EFF, ChargeRate(bulk_w=1500))
            > charge_time(30, 90, SPEC, EFF))


def test_the_charge_starts_as_late_as_ends_at_0555():
    start = latest_start(at(22, 30), 60, 90, SPEC, EFF)
    assert start + charge_time(60, 90, SPEC, EFF) == at(5, 55) + timedelta(days=1)


def test_after_midnight_the_end_is_this_morning():
    assert latest_start(at(1), 60, 90, SPEC, EFF) == at(5, 55) - charge_time(60, 90, SPEC, EFF)


def test_a_long_charge_never_starts_before_off_peak():
    slow = ChargeRate(bulk_w=500)
    assert latest_start(at(23), 20, 100, SPEC, EFF, slow) == at(22)


def test_a_falling_soc_brings_the_start_forward():
    assert latest_start(at(23), 40, 90, SPEC, EFF) < latest_start(at(23), 60, 90, SPEC, EFF)


@pytest.mark.parametrize("mode", [GRID_CHARGE, BALANCE_CHARGE])
def test_the_slot_is_armed_when_its_start_has_come(mode):
    assert slot_wanted(at(2), mode, False, at(1, 45)) is True


def test_not_before_its_start():
    assert slot_wanted(at(23), GRID_CHARGE, False, at(1, 45) + timedelta(days=1)) is False


def test_not_by_day_even_with_a_start_in_the_past():
    assert slot_wanted(at(15), GRID_CHARGE, False, at(2)) is False


def test_an_autonomous_night_leaves_it_off():
    assert slot_wanted(at(23), AUTO, False, None) is False


def test_once_charged_the_slot_holds_until_the_peak():
    # The plan says "enough" at 04:00: disarming would spend the charge off-peak.
    assert slot_wanted(at(4), AUTO, True, None) is True
    assert slot_wanted(at(5, 57), AUTO, True, None) is True


def test_it_is_disarmed_by_day_whoever_armed_it():
    assert slot_wanted(at(6), GRID_CHARGE, True, at(2)) is False


def test_an_unread_slot_is_left_alone():
    assert slot_wanted(at(23), GRID_CHARGE, None, at(22)) is None


def test_the_slot_runs_from_this_minute_to_0555():
    assert slot_minutes(at(1, 45).replace(second=20)) == 250.0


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


def test_full_charge_keeps_an_hour_to_balance() -> None:
    from logic.battery_control import BALANCE_HOLD
    assert latest_start(at(1), 60, 100, SPEC, EFF) == \
        at(5, 55) - BALANCE_HOLD - charge_time(60, 100, SPEC, EFF)



def test_below_its_target_the_battery_is_held_from_off_peak() -> None:
    # A kWh given to the house first would be bought back, minus the round trip.
    from logic.battery_control import hold_start
    assert hold_start(at(18), 80, 100) == at(22)


def test_after_midnight_the_hold_began_yesterday() -> None:
    from logic.battery_control import hold_start
    assert hold_start(at(1), 80, 100) == at(22) - timedelta(days=1)


def test_at_its_target_nothing_is_held() -> None:
    from logic.battery_control import hold_start
    assert hold_start(at(23), 90, 90) is None


def test_before_the_charge_the_slot_holds_the_soc_it_has() -> None:
    from logic.battery_control import slot_soc
    assert slot_soc(at(23), 77.6, 100, at(2) + timedelta(days=1)) == 77.0


def test_once_the_charge_must_begin_the_slot_aims_at_the_target() -> None:
    from logic.battery_control import slot_soc
    assert slot_soc(at(2), 70.2, 100, at(2)) == 100


# ------------------------------------------------------------- the hold

NIGHT = datetime(2026, 12, 2, 23, 0, tzinfo=timezone(timedelta(hours=1)))


def test_a_battery_above_its_hold_is_left_to_the_night():
    assert keep_start(NIGHT, 70.0, 50.0) is None


@pytest.mark.parametrize("soc", [50.0, 40.0])
def test_down_to_its_hold_it_is_held_from_2200(soc):
    assert keep_start(NIGHT, soc, 50.0) == NIGHT.replace(hour=22)


def test_after_midnight_the_keep_began_yesterday():
    assert keep_start(NIGHT + timedelta(hours=3), 40.0, 50.0) == NIGHT.replace(hour=22)


@pytest.mark.parametrize(("soc", "held"), [(44.6, 44.0), (45.0, 45.0), (47.9, 45.0)])
def test_the_hold_is_the_soc_it_has_never_above_the_target(soc, held):
    assert held_soc(soc, 45.0) == held


def test_a_hold_arms_the_slot_at_night():
    assert slot_wanted(NIGHT, HOLD, False, NIGHT.replace(hour=22)) is True


def test_a_hold_never_arms_it_by_day():
    assert slot_wanted(NIGHT.replace(hour=12), HOLD, False, NIGHT.replace(hour=11)) is False
