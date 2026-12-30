"""The pool with a battery: the day's need, on the sun, then on what the
battery can spare — and no more."""

import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.day_heat import DayHeat  # noqa: E402
from logic.loads import pool as pool_load  # noqa: E402
from logic.pool_need import (  # noqa: E402
    BATTERY,
    HOLIDAY,
    OFF_PEAK,
    SOLAR,
    Context,
    decide,
    mean_draw_w,
    owed_min,
)
from logic.solar_curve import POOL_BASELINE_W, Sky  # noqa: E402

TZ = timezone(timedelta(hours=1))
DAY = datetime(2026, 12, 6, tzinfo=TZ)
HOUSE_W = 340.0
THR = pool_load.Thresholds()


def at(hour: int, minute: int = 0) -> datetime:
    return DAY.replace(hour=hour, minute=minute)


def sky(surplus_w: float = 0.0, hours=range(10, 16)) -> Sky:
    """A winter day netting ``surplus_w`` over the house on ``hours``."""
    curve = {at(h): HOUSE_W + POOL_BASELINE_W + surplus_w for h in hours}
    return Sky(curve=curve, house_w=tuple([HOUSE_W] * 24))


def pool(*, grid_w: float = 0.0, speed: int = 0, filtered: float = 0.0,
         stirred: float = 0.0, **kw) -> pool_load.Inputs:
    """Noon on a Bleu winter day, cold water, pump stopped, nothing run yet."""
    base = pool_load.Inputs(
        now=at(12), daylight=True, grid_w=grid_w, pump_speed=speed, water_temp_c=12.0,
        air_temp_c=8.0, mode="auto", v3_started_at=None, v3_last_ended_at=None,
        tempo_color="Bleu", is_hc=False, season="hiver", filtered_today_min=filtered,
        stirred_today_min=stirred)
    return replace(base, **kw)


def battery(usable_kwh: float | None = 8.0, **kw) -> DayHeat:
    return DayHeat(usable_kwh=usable_kwh, full=False, producing=True, sun_steady=True,
                   capacity_kwh=14.0, **kw)


def driven(usable_kwh: float | None = 8.0, **kw) -> Context:
    """A driven battery that still stores, a flat sky, a tank that asks nothing."""
    return replace(Context(full=False, heat=battery(usable_kwh), sky=sky()), **kw)


def run(i: pool_load.Inputs, ctx: Context | None = None):
    return decide(i, THR, pool_load.decide(i, THR), ctx)


# ------------------------------------------------------------ the account


def test_the_day_owes_two_hours_of_which_half_an_hour_stirred():
    assert owed_min(pool(), THR) == 120.0
    assert owed_min(pool(filtered=100.0, stirred=30.0), THR) == 20.0


def test_a_day_filtered_at_v1_still_owes_its_stir():
    assert owed_min(pool(filtered=130.0), THR) == 30.0


def test_the_owed_run_is_priced_with_v2_for_the_stir_only():
    # 30 min at 680 W, 90 at 200 W.
    assert mean_draw_w(pool(), THR) == pytest.approx((30 * 680 + 90 * 200) / 120)
    assert mean_draw_w(pool(filtered=60.0, stirred=30.0), THR) == pytest.approx(200.0)


def test_the_status_reports_needed_and_done():
    _, status = run(pool(filtered=45.0, stirred=10.0), driven())
    assert (status.needed_min, status.done_min) == (120.0, 45.0)
    assert (status.stir_needed_min, status.stir_done_min) == (30.0, 10.0)


# ------------------------------------------------------ without a battery


def test_without_a_battery_the_brain_decides_alone():
    i = pool(grid_w=-900.0, filtered=300.0, stirred=30.0)
    decision, status = run(i)
    assert decision == pool_load.decide(i, THR)
    assert status.source == SOLAR


def test_summer_is_left_to_the_brain_and_has_no_daily_target():
    i = pool(water_temp_c=26.0, season="ete", speed=1)
    decision, status = run(i, driven())
    assert decision == pool_load.decide(i, THR)
    assert status.needed_min is None


def test_a_speed_set_by_hand_is_not_touched():
    i = pool(mode="v2", filtered=300.0, stirred=30.0)
    assert run(i, driven())[0].target_speed == 2


# ---------------------------------------------------------- need covered


def test_once_the_need_is_covered_the_surplus_goes_to_the_battery():
    i = pool(grid_w=-900.0, speed=1, filtered=120.0, stirred=30.0)
    decision, status = run(i, driven())
    assert decision.target_speed == 0
    assert "besoin du jour couvert" in decision.reason
    assert status.source is None


def test_a_full_battery_leaves_the_surplus_to_the_pump():
    i = pool(grid_w=-900.0, speed=1, filtered=120.0, stirred=30.0)
    decision, status = run(i, replace(driven(), full=True))
    assert decision.target_speed == 1
    assert status.source == SOLAR


def test_a_battery_only_read_still_holds_the_pump_to_its_need():
    i = pool(grid_w=-900.0, speed=1, filtered=120.0, stirred=30.0)
    assert run(i, Context(full=False))[0].target_speed == 0


# ------------------------------------------------------------- on the sun


def test_the_stir_runs_at_v2_even_when_the_sun_would_pay_for_v3():
    decision, status = run(pool(grid_w=-1500.0), driven())
    assert decision.target_speed == 2
    assert decision.enter_v3 is False
    assert status.source == SOLAR


def test_a_full_battery_lets_the_stir_reach_v3():
    assert run(pool(grid_w=-1500.0), replace(driven(), full=True))[0].target_speed == 3


def test_after_the_stir_the_rest_is_filtered_at_v1():
    decision, status = run(pool(grid_w=-1500.0, speed=2, filtered=30.0, stirred=30.0), driven())
    assert decision.target_speed == 1
    assert status.source == SOLAR


def test_leaving_v3_for_the_need_is_flagged_so_it_is_not_delayed():
    decision, _ = run(pool(grid_w=-1500.0, speed=3, filtered=120.0, stirred=30.0,
                           v3_started_at=at(11, 55)), driven())
    assert (decision.target_speed, decision.leave_v3) == (0, True)


# --------------------------------------------------------- on the battery


def test_without_surplus_the_battery_runs_the_stir_if_it_can_spare_it():
    decision, status = run(pool(grid_w=50.0), driven())
    assert decision.target_speed == 2
    assert "soleil + batterie" in decision.reason
    assert status.source == BATTERY


def test_then_the_filtration_at_v1():
    decision, status = run(pool(grid_w=50.0, filtered=30.0, stirred=30.0), driven())
    assert (decision.target_speed, status.source) == (1, BATTERY)


def test_the_sun_pays_v1_and_the_battery_lifts_it_to_v2_for_the_stir():
    decision, status = run(pool(grid_w=-450.0), driven())
    assert (decision.target_speed, status.source) == (2, BATTERY)


def test_a_battery_that_would_not_last_until_22h_keeps_its_energy():
    # From 16:00, 6 h of a 500 W deficit with the margin: 3.3 kWh, pump aside.
    decision, status = run(pool(grid_w=50.0), driven(3.0))
    assert decision.target_speed == 0
    assert "jusqu'à 22:00" in status.waiting
    assert "batterie :" in decision.reason


def test_the_tank_s_due_is_set_aside_first():
    spare = driven(4.0)
    assert run(pool(grid_w=50.0), spare)[0].target_speed == 2
    decision, status = run(pool(grid_w=50.0), replace(spare, heater_kwh=2.3))
    assert decision.target_speed == 0
    assert "chauffe-eau (2.3 kWh)" in status.waiting


def test_filtered_with_the_stir_waiting_v1_does_not_eat_the_battery_charge():
    # 15/12: 130 min filtered, 23 of 30 stirred, the heater heating: v1 all day.
    i = pool(grid_w=-450.0, filtered=130.0, stirred=23.0)
    decision, status = run(i, driven(heater_busy=True))
    assert (decision.target_speed, status.source) == (0, None)
    assert "chauffe-eau chauffe" in status.waiting


def test_filtered_with_the_stir_waiting_a_full_battery_leaves_v1_running():
    i = pool(grid_w=-450.0, filtered=130.0, stirred=23.0)
    decision, _ = run(i, driven(heater_busy=True, full=True))
    assert decision.target_speed >= 1


def test_an_unread_tank_spares_nothing():
    _, status = run(pool(grid_w=50.0), driven(heater_kwh=None))
    assert "illisible" in status.waiting


@pytest.mark.parametrize(("change", "word"), [
    ({"heater_busy": True}, "chauffe-eau chauffe"),
    ({"machine_busy": True}, "machine"),
    ({"heat": None}, "non pilotée"),
    ({"sky": None}, "illisible"),
])
def test_the_battery_does_not_run_the_pump_when(change, word):
    decision, status = run(pool(grid_w=50.0), replace(driven(), **change))
    assert decision.target_speed == 0
    assert word in status.waiting


def test_on_holiday_a_driven_battery_is_not_called_undriven():
    decision, status = run(pool(grid_w=50.0), replace(driven(), heat=None, away=True))
    assert decision.target_speed == 0
    assert status.waiting == HOLIDAY
    assert "vacances" in decision.reason and "non pilotée" not in decision.reason


def test_on_holiday_the_filtration_done_the_stir_waits_under_the_same_name():
    i = pool(grid_w=-45.0, filtered=130.0, stirred=10.0)
    decision, status = run(i, replace(driven(), heat=None, away=True))
    assert (decision.target_speed, status.waiting) == (0, HOLIDAY)
    assert "vacances" in decision.reason


@pytest.mark.parametrize("colour", ["Rouge", None])
def test_never_on_a_rouge_or_unread_day(colour):
    decision, status = run(pool(grid_w=50.0, tempo_color=colour), driven())
    assert decision.target_speed == 0
    assert "Rouge" in status.waiting


def test_not_at_night_the_off_peak_top_up_is_the_fallback():
    decision, status = run(pool(grid_w=50.0, daylight=False, now=at(19)), driven())
    assert decision.target_speed == 0
    assert "heures creuses" in status.waiting


def test_the_off_peak_top_up_is_unchanged_and_named():
    i = pool(grid_w=300.0, daylight=False, is_hc=True,
             now=at(4, 30) + timedelta(days=1))
    decision, status = run(i, driven())
    assert decision == pool_load.decide(i, THR)
    assert (decision.target_speed, status.source) == (2, OFF_PEAK)
