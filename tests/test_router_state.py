"""The router's memory and clocks: smoothing, holds, habits, persistence."""

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

from logic.fingerprints import Fingerprint
from logic.loads import pool as pool_load
from logic.loads import water_heater as water_load
from logic.router_state import (
    BARE_WARM_UP_S,
    RouterMemory,
    WaterMemory,
    as_dict,
    dwell_elapsed,
    from_dict,
    mean_draw_w,
    smooth,
    solar_share,
)

T0 = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)


def test_first_reading_seeds_the_smoothing():
    assert smooth(None, -800.0, 0.0) == -800.0


def test_one_time_constant_covers_most_of_a_step():
    assert smooth(0.0, -1000.0, 132.0) == pytest.approx(-632.1, abs=0.5)


def test_smoothing_ignores_how_often_the_meter_reports():
    many = 0.0
    for _ in range(12):
        many = smooth(many, -1000.0, 10.0)
    assert many == pytest.approx(smooth(0.0, -1000.0, 120.0))


def test_a_clock_going_backwards_changes_nothing():
    assert smooth(-200.0, -1000.0, -30.0) == -200.0


def test_no_previous_change_means_free_to_act():
    assert dwell_elapsed(None, T0, 300) is True


def test_a_change_too_soon_is_refused():
    assert dwell_elapsed(T0, T0 + timedelta(seconds=299), 300) is False


def test_mean_draw_needs_a_few_cycles():
    assert mean_draw_w(Fingerprint(durations=(60.0,), energies=(900.0,))) is None


def test_mean_draw_is_median_energy_over_median_duration():
    learned = Fingerprint(durations=(60.0, 63.0, 66.0), energies=(850.0, 885.0, 1120.0))
    assert mean_draw_w(learned) == pytest.approx(885.0 * 60 / 63.0)


@pytest.mark.parametrize(("grid", "share"), [(-300.0, 1.0), (325.0, 0.5), (900.0, 0.0)])
def test_solar_share_of_the_heater(grid, share):
    assert solar_share(grid, 650.0) == pytest.approx(share)


def test_rising_contactor_opens_a_cycle_and_its_hold():
    memory = RouterMemory()
    memory.water.contactor_changed(T0, True)
    assert memory.water.signal_on_at == T0


def test_falling_contactor_releases_the_hold_but_remembers_our_boost():
    """Our boost must be cancelled by us, or it heats on alone, on the grid."""
    memory = RouterMemory()
    memory.water.contactor_changed(T0, True)
    memory.water.boost_requested = True
    memory.water.contactor_changed(T0 + timedelta(hours=2), False)
    assert (memory.water.signal_on_at, memory.water.boost_requested) == (None, True)


def test_13_12_our_boost_cut_by_someone_else_is_dropped_for_the_day():
    memory = RouterMemory()
    memory.water.boost_requested, memory.water.boost_until = True, T0
    today = T0.date()
    assert not memory.water.boost_observed(today, 1.0)      # read back on
    assert memory.water.boost_observed(today, 0.0)          # then cut
    assert (memory.water.boost_requested, memory.water.boost_until,
            memory.water.refused_on) == (False, None, today)


def test_our_boost_not_read_back_yet_is_not_a_cut():
    memory = RouterMemory()
    memory.water.boost_requested = True
    assert not memory.water.boost_observed(T0.date(), 0.0)
    assert memory.water.boost_requested


def test_the_refused_day_survives_a_restart():
    memory = RouterMemory()
    memory.water.refused_on = T0.date()
    assert from_dict(as_dict(memory)).water.refused_on == T0.date()


def test_heater_energy_is_booked_by_source():
    memory = RouterMemory()
    memory.water.meter(1000.0, -500.0, 650.0, "Bleu", False)
    memory.water.meter(1500.0, -500.0, 650.0, "Bleu", False)
    assert memory.water.cycle.kwh_solar == pytest.approx(0.5)


def test_a_new_day_folds_usage_into_the_weekday_pattern():
    memory = RouterMemory()
    memory.water.roll_day(date(2026, 10, 24))
    memory.water.day_kwh = 2.0
    memory.water.boosts_today = 1
    memory.water.roll_day(date(2026, 10, 25))
    assert (memory.water.pattern.samples_n, memory.water.boosts_today) == (1, 0)


def test_abundant_streak_restarts_after_a_break():
    memory = RouterMemory()
    memory.water.abundant_minutes(T0, True)
    memory.water.abundant_minutes(T0 + timedelta(minutes=5), False)
    assert memory.water.abundant_minutes(T0 + timedelta(minutes=6), True) == 0.0


def test_pump_step_is_booked_before_the_meter_shows_it():
    memory = RouterMemory(grid_smooth_w=-900.0)
    memory.book_pump_step(1, 2)
    assert memory.grid_smooth_w == pytest.approx(-900.0 + 680 - 200)


def test_a_step_off_the_battery_s_charge_is_not_booked_on_the_grid_it_is_hidden_from():
    memory = RouterMemory(grid_smooth_w=-45.0, bare_smooth_w=-615.0)
    memory.book_pump_step(2, 0, hidden=True)
    assert (memory.grid_smooth_w, memory.bare_smooth_w) == (-45.0, -1295.0)


def test_an_ordinary_step_is_booked_on_both_meters():
    memory = RouterMemory(grid_smooth_w=-900.0, bare_smooth_w=-900.0)
    memory.book_pump_step(0, 1)
    assert (memory.grid_smooth_w, memory.bare_smooth_w) == (-700.0, -700.0)


# --- the meter without the battery ------------------------------------------

# The first 30 s tick past the warm-up.
WARM = timedelta(seconds=-(-BARE_WARM_UP_S // 30) * 30)
NOON = datetime(2026, 12, 29, 11, 0, tzinfo=timezone.utc)


def _fed(until: timedelta, watts: float = -1295.0) -> RouterMemory:
    memory = RouterMemory()
    for seconds in range(0, int(until.total_seconds()) + 1, 30):
        memory.feed_bare(T0 + timedelta(seconds=seconds), watts)
    return memory


def test_the_bare_meter_s_first_readings_are_not_offered():
    memory = _fed(WARM - timedelta(seconds=30))
    assert memory.bare_w(memory.bare_at) is None
    assert memory.bare_smooth_w == pytest.approx(-1295.0)


def test_fed_long_enough_it_is_offered():
    memory = _fed(WARM)
    assert memory.bare_w(memory.bare_at) == pytest.approx(-1295.0)


def test_it_is_smoothed_like_the_grid():
    memory = _fed(WARM, watts=0.0)
    later = memory.bare_at + timedelta(seconds=132)
    memory.feed_bare(later, -1000.0)
    assert memory.bare_w(later) == pytest.approx(-632.1, abs=0.5)


def test_unread_for_a_tick_it_is_kept_but_not_offered():
    memory = _fed(WARM)
    tick = memory.bare_at + timedelta(seconds=30)
    memory.feed_bare(tick, None)
    assert memory.bare_w(tick) is None
    memory.feed_bare(tick + timedelta(seconds=30), -1295.0)
    assert memory.bare_w(tick + timedelta(seconds=30)) == pytest.approx(-1295.0)


def test_after_a_long_gap_it_starts_over():
    memory = _fed(WARM)
    back = memory.bare_at + timedelta(minutes=20)
    memory.feed_bare(back, -2000.0)
    assert (memory.bare_w(back), memory.bare_smooth_w) == (None, -2000.0)


def _pumping_memory(seen: datetime) -> dict:
    memory = RouterMemory(grid_smooth_w=-45.0, grid_at=seen, bare_smooth_w=-615.0,
                          bare_at=seen, bare_since=seen - timedelta(minutes=20))
    return as_dict(memory)


def test_the_bare_meter_survives_a_short_restart_warm():
    now = NOON + timedelta(minutes=2)
    restored = from_dict(_pumping_memory(NOON), now)
    restored.feed_bare(now, -615.0)
    assert restored.bare_w(now) == pytest.approx(-615.0)


def test_the_bare_meter_is_dropped_after_five_minutes():
    restored = from_dict(_pumping_memory(NOON), NOON + timedelta(minutes=6))
    assert (restored.bare_smooth_w, restored.bare_since) == (None, None)


def test_a_bare_meter_older_than_the_grid_is_not_stored():
    memory = RouterMemory(grid_smooth_w=-45.0, grid_at=NOON, bare_smooth_w=-615.0,
                          bare_at=NOON - timedelta(minutes=3), bare_since=NOON)
    assert as_dict(memory)["bare_smooth_w"] is None


def test_a_store_from_before_has_no_bare_meter():
    data = _pumping_memory(NOON)
    del data["bare_smooth_w"], data["bare_since"]
    assert from_dict(data).bare_w(NOON) is None


def test_leaving_v3_starts_the_cooldown():
    memory = RouterMemory()
    memory.pool.v3_started_at = T0
    memory.pool.speed_changed(T0 + timedelta(minutes=15), pool_load.Decision(
        target_speed=1, reason="", enter_v3=False, leave_v3=True))
    assert memory.pool.v3_last_ended_at == T0 + timedelta(minutes=15)


def test_memory_round_trips_through_the_store():
    memory = RouterMemory(piloting=True, grid_smooth_w=-420.0)
    memory.water.contactor_changed(T0, True)
    memory.water.roll_day(date(2026, 10, 25))
    memory.pool.mode = "winter"
    assert as_dict(from_dict(as_dict(memory))) == as_dict(memory)


def test_an_empty_store_is_a_fresh_start_that_does_not_drive():
    assert from_dict(None).piloting is False


def test_an_unknown_mode_falls_back_to_auto():
    assert from_dict({"water": {"mode": "turbo"}}).water.mode == "auto"


def test_a_naive_timestamp_is_dropped_rather_than_guessed():
    assert from_dict({"water": {"signal_on_at": "2026-10-25T12:00:00"}}).water.signal_on_at is None


class TestNightCut:
    """A night cycle cut by someone else inside its hold is marked to restart."""

    T0 = datetime(2026, 12, 8, 0, 55, tzinfo=timezone.utc)
    NIGHT = water_load.Decision(True, True, "HC 01:00 veille de Rouge", "heat_hc")

    def _running(self) -> WaterMemory:
        memory = WaterMemory()
        memory.contactor_changed(self.T0, True)
        memory.hc_cycle = self.NIGHT
        return memory

    def test_a_cut_inside_the_hold_is_marked(self):
        memory = self._running()
        memory.contactor_observed(self.T0 + timedelta(minutes=40), False, 120)
        assert memory.hc_rearm == self.NIGHT

    def test_a_cut_past_the_hold_is_not(self):
        memory = self._running()
        memory.contactor_observed(self.T0 + timedelta(minutes=130), False, 120)
        assert memory.hc_rearm is None

    def test_a_cycle_we_did_not_start_is_not(self):
        memory = WaterMemory()
        memory.contactor_changed(self.T0, True)
        memory.contactor_observed(self.T0 + timedelta(minutes=40), False, 120)
        assert memory.hc_rearm is None

    def test_switching_on_again_spends_the_mark(self):
        memory = self._running()
        memory.contactor_observed(self.T0 + timedelta(minutes=40), False, 120)
        memory.contactor_changed(self.T0 + timedelta(minutes=41), True)
        assert memory.hc_rearm is None


# --- restart (Fable's review of 0.21.2) ---------------------------------------

def _night_memory(seen: datetime) -> dict:
    from logic.loads.water_heater import Decision
    memory = RouterMemory(grid_smooth_w=-2500.0, grid_at=seen)
    memory.water.hc_deferred = Decision(True, False, "nuit reportée", "heat_hc")
    memory.water.hc_rearm = Decision(True, True, "relance", "heat_hc")
    return as_dict(memory)


SEEN = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc)


def test_the_night_decisions_survive_a_restart():
    restored = from_dict(_night_memory(SEEN), SEEN + timedelta(minutes=30))
    assert restored.water.hc_deferred.reason == "nuit reportée"


def test_the_night_decisions_are_dropped_after_two_hours():
    assert from_dict(_night_memory(SEEN), SEEN + timedelta(hours=3)).water.hc_rearm is None


def test_the_smoothed_grid_is_kept_five_minutes():
    assert from_dict(_night_memory(SEEN), SEEN + timedelta(minutes=4)).grid_smooth_w == -2500.0


def test_the_smoothed_grid_is_dropped_after_five_minutes():
    assert from_dict(_night_memory(SEEN), SEEN + timedelta(minutes=6)).grid_smooth_w is None


def test_a_save_before_the_first_reading_keeps_the_night():
    # Options reload at 03:00 with the meter still unread: saved again unchanged.
    twice = as_dict(from_dict(_night_memory(SEEN), SEEN + timedelta(minutes=10)))
    assert from_dict(twice, SEEN + timedelta(minutes=20)).water.hc_deferred is not None
