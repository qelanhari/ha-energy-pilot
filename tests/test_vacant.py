"""The empty house's night: its sleeping draw, the clim only where warmed."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.battery import BatterySpec, Efficiency  # noqa: E402
from logic.clim_profile import ClimProfile  # noqa: E402
from logic.climate_plan import Step, Want, ZonePlan  # noqa: E402
from logic.energy_plan import AUTO, GRID_CHARGE, HOLD, PlanInputs, plan  # noqa: E402
from logic.solar_curve import Sky  # noqa: E402
from logic.vacant import feed_idle, vacant_clim, vacant_house_w, vacant_sky, warmed_hours  # noqa: E402

TZ = timezone(timedelta(hours=1))
NOW = datetime(2026, 12, 28, 22, 3, tzinfo=TZ)
# Learned on 28 Dec 2026, house occupied; empty, the meter read 160-190 W.
LEARNED = (247, 115, 125, 126, 179, 131, 165, 264, 272, 494, 339, 265,
           440, 685, 420, 391, 299, 553, 858, 696, 557, 393, 276, 392)
SPEC = BatterySpec(capacity_kwh=16.08, floor_pct=20.0, ceiling_pct=95.0)
EFF = Efficiency(charge=0.78, discharge=0.93)


def _at(hour: int, day: int = 29) -> datetime:
    return datetime(2026, 12, day, hour, tzinfo=TZ)


def _zone(*steps: tuple[datetime, float | None]) -> ZonePlan:
    return ZonePlan(tuple(Step(at, Want(target, "")) for at, target in steps))


CLEANING = _zone((NOW, 12.0), (_at(9), 18.0), (_at(12), 12.0))


def _order(**kw):
    sky = vacant_sky(Sky(curve={_at(h): 0.0 for h in range(24)}, house_w=LEARNED))
    base = dict(now=NOW, soc_pct=26.0, healthy=True, today="Bleu", tomorrow="Rouge",
                clim_day_w=0.0, sky=sky, away=True)
    return plan(PlanInputs(**{**base, **kw}), SPEC, EFF)


def test_the_empty_house_draws_what_the_meter_read():
    assert 160 <= max(vacant_house_w(LEARNED)) <= 190


def test_an_hour_already_below_is_kept():
    assert vacant_house_w(LEARNED)[1] == 115


def test_no_forecast_stays_unknown():
    assert vacant_sky(None) is None


def test_only_the_cleaning_is_warmed():
    assert warmed_hours([(CLEANING, 12.0), (_zone((NOW, 12.0)), 12.0)]) == {_at(9), _at(10), _at(11)}


def test_a_rise_within_the_hour_counts_the_hour():
    zone = _zone((NOW, 12.0), (_at(8) + timedelta(minutes=45), 18.0), (_at(9), 12.0))
    assert warmed_hours([(zone, 12.0)]) == {_at(8)}


def test_a_room_left_off_is_not_warmed():
    assert warmed_hours([(_zone((NOW, None)), 12.0)]) == frozenset()


def test_a_room_at_its_own_holiday_setpoint_is_not_warmed():
    assert warmed_hours([(_zone((NOW, 18.0)), 18.0), (_zone((NOW, 16.0)), 16.0)]) == frozenset()


def test_the_clim_follows_the_routine_only_where_warmed():
    draw = vacant_clim(ClimProfile.flat(900.0), frozenset({_at(9)}), 6.0)
    assert (draw.w(_at(9)), draw.w(_at(13))) == (900.0, 6.0)


@pytest.mark.parametrize("draw", [None, 0.0])
def test_no_profile_is_left_alone(draw):
    assert vacant_clim(draw, frozenset(), 5.0) is draw


def test_the_eve_of_rouge_charges_only_the_need():
    # 16 h at 188 W at most: 2.98 kWh; 50 W exported: 0.8; one step: 0.75.
    order = _order(export_w=50.0)
    assert (order.mode, order.soc_pct) == (GRID_CHARGE, 55.0)


@pytest.mark.parametrize("house_w", range(120, 260, 5))
def test_a_sunless_rouge_never_reaches_the_floor(house_w):
    sky = Sky(curve={_at(h): 0.0 for h in range(24)}, house_w=(float(house_w),) * 24)
    order = _order(sky=sky, export_w=50.0)
    usable = (order.soc_pct - SPEC.floor_pct) / 100 * SPEC.capacity_kwh * EFF.discharge
    assert usable >= 16 * (house_w + 50) / 1000


def test_enough_for_rouge_is_all_kept():
    order = _order(soc_pct=63.0)
    assert (order.mode, order.soc_pct) == (HOLD, 65.0)


def test_a_cycling_frost_guard_barely_moves_the_mean():
    idle, seen = 200.0, []
    for minute in range(6 * 60):
        at = NOW + timedelta(minutes=minute)
        idle = feed_idle(idle, at, 1200.0 if minute % 60 < 10 else 0.0, 60.0,
                         away=True, warmed=frozenset())
        seen.append(idle)
    assert 170 < min(seen) and max(seen) < 240


def test_a_warmed_hour_does_not_teach_the_idle_draw():
    assert feed_idle(5.0, _at(9), 2000.0, 60.0, away=True, warmed=frozenset({_at(9)})) == 5.0


def test_a_visit_does_not_wipe_the_idle_draw():
    assert feed_idle(200.0, NOW, 1500.0, 120.0, away=False, warmed=frozenset()) > 195


def test_nothing_needed_nothing_kept_for_rouge():
    sunny = Sky(curve={_at(h): 5000.0 for h in range(24)}, house_w=LEARNED)
    assert _order(sky=sunny).mode == AUTO


def test_the_eve_of_bleu_holds_what_the_battery_has():
    assert _order(tomorrow="Bleu").mode == HOLD


def test_without_a_forecast_the_eve_of_rouge_still_fills():
    assert _order(sky=None).soc_pct == 100.0
