"""The home battery: usable energy, headroom, health, learned efficiency."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.battery import (  # noqa: E402
    NO_ALARM,
    BatteryMemory,
    BatterySpec,
    Efficiency,
    Health,
    ac_power_w,
    counters,
    headroom_kwh,
    healthy,
    memory_as_dict,
    memory_from_dict,
    usable_kwh,
)

SPEC = BatterySpec(capacity_kwh=16.0, floor_pct=20.0, ceiling_pct=95.0)
EFF = Efficiency(charge=0.9, discharge=0.9)


def test_usable_is_what_lies_above_the_floor_as_ac():
    assert usable_kwh(70.0, SPEC, EFF) == pytest.approx(0.5 * 16 * 0.9)


def test_nothing_is_usable_below_the_floor():
    assert usable_kwh(15.0, SPEC, EFF) == 0.0


def test_a_soc_past_the_ceiling_counts_up_to_the_ceiling():
    assert usable_kwh(100.0, SPEC, EFF) == pytest.approx(0.75 * 16 * 0.9)


def test_an_unread_soc_is_unknown_energy():
    assert usable_kwh(None, SPEC, EFF) is None


def test_headroom_costs_the_charging_losses():
    assert headroom_kwh(45.0, SPEC, EFF) == pytest.approx(0.5 * 16 / 0.9)


def test_a_full_battery_has_no_headroom():
    assert headroom_kwh(98.0, SPEC, EFF) == 0.0


def test_unread_soc_unknown_headroom():
    assert headroom_kwh(None, SPEC, EFF) is None


def test_charging_draws_more_ac_than_reaches_the_cells():
    assert ac_power_w(900.0, EFF) == pytest.approx(1000.0)


def test_discharging_gives_less_ac_than_leaves_the_cells():
    assert ac_power_w(-1000.0, EFF) == pytest.approx(-900.0)


def test_unread_power_is_unknown():
    assert ac_power_w(None, EFF) is None


def test_quiet_and_connected_is_healthy():
    assert healthy(Health(True, (NO_ALARM, NO_ALARM))) is True


@pytest.mark.parametrize("health", [
    Health(None), Health(False), Health(True, ("warning",)), Health(True, (None,)),
])
def test_anything_unread_or_raised_is_not_health(health):
    assert healthy(health) is False


def test_four_counters_or_none():
    assert counters(1.0, 2.0, None, 4.0) is None


def _fed(*readings):
    memory = BatteryMemory()
    for reading in readings:
        memory.feed(counters(*reading))
    return memory


def test_the_first_reading_only_anchors():
    assert _fed((10, 10, 10, 10)).charge_samples == 0


def test_charging_efficiency_is_dc_in_over_ac_in():
    memory = _fed((0, 0, 0, 0), (2.85, 0, 3.0, 0))
    assert memory.eff.charge == pytest.approx(0.94 + 0.2 * (0.95 - 0.94))


def test_discharging_efficiency_is_ac_out_over_dc_out():
    memory = _fed((0, 0, 0, 0), (0, 3.0, 0, 2.7))
    assert memory.eff.discharge == pytest.approx(0.92 + 0.2 * (0.9 - 0.92))


def test_a_short_window_teaches_nothing():
    assert _fed((0, 0, 0, 0), (0.9, 0, 1.0, 0)).charge_samples == 0


def test_an_absurd_ratio_is_bounded():
    memory = _fed((0, 0, 0, 0), (9.0, 0, 3.0, 0))
    assert memory.eff.charge <= 1.0


def test_a_reset_counter_starts_again():
    memory = _fed((5, 5, 5, 5), (0, 0, 0, 0), (2.85, 0, 3.0, 0))
    assert memory.charge_samples == 1


def test_the_memory_survives_a_restart():
    memory = _fed((0, 0, 0, 0), (2.85, 3.0, 3.0, 2.7))
    assert memory_from_dict(memory_as_dict(memory)) == memory


def test_an_unreadable_memory_starts_afresh():
    assert memory_from_dict({"charge_eff": "x"}) == BatteryMemory()


# ------------------------------------------------- ceiling, balancing, cells


def test_the_ceiling_is_full_on_rouge_and_when_a_balancing_is_due():
    from logic.battery import effective_spec
    spec = BatterySpec(ceiling_pct=95.0)
    assert effective_spec(spec, rouge=False, balancing=False).ceiling_pct == 95.0
    assert effective_spec(spec, rouge=True, balancing=False).ceiling_pct == 100.0
    assert effective_spec(spec, rouge=False, balancing=True).ceiling_pct == 100.0


def test_a_full_charge_is_due_on_the_calendar_only_as_a_fallback():
    from datetime import date

    from logic.battery import balance_due
    today = date(2026, 12, 31)
    assert balance_due(date(2026, 12, 1), today, 30) is True
    assert balance_due(date(2026, 12, 2), today, 30) is False
    assert balance_due(date(2026, 1, 1), today, 0) is False
    assert balance_due(None, today, 30) is False


def test_the_cells_ask_for_it_when_they_part_near_the_top():
    from datetime import date

    from logic.battery import balance_due
    today = date(2026, 12, 20)
    assert balance_due(date(2026, 12, 10), today, 30, top_spread_mv=45.0) is True
    assert balance_due(date(2026, 12, 10), today, 30, top_spread_mv=30.0) is False
    assert balance_due(date(2026, 12, 10), today, 0, top_spread_mv=45.0) is True
    # A spread the BMS cannot close does not call a charge every night.
    assert balance_due(date(2026, 12, 15), today, 30, top_spread_mv=45.0) is False


def test_the_spread_is_kept_only_near_the_top_and_cleared_by_a_full_charge():
    from datetime import date
    memory = BatteryMemory()
    memory.saw(60.0, date(2026, 12, 6), 80.0)
    assert memory.top_spread_mv is None
    memory.saw(96.0, date(2026, 12, 6), 42.0)
    assert memory.top_spread_mv == 42.0
    assert memory_from_dict(memory_as_dict(memory)).top_spread_mv == 42.0
    memory.saw(100.0, date(2026, 12, 7), 120.0)
    assert (memory.top_spread_mv, memory.last_full) == (None, date(2026, 12, 7))


def test_the_balancing_clock_starts_when_the_battery_is_first_watched():
    from datetime import date
    memory = BatteryMemory()
    memory.saw(40.0, date(2026, 12, 6))
    assert (memory.last_full, memory.since) == (None, date(2026, 12, 6))
    memory.saw(100.0, date(2026, 12, 9))
    assert memory.since == date(2026, 12, 9)
    memory.saw(None, date(2026, 12, 10))
    assert memory_from_dict(memory_as_dict(memory)).last_full == date(2026, 12, 9)


def test_full_is_judged_at_the_ceiling_of_the_day():
    from logic.battery import is_full
    assert is_full(95.0, BatterySpec(ceiling_pct=95.0))
    assert not is_full(95.0, BatterySpec(ceiling_pct=100.0))
    assert is_full(99.6, BatterySpec(ceiling_pct=100.0))
    assert not is_full(None, BatterySpec())


def test_the_cell_spread_needs_every_cell():
    from logic.battery import cell_spread_mv
    assert cell_spread_mv([3.259, 3.246, 3.250]) == 13.0
    assert cell_spread_mv([3.259, None]) is None
    assert cell_spread_mv([]) is None
