"""Tonight's battery plan: charge off-peak only where the prices say so."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.battery import BatterySpec, Efficiency  # noqa: E402
from logic.energy_plan import (  # noqa: E402
    AUTO,
    GRID_CHARGE,
    PlanInputs,
    gain_per_kwh,
    peak_need_kwh,
    plan,
    target_soc,
)
from logic.solar_curve import Sky  # noqa: E402

TZ = timezone(timedelta(hours=1))
SPEC = BatterySpec(capacity_kwh=16.0, floor_pct=20.0, ceiling_pct=95.0)
EFF = Efficiency(charge=0.93, discharge=0.925)
HOUSE = tuple([250.0] * 24)
EVE = datetime(2026, 12, 2, 23, 0, tzinfo=TZ)


def _sky(pv_w: float = 0.0) -> Sky:
    curve = {datetime(2026, 12, 3, h, tzinfo=TZ): pv_w for h in range(24)}
    return Sky(curve=curve, house_w=HOUSE)


def _inputs(**kw) -> PlanInputs:
    base = dict(now=EVE, soc_pct=30.0, healthy=True, today="Bleu",
                tomorrow="Rouge", clim_day_w=0.0, sky=_sky())
    base.update(kw)
    return PlanInputs(**base)


def test_the_eve_of_rouge_pays():
    assert gain_per_kwh("Bleu", "Rouge", EFF) == pytest.approx(0.86 * 0.706 - 0.1325, abs=1e-3)


@pytest.mark.parametrize("tomorrow", ["Bleu", "Blanc"])
def test_the_eve_of_a_cheaper_day_does_not(tomorrow):
    assert gain_per_kwh("Bleu", tomorrow, EFF) < 0.10


def test_an_unknown_colour_has_no_gain():
    assert gain_per_kwh("Bleu", "inconnu", EFF) is None


def test_the_peak_needs_the_house_beyond_the_sun():
    assert peak_need_kwh(_sky(), EVE.date() + timedelta(days=1), 500.0) == pytest.approx(16 * 0.75)


def test_a_sunny_peak_needs_nothing():
    assert peak_need_kwh(_sky(5000.0), EVE.date() + timedelta(days=1), 500.0) == 0.0


def test_the_target_covers_the_need_above_the_floor():
    # 4 kWh / (16 × 0.925) = 27 % → 47 % → 50 %
    assert target_soc(4.0, SPEC, EFF) == 50.0


def test_the_target_never_passes_the_ceiling():
    assert target_soc(100.0, SPEC, EFF) == 95.0


def test_eve_of_rouge_charges_from_the_grid():
    assert plan(_inputs(), SPEC, EFF).mode == GRID_CHARGE


def test_after_midnight_it_is_still_the_eve():
    order = plan(_inputs(now=EVE + timedelta(hours=3)), SPEC, EFF)
    assert order.mode == GRID_CHARGE


def test_eve_of_bleu_does_nothing():
    assert plan(_inputs(tomorrow="Bleu"), SPEC, EFF).mode == AUTO


def test_unknown_tomorrow_does_nothing():
    assert plan(_inputs(tomorrow=None), SPEC, EFF).mode == AUTO


@pytest.mark.parametrize("kw", [{"healthy": False}, {"soc_pct": None}])
def test_an_unhealthy_or_unread_battery_does_nothing(kw):
    assert plan(_inputs(**kw), SPEC, EFF).mode == AUTO


def test_already_enough_does_nothing():
    assert plan(_inputs(soc_pct=95.0), SPEC, EFF).mode == AUTO


def test_an_unlearned_clim_aims_at_the_ceiling():
    assert plan(_inputs(clim_day_w=None), SPEC, EFF).soc_pct == 95.0


def test_the_gain_is_counted_on_what_is_charged():
    order = plan(_inputs(clim_day_w=None), SPEC, EFF)
    kwh = (95 - 30) / 100 * 16 / 0.93
    assert order.gain_eur == pytest.approx(kwh * gain_per_kwh("Bleu", "Rouge", EFF), abs=0.01)
