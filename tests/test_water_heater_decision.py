"""Tests for decision.py — the integration's brain.

v0.2.0 introduces:
- Decision.signal_switch_on (the 2h-committed contactor)
- Decision.boost_mode_on (the responsive 54↔55°C target toggle)
- Inputs.signal_on_at + signal_currently_on
- Thresholds.signal_min_hold_minutes (default 120)
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

from dataclasses import replace
from datetime import timedelta

import pytest
from logic.cost import CycleAccumulator
from logic.loads.water_heater import (
    MODE_BOOST,
    MODE_HC_ONLY,
    MODE_OFF,
    MODE_SOLAR_ONLY,
    abundant_surplus_for_boost,
    decide,
)

# ----------------------------------------------------------------------------
# Manual modes
# ----------------------------------------------------------------------------


class TestManual:
    def test_off(self, base_inputs, thr):
        d = decide(replace(base_inputs, mode=MODE_OFF), thr)
        assert d.signal_switch_on is False
        assert d.boost_mode_on is False

    def test_boost_turns_on_the_boost_only(self, base_inputs, thr):
        """ROUTEUR: the Atlantic's boost heats by itself; the signal is not
        closed for two hours on the grid."""
        d = decide(replace(base_inputs, mode=MODE_BOOST), thr)
        assert (d.signal_switch_on, d.boost_mode_on) == (False, True)

    def test_boost_leaves_a_closed_signal_closed(self, base_inputs, thr):
        d = decide(replace(base_inputs, mode=MODE_BOOST, signal_currently_on=True,
                           signal_on_at=base_inputs.now), thr)
        assert (d.signal_switch_on, d.boost_mode_on) == (True, True)

    def test_boost_by_hand_is_shown_and_left_alone(self, base_inputs, thr):
        """A boost the router did not start: no solar cycle stacked on it."""
        d = decide(replace(base_inputs, is_hc=False, boost_currently_on=True,
                           boost_by_hand=True, grid_smooth_w=-3000.0), thr)
        assert (d.signal_switch_on, d.boost_mode_on, d.action) == (False, True, "boost")

    def test_boost_by_hand_leaves_the_night_checkpoints(self, base_inputs, thr):
        d = decide(replace(base_inputs, is_hc=True, boost_currently_on=True,
                           boost_by_hand=True), thr)
        assert "boost manuel" not in d.reason

    def test_hc_only_off_in_hp(self, base_inputs, thr):
        d = decide(
            replace(base_inputs, mode=MODE_HC_ONLY, is_hc=False, energy_needed_kwh=2.0),
            thr,
        )
        assert d.signal_switch_on is False

    def test_hc_only_on_in_hc(self, base_inputs, thr):
        d = decide(
            replace(base_inputs, mode=MODE_HC_ONLY, is_hc=True, energy_needed_kwh=2.0),
            thr,
        )
        assert d.signal_switch_on is True
        assert d.boost_mode_on is False   # HC time, save what we can

    def test_solar_only_with_abundant_surplus_boosts(self, base_inputs, thr):
        # Surplus must exceed heater_W + safety + boost_extra (200+1000=1200).
        # Heater off → delta = 800. Need grid + 800 < -1200 → grid < -2000.
        d = decide(
            replace(base_inputs, mode=MODE_SOLAR_ONLY, grid_smooth_w=-2500.0,
                    abundant_surplus_minutes=15.0), thr
        )
        assert d.signal_switch_on is True
        assert d.boost_mode_on is True

    def test_solar_only_modest_surplus_no_boost(self, base_inputs, thr):
        d = decide(
            replace(base_inputs, mode=MODE_SOLAR_ONLY, grid_smooth_w=-1500.0), thr
        )
        assert d.signal_switch_on is True
        assert d.boost_mode_on is False


class TestHeaterNominalConfig:
    """The start gate is sized by heater_nominal_w + surplus_safety_margin_w.

    Default nominal is 800 W (nameplate); the Atlantic HP actually draws
    ~650 W. Exporting 791 W with the heater off:
      - nominal 800 → expected -791+800 = +9 W, not < -200 → waits
      - nominal 650 → expected -791+650 = -141 W, still not < -200 → waits
      - nominal 650 + margin 100 → -141 < -100 → starts
    """

    def _solar(self, base_inputs, thr, **kw):
        return decide(
            replace(base_inputs, mode=MODE_SOLAR_ONLY, grid_smooth_w=-791.0), thr
        )

    def test_default_nominal_800_waits_at_791w(self, base_inputs, thr):
        d = self._solar(base_inputs, thr)
        assert d.signal_switch_on is False

    def test_nominal_650_still_waits_under_default_margin(self, base_inputs, thr):
        d = self._solar(base_inputs, replace(thr, heater_nominal_w=650.0))
        assert d.signal_switch_on is False

    def test_nominal_650_and_margin_100_starts(self, base_inputs, thr):
        d = self._solar(
            base_inputs,
            replace(thr, heater_nominal_w=650.0, surplus_safety_margin_w=100.0),
        )
        assert d.signal_switch_on is True


# ----------------------------------------------------------------------------
# 2h signal hold
# ----------------------------------------------------------------------------


class TestSignalHold:
    def test_within_hold_stays_on_even_without_surplus(self, base_inputs, thr):
        # Signal was turned on 30 min ago; current state: no surplus.
        # Commitment forces signal_switch=True regardless.
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=True,
                signal_on_at=base_inputs.now - timedelta(minutes=30),
                grid_smooth_w=200.0,  # importing
            ),
            thr,
        )
        assert d.signal_switch_on is True
        assert "2h hold" in d.reason

    def test_after_hold_normal_decision(self, base_inputs, thr):
        # Signal was on 121 min ago; hold expired. Without surplus → off.
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=True,
                signal_on_at=base_inputs.now - timedelta(minutes=121),
                grid_smooth_w=200.0,
            ),
            thr,
        )
        assert d.signal_switch_on is False

    def test_during_hold_boost_is_frozen(self, base_inputs, thr):
        """Mid-cycle the boost flag must NOT change, regardless of surplus.
        Toggling boost sends `number.set_value` to the Atlantic and thrashes
        the appliance setpoint (caused premature compressor abort 2026-05-13).
        Once a cycle starts, boost is locked at whatever it currently is."""
        in_hold = dict(
            signal_currently_on=True,
            signal_on_at=base_inputs.now - timedelta(minutes=30),
        )
        # Boost was OFF when cycle started → stays OFF even with huge surplus.
        d_off_to_high = decide(
            replace(base_inputs, grid_smooth_w=-2500.0, abundant_surplus_minutes=15.0,
                    boost_currently_on=False, **in_hold),
            thr,
        )
        assert d_off_to_high.boost_mode_on is False
        assert "frozen" in d_off_to_high.reason
        # Boost was ON when cycle started → stays ON even when surplus collapses.
        d_on_to_low = decide(
            replace(base_inputs, grid_smooth_w=0.0,
                    boost_currently_on=True, **in_hold),
            thr,
        )
        assert d_on_to_low.boost_mode_on is True
        assert "frozen" in d_on_to_low.reason

    def test_boost_freshly_decided_at_signal_on_transition(self, base_inputs, thr):
        """Off→on transition: boost is evaluated normally (signal_currently_on
        is still False on the first tick that flips signal_switch_on True)."""
        d = decide(
            replace(base_inputs,
                    signal_currently_on=False,        # last observed state
                    grid_smooth_w=-2500.0,            # huge surplus
                    abundant_surplus_minutes=15.0,    # held long enough
                    is_hc=False,                       # HP solar path
                    forecast_today_kwh=15.0, energy_needed_kwh=3.0),
            thr,
        )
        assert d.signal_switch_on is True
        assert d.boost_mode_on is True
        assert "frozen" not in d.reason

    def test_action_never_says_wait_when_heater_is_on_in_hold(self, base_inputs, thr):
        """B5: during the 2h hold with no surplus and no HC, action used to
        return 'wait' even though signal_switch_on was True — confusing."""
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=True,
                signal_on_at=base_inputs.now - timedelta(minutes=30),
                grid_smooth_w=200.0,   # importing, no surplus
                is_hc=False,           # HP window
            ),
            thr,
        )
        assert d.signal_switch_on is True
        assert d.action != "wait"
        assert d.action == "hold_signal"

    # --- post-2h policy (new semantics) ------------------------------------

    def test_past_2h_in_hc_stays_on(self, base_inputs, thr):
        """HC + auto past 2h: legacy YAML owns the off-decision. We must
        not turn off ourselves — the tank may still be charging the middle
        via convection after the appliance's top probe paused."""
        hc_late = base_inputs.now.replace(hour=3, minute=15)
        d = decide(
            replace(
                base_inputs,
                now=hc_late,
                is_hc=True,
                signal_currently_on=True,
                signal_on_at=hc_late - timedelta(minutes=180),  # 3h in
                heater_power_w=0.0,           # appliance currently idle
                tank_middle_c=49.0,
                energy_needed_kwh=0.5,
            ),
            thr,
        )
        assert d.signal_switch_on is True

    def test_past_2h_hp_appliance_active_with_surplus_stays_on(self, base_inputs, thr):
        # Heater still drawing, surplus present → stay on (productive).
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=True,
                signal_on_at=base_inputs.now - timedelta(minutes=150),
                heater_power_w=800.0,
                grid_smooth_w=-1500.0,   # exporting strongly
                is_hc=False,
            ),
            thr,
        )
        assert d.signal_switch_on is True

    def test_past_2h_hp_appliance_idle_no_surplus_releases(self, base_inputs, thr):
        # Heater idle (appliance paused at target), no surplus → release.
        # Decision then falls through to normal HP branch which will say wait.
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=True,
                signal_on_at=base_inputs.now - timedelta(minutes=150),
                heater_power_w=9.0,
                grid_smooth_w=200.0,
                is_hc=False,
            ),
            thr,
        )
        assert d.signal_switch_on is False

    def test_past_2h_hp_appliance_idle_with_surplus_stays_on(self, base_inputs, thr):
        # Heater is idle (paused) but surplus is here — keep contactor on
        # so the appliance can resume when its top probe falls.
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=True,
                signal_on_at=base_inputs.now - timedelta(minutes=150),
                heater_power_w=9.0,            # idle
                grid_smooth_w=-1500.0,         # still exporting
                is_hc=False,
            ),
            thr,
        )
        assert d.signal_switch_on is True

    def test_past_2h_hp_grid_near_zero_continues(self, base_inputs, thr):
        """Reproduction of 2026-05-18 bug: heater drawing 664 W, grid −10 W
        (almost-perfectly solar-balanced). The old strict check thought
        surplus had collapsed and dropped the contactor. New permissive
        continue-threshold keeps the cycle running."""
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=True,
                signal_on_at=base_inputs.now - timedelta(minutes=125),
                heater_power_w=664.0,
                grid_smooth_w=-10.0,
                is_hc=False,
            ),
            thr,
        )
        assert d.signal_switch_on is True

    def test_past_2h_hp_significant_import_releases(self, base_inputs, thr):
        # grid above continue threshold → release.
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=True,
                signal_on_at=base_inputs.now - timedelta(minutes=130),
                heater_power_w=700.0,
                grid_smooth_w=300.0,  # > +200 continue threshold
                is_hc=False,
            ),
            thr,
        )
        assert d.signal_switch_on is False

    def test_start_still_requires_strict_surplus(self, base_inputs, thr):
        # Signal currently off; the start decision must still use the
        # strict (delta-aware) check. grid −10 W is not enough surplus
        # to commit to a new cycle (would import 790 W if heater turns on).
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=False,
                heater_power_w=0.0,
                grid_smooth_w=-10.0,
                is_hc=False,
                forecast_today_kwh=15.0,
                energy_needed_kwh=2.0,
            ),
            thr,
        )
        assert d.signal_switch_on is False

    def test_tank_full_and_appliance_idle_releases(self, base_inputs, thr):
        """Reproduction of 2026-05-18 14:xx state: middle at 54.2 °C
        (within 0.5 °C of 54 target), appliance idle (9 W), strong PV
        surplus. Without the universal "nothing to do" gate, the
        integration would keep the contactor closed indefinitely.
        With the gate, it releases."""
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=True,
                signal_on_at=base_inputs.now - timedelta(minutes=30),
                heater_power_w=9.0,
                grid_smooth_w=-1135.0,
                tank_middle_c=54.2,
                is_hc=False,
            ),
            thr,
        )
        assert d.signal_switch_on is False
        assert "tank middle" in d.reason
        assert "idle" in d.reason

    def test_tank_full_but_appliance_still_drawing_keeps_running(self, base_inputs, thr):
        # Mid-cycle, appliance is still heating: don't interrupt — let
        # the appliance's own logic decide when to stop.
        d = decide(
            replace(
                base_inputs,
                signal_currently_on=True,
                signal_on_at=base_inputs.now - timedelta(minutes=30),
                heater_power_w=700.0,
                grid_smooth_w=-1500.0,
                tank_middle_c=54.2,
                is_hc=False,
            ),
            thr,
        )
        assert d.signal_switch_on is True

    def test_tank_full_manual_boost_still_engages(self, base_inputs, thr):
        # MODE_BOOST is a sovereign override — user wants boost, give it.
        d = decide(
            replace(
                base_inputs,
                mode=MODE_BOOST,
                heater_power_w=9.0,
                tank_middle_c=54.2,
            ),
            thr,
        )
        assert d.boost_mode_on is True

    def test_hc_ending_with_appliance_still_drawing_no_surplus_releases(
        self, base_inputs, thr
    ):
        """HC just ended (is_hc flipped False) but the cycle that started
        at e.g. 03:30 is still running. Appliance still drawing 800 W. No
        solar surplus yet. We MUST release — staying on would burn HP-
        priced grid energy."""
        early_morning = base_inputs.now.replace(hour=6, minute=5)
        d = decide(
            replace(
                base_inputs,
                now=early_morning,
                is_hc=False,                 # HC just ended
                signal_currently_on=True,
                signal_on_at=early_morning - timedelta(minutes=155),
                heater_power_w=800.0,        # appliance still actively heating
                grid_smooth_w=300.0,         # importing (no surplus)
            ),
            thr,
        )
        assert d.signal_switch_on is False


# ----------------------------------------------------------------------------
# Hard floor breach
# ----------------------------------------------------------------------------


class TestHardFloor:
    """The morning floor is enforced inside HC only (03:30 projection);
    auto mode never starts a cycle on HP grid."""

    @staticmethod
    def _at(base, hour, minute, **kw):
        return replace(base, now=base.now.replace(hour=hour, minute=minute), **kw)

    def test_below_floor_after_hc_does_not_heat_on_grid(self, base_inputs, thr):
        """2026-10-08 06:06: HC over, middle 47.9 °C, no sun → must wait."""
        d = decide(
            self._at(base_inputs, 6, 6, is_hc=False, tank_middle_c=47.9,
                     grid_smooth_w=300.0, energy_needed_kwh=0.0),
            thr,
        )
        assert d.signal_switch_on is False

    def test_03h30_projected_below_floor_fires(self, base_inputs, thr):
        """2026-10-08 03:30: middle 49.0 °C, top-based budget 0 kWh →
        49.0 − 2.5 h × 0.5 °C/h = 47.75 °C at 06:00 < 48 °C.
        ROUTEUR: on an October day too weak to refill the middle."""
        d = decide(
            self._at(base_inputs, 3, 30, is_hc=True, tank_middle_c=49.0,
                     energy_needed_kwh=0.0, forecast_tomorrow_kwh=8.0),
            thr,
        )
        assert (d.signal_switch_on, d.action) == (True, "hard_floor")

    def test_03h30_zero_budget_still_counts_the_middle(self, base_inputs, thr):
        """Budget 0 must not make a 13 kWh day 'enough': 1 kWh of surplus
        cannot refill 5 °C of middle (1.6 kWh × 1.5)."""
        d = decide(
            self._at(base_inputs, 3, 30, is_hc=True, tank_middle_c=49.0,
                     energy_needed_kwh=0.0, forecast_tomorrow_kwh=13.0),
            thr,
        )
        assert d.signal_switch_on is True

    def test_03h30_zero_budget_sunny_day_waits(self, base_inputs, thr):
        d = decide(
            self._at(base_inputs, 3, 30, is_hc=True, tank_middle_c=49.0,
                     energy_needed_kwh=0.0, forecast_tomorrow_kwh=25.0),
            thr,
        )
        assert d.signal_switch_on is False

    def test_03h30_projected_above_floor_does_not_fire(self, base_inputs, thr):
        d = decide(
            self._at(base_inputs, 3, 30, is_hc=True, tank_middle_c=49.5,
                     energy_needed_kwh=0.0),
            thr,
        )
        assert d.signal_switch_on is False

    def test_missing_tank_middle_does_not_breach(self, base_inputs, thr):
        """Sensor unavailable (None) must NOT be treated as 0 °C — was bug B2."""
        d = decide(
            self._at(base_inputs, 3, 30, is_hc=True, tank_middle_c=None,
                     energy_needed_kwh=0.0),
            thr,
        )
        assert d.signal_switch_on is False


# ----------------------------------------------------------------------------
# Tempo Rouge HP guard (now factors in the full 2h worst-case projection)
# ----------------------------------------------------------------------------


class TestRougeHp:
    def test_rouge_hp_empty_cycle_off(self, base_inputs, thr):
        # 2 h × 800 W = 1.6 kWh worst-case at 0.706 €/kWh = 1.13 € → blended
        # 0.706 alone (no solar buffer in the cycle yet) → way over 0.118.
        d = decide(
            replace(
                base_inputs, tempo_color="Rouge", is_hc=False, grid_smooth_w=-2000.0,
                cycle=CycleAccumulator(),
            ),
            thr,
        )
        assert d.signal_switch_on is False

    @pytest.mark.parametrize("colour", [None, "inconnu", "ROUGE"])
    def test_an_unread_or_oddly_cased_colour_locks_peak(self, base_inputs, thr, colour):
        """A colour that may be Rouge is one: "Bleu" by default unlocked it."""
        d = decide(
            replace(base_inputs, tempo_color=colour, is_hc=False,
                    grid_smooth_w=-2000.0, cycle=CycleAccumulator()),
            thr,
        )
        assert d.signal_switch_on is False

    def test_rouge_hp_never_engages_however_good_the_buffer(self, base_inputs, thr):
        """ROUTEUR: this used to be allowed and is now refused outright.

        The original weighed a worst-case blended cost: 30 kWh of solar
        already banked meant two more hours at 0.706 €/kWh still averaged
        0.036 €/kWh, so it engaged. The rule is now that no automatic
        decision spends Rouge peak at all — closing the contactor commits
        two hours that a single cloud turns into grid draw, with no way to
        stop.
        """
        d = decide(
            replace(
                base_inputs,
                tempo_color="Rouge",
                is_hc=False,
                grid_smooth_w=-2000.0,
                cycle=CycleAccumulator(kwh_solar=30.0),
            ),
            thr,
        )
        assert d.signal_switch_on is False
        assert "Rouge HP" in d.reason

    def test_rouge_hp_does_not_break_a_cycle_already_running(self, base_inputs, thr):
        """The hardware hold outranks the lock — stopping is impossible."""
        started = base_inputs.now - timedelta(minutes=30)
        d = decide(
            replace(
                base_inputs,
                tempo_color="Rouge", is_hc=False,
                signal_currently_on=True, signal_on_at=started,
            ),
            thr,
        )
        assert d.signal_switch_on is True

    def test_a_manual_boost_still_overrides_rouge(self, base_inputs, thr):
        """The user spending their own money knowingly is not our business."""
        d = decide(
            replace(base_inputs, mode=MODE_BOOST, tempo_color="Rouge", is_hc=False),
            thr,
        )
        assert d.boost_mode_on is True

    def test_rouge_hc_window_allowed(self, base_inputs, thr):
        # Rouge HC: same checkpoint gating as Bleu — only fires at a
        # checkpoint with a real reason. Here: 01:00 main + mid below floor.
        d = decide(
            replace(
                base_inputs,
                now=base_inputs.now.replace(hour=1, minute=0),
                tempo_color="Rouge",
                is_hc=True,
                tank_middle_c=46.0,
                energy_needed_kwh=3.0,
            ),
            thr,
        )
        assert d.signal_switch_on is True
        assert d.action == "heat_hc"


# ----------------------------------------------------------------------------
# HC window
# ----------------------------------------------------------------------------


class TestHcWindow:
    """Three time-gated HC checkpoints: 22:30 rescue, 01:00 main, 03:30 last.
    Outside these instants the decision module never starts a HC cycle —
    even if `is_hc` is True and energy is needed."""

    @staticmethod
    def _at(base, hour, minute, **kw):
        return replace(
            base,
            now=base.now.replace(hour=hour, minute=minute),
            is_hc=True,
            **kw,
        )

    # --- outside checkpoints --------------------------------------------------

    def test_22h00_does_not_fire(self, base_inputs, thr):
        # The bug from 2026-05-11: HC starts at 22:00 but we should wait.
        d = decide(
            self._at(base_inputs, 22, 0,
                     tank_middle_c=46.0, energy_needed_kwh=1.5,
                     forecast_tomorrow_kwh=15.0),
            thr,
        )
        assert d.signal_switch_on is False
        assert d.action == "wait"

    def test_02h00_between_checkpoints_does_not_fire(self, base_inputs, thr):
        d = decide(
            self._at(base_inputs, 2, 0,
                     tank_middle_c=46.0, energy_needed_kwh=1.5),
            thr,
        )
        assert d.signal_switch_on is False

    def test_05h00_after_last_chance_does_not_fire(self, base_inputs, thr):
        # Too late — a 2h cycle would push into HP, even below the floor.
        d = decide(
            self._at(base_inputs, 5, 0,
                     tank_middle_c=46.0, energy_needed_kwh=2.0),
            thr,
        )
        assert d.signal_switch_on is False

    def test_no_need_off(self, base_inputs, thr):
        d = decide(
            self._at(base_inputs, 1, 0,
                     tank_middle_c=50.0, energy_needed_kwh=0.0),
            thr,
        )
        assert d.signal_switch_on is False

    # --- 22:30 rescue ---------------------------------------------------------

    def test_22h30_depleted_tank_fires(self, base_inputs, thr):
        d = decide(
            self._at(base_inputs, 22, 30,
                     tank_middle_c=40.0, energy_needed_kwh=3.0),
            thr,
        )
        assert d.signal_switch_on is True
        assert d.action == "heat_hc"
        assert "rescue" in d.reason

    def test_22h30_only_mildly_low_does_not_fire(self, base_inputs, thr):
        # Mid is 45 — below the main floor (48) but well above rescue (42).
        # We deliberately wait until 01:00 rather than burning a cycle early.
        d = decide(
            self._at(base_inputs, 22, 30,
                     tank_middle_c=45.0, energy_needed_kwh=2.0),
            thr,
        )
        assert d.signal_switch_on is False

    # --- 01:00 main -----------------------------------------------------------

    def test_01h00_tank_below_floor_now_defers_to_a_sunny_tomorrow(
        self, base_inputs, thr
    ):
        """ROUTEUR: the 48 °C floor alone no longer justifies a night cycle.

        It used to fire on the floor and never consult the forecast, which
        is what heated the tank on four nights followed by days producing
        16-22 kWh. A 15 kWh day leaves ~3 kWh of surplus, well past the
        2 kWh needed here.
        """
        d = decide(
            self._at(base_inputs, 1, 0,
                     tank_middle_c=46.0, energy_needed_kwh=2.0,
                     forecast_tomorrow_kwh=15.0),
            thr,
        )
        assert d.signal_switch_on is False

    def test_01h00_tank_below_floor_fires_when_tomorrow_is_poor(
        self, base_inputs, thr
    ):
        """Measured: a day under 12 kWh exports almost nothing."""
        d = decide(
            self._at(base_inputs, 1, 0,
                     tank_middle_c=46.0, energy_needed_kwh=2.0,
                     forecast_tomorrow_kwh=8.6),
            thr,
        )
        assert d.signal_switch_on is True
        assert "main" in d.reason

    def test_01h00_comfort_floor_fires_whatever_the_weather(self, base_inputs, thr):
        """Nobody takes a cold shower to save fifteen cents."""
        d = decide(
            self._at(base_inputs, 1, 0,
                     tank_middle_c=41.0, energy_needed_kwh=2.0,
                     forecast_tomorrow_kwh=25.0),
            thr,
        )
        assert d.signal_switch_on is True
        assert "confort" in d.reason

    def test_01h00_fills_the_tank_when_tomorrow_is_rouge(self, base_inputs, thr):
        """Tomorrow's sun will be there but unusable: we refuse Rouge peak."""
        d = decide(
            self._at(base_inputs, 1, 0,
                     tank_middle_c=46.0, energy_needed_kwh=2.0,
                     forecast_tomorrow_kwh=25.0, tempo_next_color="Rouge"),
            thr,
        )
        assert d.signal_switch_on is True
        assert "Rouge" in d.reason

    def test_01h00_warm_tank_sunny_tomorrow_defers(self, base_inputs, thr):
        # Reproduction of yesterday's complaint in the right time slot:
        # tank above floor + sunny tomorrow → let solar do it for free.
        d = decide(
            self._at(base_inputs, 1, 0,
                     tank_middle_c=49.0, energy_needed_kwh=1.5,
                     forecast_tomorrow_kwh=15.0, outdoor_c=18.0),
            thr,
        )
        assert d.signal_switch_on is False
        assert d.action == "wait"

    def test_01h00_warm_tank_cloudy_tomorrow_fires(self, base_inputs, thr):
        # Mid above floor but tomorrow's PV won't cover need × 1.5.
        d = decide(
            self._at(base_inputs, 1, 0,
                     tank_middle_c=49.0, energy_needed_kwh=2.0,
                     forecast_tomorrow_kwh=2.0, outdoor_c=18.0),
            thr,
        )
        assert d.signal_switch_on is True
        assert "tomorrow" in d.reason.lower() or "forecast" in d.reason.lower() \
            or "won't cover" in d.reason

    def test_01h00_cold_outdoor_fires_even_if_warm_tank(self, base_inputs, thr):
        # Deep winter hedge: outdoor < 5°C → heat regardless.
        d = decide(
            self._at(base_inputs, 1, 0,
                     tank_middle_c=49.0, energy_needed_kwh=2.0,
                     forecast_tomorrow_kwh=15.0, outdoor_c=2.0),
            thr,
        )
        assert d.signal_switch_on is True
        assert "winter" in d.reason.lower() or "outdoor" in d.reason.lower()

    def test_01h00_below_floor_fires_with_zero_budget(self, base_inputs, thr):
        # Top probe at target → budget 0, but the middle is below the floor.
        d = decide(
            self._at(base_inputs, 1, 0,
                     tank_middle_c=47.0, energy_needed_kwh=0.0),
            thr,
        )
        assert d.signal_switch_on is True

    def test_01h00_cold_outdoor_needs_budget(self, base_inputs, thr):
        d = decide(
            self._at(base_inputs, 1, 0,
                     tank_middle_c=50.0, energy_needed_kwh=0.0, outdoor_c=2.0),
            thr,
        )
        assert d.signal_switch_on is False

    def test_22h30_missing_middle_with_zero_budget_does_not_fire(
        self, base_inputs, thr,
    ):
        d = decide(
            self._at(base_inputs, 22, 30,
                     tank_middle_c=None, energy_needed_kwh=0.0),
            thr,
        )
        assert d.signal_switch_on is False

    # --- 03:30 last chance ----------------------------------------------------

    def test_03h30_still_below_floor_fires_when_the_sun_cannot_be_relied_on(
        self, base_inputs, thr
    ):
        # Forecast may have revised cloudier since 01:00, or the 01:00 cycle
        # undershot — last chance to fit a 2 h cycle before HC ends.
        # ROUTEUR: same two floors as 01:00, hence the poor forecast here.
        d = decide(
            self._at(base_inputs, 3, 30,
                     tank_middle_c=46.0, energy_needed_kwh=1.5,
                     forecast_tomorrow_kwh=9.0),
            thr,
        )
        assert d.signal_switch_on is True
        assert "last chance" in d.reason

    def test_03h30_tank_already_ok_does_not_fire(self, base_inputs, thr):
        d = decide(
            self._at(base_inputs, 3, 30,
                     tank_middle_c=49.5, energy_needed_kwh=1.0),
            thr,
        )
        assert d.signal_switch_on is False

    # --- tolerance window -----------------------------------------------------

    def test_checkpoint_tolerance_plus_minus_5_min(self, base_inputs, thr):
        # 01:04 should still match the 01:00 checkpoint (5-min tolerance).
        # ROUTEUR: poor forecast, so the checkpoint has something to do.
        d = decide(
            self._at(base_inputs, 1, 4,
                     tank_middle_c=46.0, energy_needed_kwh=2.0,
                     forecast_tomorrow_kwh=9.0),
            thr,
        )
        assert d.signal_switch_on is True

    def test_01h06_outside_tolerance_does_not_fire(self, base_inputs, thr):
        d = decide(
            self._at(base_inputs, 1, 6,
                     tank_middle_c=46.0, energy_needed_kwh=2.0),
            thr,
        )
        assert d.signal_switch_on is False


class TestRougeEve:
    """Eve of a Rouge day: the tank leaves HC full, with boost (2026-11-26:
    51.2 °C at 01:00 was left alone, 39 °C after the morning showers)."""

    @staticmethod
    def _at(base, hour, minute, **kw):
        kw.setdefault("tempo_next_color", "Rouge")
        kw.setdefault("forecast_tomorrow_kwh", 25.0)
        kw.setdefault("energy_needed_kwh", 1.0)
        return replace(base, now=base.now.replace(hour=hour, minute=minute),
                       is_hc=True, **kw)

    def test_01h00_fills_a_warm_tank(self, base_inputs, thr):
        d = decide(self._at(base_inputs, 1, 0, tank_middle_c=51.2), thr)
        assert (d.signal_switch_on, d.boost_mode_on) == (True, True)

    def test_03h30_fills_a_warm_tank(self, base_inputs, thr):
        d = decide(self._at(base_inputs, 3, 30, tank_middle_c=50.2), thr)
        assert (d.signal_switch_on, d.boost_mode_on) == (True, True)

    def test_a_full_tank_is_left_alone(self, base_inputs, thr):
        d = decide(self._at(base_inputs, 1, 0, tank_middle_c=53.2), thr)
        assert d.signal_switch_on is False

    def test_not_outside_the_checkpoints(self, base_inputs, thr):
        d = decide(self._at(base_inputs, 23, 0, tank_middle_c=50.0), thr)
        assert d.signal_switch_on is False

    def test_a_white_tomorrow_keeps_the_sunny_deferral(self, base_inputs, thr):
        d = decide(self._at(base_inputs, 1, 0, tank_middle_c=51.2,
                            tempo_next_color="Blanc", outdoor_c=10.0), thr)
        assert d.signal_switch_on is False

    def test_boost_is_kept_through_the_hold(self, base_inputs, thr):
        started = base_inputs.now.replace(hour=1, minute=0)
        d = decide(self._at(base_inputs, 1, 30, tank_middle_c=52.0,
                            signal_currently_on=True, signal_on_at=started,
                            boost_currently_on=True), thr)
        assert (d.signal_switch_on, d.boost_mode_on) == (True, True)


# ----------------------------------------------------------------------------
# HP window non-Rouge (solar candidate)
# ----------------------------------------------------------------------------


class TestHpSolar:
    def test_surplus_and_sunny_forecast_on(self, base_inputs, thr):
        d = decide(
            replace(
                base_inputs, is_hc=False, grid_smooth_w=-1500.0,
                forecast_today_kwh=15.0, energy_needed_kwh=3.0,
            ),
            thr,
        )
        assert d.signal_switch_on is True
        assert d.action == "heat_solar"

    def test_no_surplus_off(self, base_inputs, thr):
        d = decide(
            replace(base_inputs, is_hc=False, grid_smooth_w=200.0),
            thr,
        )
        assert d.signal_switch_on is False

    def test_surplus_but_cloudy_forecast_short_waits(self, base_inputs, thr):
        d = decide(
            replace(
                base_inputs,
                is_hc=False,
                grid_smooth_w=-1500.0,
                forecast_today_kwh=2.0,
                energy_needed_kwh=4.0,
            ),
            thr,
        )
        assert d.signal_switch_on is False
        assert "forecast" in d.reason.lower()

    def test_abundant_surplus_triggers_boost(self, base_inputs, thr):
        # grid -2500 + 800 = -1700 < -(200+1000) → boost on.
        d = decide(
            replace(
                base_inputs, is_hc=False, grid_smooth_w=-2500.0,
                forecast_today_kwh=15.0, energy_needed_kwh=3.0,
                abundant_surplus_minutes=15.0,
            ),
            thr,
        )
        assert d.signal_switch_on is True
        assert d.boost_mode_on is True

    def test_modest_surplus_no_boost(self, base_inputs, thr):
        # grid -1500 + 800 = -700, but cap is -(200+1000) = -1200 → no boost.
        d = decide(
            replace(
                base_inputs, is_hc=False, grid_smooth_w=-1500.0,
                forecast_today_kwh=15.0, energy_needed_kwh=3.0,
            ),
            thr,
        )
        assert d.signal_switch_on is True
        assert d.boost_mode_on is False


# ---------------------------------------------------------------------------
# ROUTEUR: the night correction must survive until HC ends
# ---------------------------------------------------------------------------


class TestMorningFloorAgainstTheNightCorrection:
    """Whatever 01:00 declined for the sun, 03:30 must decline too — unless
    the projected tank falls under the comfort floor."""

    def _at(self, base_inputs, hour, minute, **kw):
        return replace(base_inputs, now=base_inputs.now.replace(
            hour=hour, minute=minute), **kw)

    def test_a_tank_left_for_the_sun_is_not_reheated_at_03h30(
        self, base_inputs, thr
    ):
        """46 °C → 44.75 °C at 06:00, 25 kWh forecast: below 48 °C but above
        comfort, so the sun gets it."""
        d = decide(
            self._at(base_inputs, 3, 30, is_hc=True, tank_middle_c=46.0,
                     forecast_tomorrow_kwh=25.0, energy_needed_kwh=2.0),
            thr,
        )
        assert d.signal_switch_on is False

    def test_same_tank_without_sun_is_reheated(self, base_inputs, thr):
        d = decide(
            self._at(base_inputs, 3, 30, is_hc=True, tank_middle_c=46.0,
                     forecast_tomorrow_kwh=5.0, energy_needed_kwh=2.0),
            thr,
        )
        assert (d.signal_switch_on, d.action) == (True, "hard_floor")

    def test_tomorrow_rouge_is_reheated_despite_sun(self, base_inputs, thr):
        d = decide(
            self._at(base_inputs, 3, 30, is_hc=True, tank_middle_c=46.0,
                     forecast_tomorrow_kwh=25.0, energy_needed_kwh=2.0,
                     tempo_next_color="Rouge"),
            thr,
        )
        assert d.signal_switch_on is True

    def test_the_comfort_floor_ignores_the_sky(self, base_inputs, thr):
        """43 °C → 41.75 °C at 06:00 < 42 °C: heat whatever the forecast."""
        d = decide(
            self._at(base_inputs, 3, 30, is_hc=True, tank_middle_c=43.0,
                     forecast_tomorrow_kwh=25.0, energy_needed_kwh=2.0),
            thr,
        )
        assert "confort" in d.reason

    def test_never_on_hp_grid_in_the_morning(self, base_inputs, thr):
        for hour, minute in ((6, 5), (6, 15), (6, 59)):
            d = decide(
                self._at(base_inputs, hour, minute, is_hc=False,
                         tank_middle_c=43.0, grid_smooth_w=300.0,
                         forecast_tomorrow_kwh=25.0, energy_needed_kwh=2.0),
                thr,
            )
            assert d.signal_switch_on is False, f"{hour:02d}:{minute:02d}"


class TestTheSurplusModelStaysWhereItBelongs:
    """A review caught the correction leaking into the preheat branch, where
    it made the heater run *more* at night — the opposite of the intent."""

    def _at(self, base_inputs, **kw):
        return replace(base_inputs, now=base_inputs.now.replace(hour=1, minute=0),
                       is_hc=True, **kw)

    @pytest.mark.parametrize("forecast", [25.0, 16.0, 13.0, 8.0])
    def test_an_already_warm_tank_is_never_topped_up_at_night(
        self, base_inputs, thr, forecast
    ):
        """50 °C is above every floor; only a forecast that cannot cover the
        need at all justifies spending off-peak on it, exactly as before."""
        d = decide(
            self._at(base_inputs, tank_middle_c=50.0, energy_needed_kwh=1.5,
                     forecast_tomorrow_kwh=forecast),
            thr,
        )
        assert d.signal_switch_on is False

    def test_but_a_forecast_that_cannot_cover_the_need_still_preheats(
        self, base_inputs, thr
    ):
        """The original branch, untouched: a big need against a poor day."""
        d = decide(
            self._at(base_inputs, tank_middle_c=50.0, energy_needed_kwh=6.0,
                     forecast_tomorrow_kwh=5.0),
            thr,
        )
        assert d.signal_switch_on is True
        assert "won't cover" in d.reason


# ----------------------------------------------------------------------------
# Daily solar boost (55 °C)
# ----------------------------------------------------------------------------


class TestDailyBoost:
    """Steady abundant surplus → boost once a day while middle ≤ 54 °C;
    again only if middle drops below 45 °C."""

    @staticmethod
    def _sunny(base, **kw):
        return replace(
            base, is_hc=False, grid_smooth_w=-2500.0,
            abundant_surplus_minutes=15.0, energy_needed_kwh=0.0, **kw,
        )

    def test_full_tank_starts_boost_cycle(self, base_inputs, thr):
        # 54 °C middle + idle is "full" for eco, but boost can still add 1 °C.
        d = decide(self._sunny(base_inputs, tank_middle_c=54.0), thr)
        assert (d.signal_switch_on, d.boost_mode_on) == (True, True)

    def test_transient_surplus_does_not_boost(self, base_inputs, thr):
        d = decide(
            replace(self._sunny(base_inputs), abundant_surplus_minutes=5.0), thr,
        )
        assert d.boost_mode_on is False

    def test_above_54_does_not_boost(self, base_inputs, thr):
        d = decide(self._sunny(base_inputs, tank_middle_c=54.2), thr)
        assert d.signal_switch_on is False

    def test_second_boost_blocked_above_45(self, base_inputs, thr):
        d = decide(self._sunny(base_inputs, tank_middle_c=50.0, boosts_today=1), thr)
        assert (d.signal_switch_on, d.boost_mode_on) == (True, False)

    def test_second_boost_allowed_below_45(self, base_inputs, thr):
        d = decide(self._sunny(base_inputs, tank_middle_c=44.0, boosts_today=1), thr)
        assert d.boost_mode_on is True

    def test_boost_cycle_not_cut_before_55(self, base_inputs, thr):
        # Appliance boosted, middle 54.2 °C, compressor not yet drawing.
        d = decide(
            self._sunny(base_inputs, tank_middle_c=54.2, boosts_today=1,
                        boost_currently_on=True, signal_currently_on=True,
                        signal_on_at=base_inputs.now - timedelta(minutes=2)),
            thr,
        )
        assert d.signal_switch_on is True

    def test_boost_cycle_released_at_55(self, base_inputs, thr):
        d = decide(
            self._sunny(base_inputs, tank_middle_c=54.8, boosts_today=1,
                        boost_currently_on=True, signal_currently_on=True,
                        signal_on_at=base_inputs.now - timedelta(minutes=90)),
            thr,
        )
        assert d.signal_switch_on is False

    def test_missing_middle_does_not_boost(self, base_inputs, thr):
        d = decide(self._sunny(base_inputs, tank_middle_c=None), thr)
        assert d.boost_mode_on is False

    def test_abundant_surplus_threshold(self, thr):
        # heater off: grid + 800 < -1200 ⇔ grid < -2000.
        assert abundant_surplus_for_boost(-2100.0, 0.0, thr) is True
        assert abundant_surplus_for_boost(-1900.0, 0.0, thr) is False


# ----------------------------------------------------------------------------
# ROUTEUR: the 12 kVA subscription
# ----------------------------------------------------------------------------


class TestSubscription:
    """06/12: a night cycle must not start on a meter already near 12 kVA
    (car, battery charge, clim)."""

    @staticmethod
    def _night(base_inputs, hour, minute=0, **kw):
        t = base_inputs.now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        base = dict(now=t, is_hc=True, tank_middle_c=41.0, energy_needed_kwh=2.0,
                    forecast_tomorrow_kwh=25.0)
        base.update(kw)
        return replace(base_inputs, **base)

    def test_a_crowded_meter_holds_the_start_back(self, base_inputs, thr):
        d = decide(self._night(base_inputs, 1, grid_import_w=10500.0), thr)
        assert (d.signal_switch_on, d.deferred is not None) == (False, True)

    def test_room_left_lets_it_start(self, base_inputs, thr):
        assert decide(self._night(base_inputs, 1, grid_import_w=6000.0), thr).signal_switch_on

    def test_an_unread_meter_does_not_block(self, base_inputs, thr):
        assert decide(self._night(base_inputs, 1, grid_import_w=None), thr).signal_switch_on

    def test_the_held_start_goes_once_room_returns(self, base_inputs, thr):
        held = decide(self._night(base_inputs, 1, grid_import_w=10500.0), thr).deferred
        d = decide(self._night(base_inputs, 2, 10, grid_import_w=5000.0, hc_deferred=held), thr)
        assert d.signal_switch_on is True

    def test_still_crowded_it_stays_held(self, base_inputs, thr):
        held = decide(self._night(base_inputs, 1, grid_import_w=10500.0), thr).deferred
        d = decide(self._night(base_inputs, 2, 10, grid_import_w=10500.0, hc_deferred=held), thr)
        assert d.deferred == held

    def test_past_04h00_a_held_start_is_dropped(self, base_inputs, thr):
        held = decide(self._night(base_inputs, 1, grid_import_w=10500.0), thr).deferred
        d = decide(self._night(base_inputs, 4, 10, grid_import_w=2000.0, hc_deferred=held), thr)
        assert d.signal_switch_on is False

    def test_a_held_start_from_22h30_may_go_after_midnight(self, base_inputs, thr):
        held = decide(self._night(base_inputs, 22, 30, tank_middle_c=30.0,
                                  energy_needed_kwh=5.0, grid_import_w=10500.0), thr).deferred
        assert held is not None
        d = decide(self._night(base_inputs, 0, 40, grid_import_w=3000.0, hc_deferred=held), thr)
        assert d.signal_switch_on is True


# ----------------------------------------------------------------------------
# ROUTEUR: a night cycle cut before its hold is restarted (08/12)
# ----------------------------------------------------------------------------


class TestNightRestart:
    """08/12, veille de Rouge: the end-of-cycle automation cut the 01:00 cycle
    after 40 min on a lone 9 W reading; nothing restarted it."""

    @staticmethod
    def _night(base_inputs, hour, minute=0, **kw):
        t = base_inputs.now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        base = dict(now=t, is_hc=True, tank_middle_c=43.0, energy_needed_kwh=2.0,
                    forecast_tomorrow_kwh=25.0, tempo_next_color="Rouge",
                    grid_import_w=2000.0)
        base.update(kw)
        return replace(base_inputs, **base)

    def _cut(self, base_inputs, thr):
        return decide(self._night(base_inputs, 1), thr)

    def test_a_cut_cycle_restarts(self, base_inputs, thr):
        d = decide(self._night(base_inputs, 1, 36, hc_rearm=self._cut(base_inputs, thr)), thr)
        assert d.signal_switch_on is True

    def test_the_restart_keeps_the_boost(self, base_inputs, thr):
        d = decide(self._night(base_inputs, 1, 36, hc_rearm=self._cut(base_inputs, thr)), thr)
        assert d.boost_mode_on is True

    def test_the_restart_says_so(self, base_inputs, thr):
        d = decide(self._night(base_inputs, 1, 36, hc_rearm=self._cut(base_inputs, thr)), thr)
        assert d.reason.startswith("relance")

    def test_no_restart_past_04h00(self, base_inputs, thr):
        d = decide(self._night(base_inputs, 4, 10, hc_rearm=self._cut(base_inputs, thr)), thr)
        assert d.signal_switch_on is False

    def test_no_restart_on_a_full_tank(self, base_inputs, thr):
        d = decide(self._night(base_inputs, 2, 0, tank_middle_c=54.0,
                               hc_rearm=self._cut(base_inputs, thr)), thr)
        assert d.signal_switch_on is False

    def test_the_subscription_still_applies(self, base_inputs, thr):
        d = decide(self._night(base_inputs, 1, 36, grid_import_w=10500.0,
                               hc_rearm=self._cut(base_inputs, thr)), thr)
        assert d.signal_switch_on is False

    def test_rouge_eve_at_03h30_boosts_below_the_comfort_floor(self, base_inputs, thr):
        d = decide(self._night(base_inputs, 3, 30, tank_middle_c=41.0), thr)
        assert (d.signal_switch_on, d.boost_mode_on) == (True, True)

    def test_rouge_eve_at_01h00_boosts_below_the_comfort_floor(self, base_inputs, thr):
        d = decide(self._night(base_inputs, 1, 0, tank_middle_c=41.0), thr)
        assert (d.signal_switch_on, d.boost_mode_on) == (True, True)


# ----------------------------------------------------------------------------
# ROUTEUR: holidays and the cleaner's morning
# ----------------------------------------------------------------------------


class TestHolidays:
    @staticmethod
    def _at(base, hour, minute=0, **changes):
        now = base.now.replace(hour=hour, minute=minute)
        return replace(base, now=now, is_hc=hour < 6 or hour >= 22, **changes)

    def test_away_the_heater_waits_for_the_sun(self, base_inputs, thr):
        d = decide(replace(base_inputs, vacation=True, grid_smooth_w=-300.0), thr)
        assert d.signal_switch_on is False

    def test_away_a_surplus_heats(self, base_inputs, thr):
        d = decide(replace(base_inputs, vacation=True, grid_smooth_w=-1500.0), thr)
        assert d.signal_switch_on and "vacances" in d.reason

    def test_away_no_night_top_up(self, base_inputs, thr):
        d = decide(self._at(base_inputs, 1, 0, vacation=True, tank_middle_c=38.0,
                            forecast_tomorrow_kwh=2.0), thr)
        assert d.signal_switch_on is False

    def test_a_hand_mode_outranks_the_holidays(self, base_inputs, thr):
        d = decide(replace(base_inputs, vacation=True, mode=MODE_HC_ONLY, is_hc=True,
                           energy_needed_kwh=2.0), thr)
        assert d.signal_switch_on is True

    def test_cleaner_morning_fills_at_01h00(self, base_inputs, thr):
        d = decide(self._at(base_inputs, 1, 0, tank_middle_c=49.0, cleaning_floor_c=50.0), thr)
        assert d.signal_switch_on and "ménage" in d.reason

    def test_cleaner_morning_fills_even_away(self, base_inputs, thr):
        d = decide(self._at(base_inputs, 1, 0, vacation=True, tank_middle_c=40.0,
                            cleaning_floor_c=50.0), thr)
        assert d.signal_switch_on and "ménage" in d.reason

    def test_cleaner_morning_at_03h30_reads_the_dawn(self, base_inputs, thr):
        """50.5 °C at 03:30 is ~49 °C at 06:00: filled."""
        d = decide(self._at(base_inputs, 3, 30, tank_middle_c=50.5, cleaning_floor_c=50.0), thr)
        assert d.signal_switch_on is True

    def test_cleaner_morning_hot_enough(self, base_inputs, thr):
        d = decide(self._at(base_inputs, 1, 0, tank_middle_c=52.0, cleaning_floor_c=50.0,
                            forecast_tomorrow_kwh=20.0), thr)
        assert d.signal_switch_on is False

    def test_cleaner_morning_away_on_a_rouge_eve(self, base_inputs, thr):
        """The Rouge eve's fill is not the holidays': the cleaner's still is."""
        d = decide(self._at(base_inputs, 1, 0, vacation=True, tank_middle_c=40.0,
                            cleaning_floor_c=50.0, tempo_next_color="Rouge"), thr)
        assert d.signal_switch_on and "ménage" in d.reason

    def test_away_no_rouge_eve_fill(self, base_inputs, thr):
        d = decide(self._at(base_inputs, 1, 0, vacation=True, tank_middle_c=40.0,
                            tempo_next_color="Rouge"), thr)
        assert d.signal_switch_on is False


class TestReturnFromHoliday:
    """The night before the return: hot water, by night or by the sun."""

    @staticmethod
    def _night(base, hour=1, minute=0, **changes):
        now = base.now.replace(hour=hour, minute=minute)
        return replace(base, **{"now": now, "is_hc": True, "returning": True,
                                "tank_middle_c": 38.0, "tempo_next_color": "Bleu", **changes})

    @pytest.mark.parametrize("hour, minute", [(22, 30), (1, 0), (3, 30)])
    def test_a_dull_day_is_filled_at_night(self, base_inputs, thr, hour, minute):
        d = decide(self._night(base_inputs, hour, minute), thr)
        assert d.signal_switch_on and "retour" in d.reason

    @pytest.mark.parametrize("hour, minute", [(22, 30), (1, 0), (3, 30)])
    def test_a_sunny_day_is_left_to_the_sun(self, base_inputs, thr, hour, minute):
        """Even below the comfort floor, and however cold outside."""
        d = decide(self._night(base_inputs, hour, minute, return_sun_fills=True,
                               outdoor_c=0.0, energy_needed_kwh=5.0), thr)
        assert d.signal_switch_on is False

    @pytest.mark.parametrize("colour", ["Rouge", None])
    def test_a_locked_sun_does_not_count(self, base_inputs, thr, colour):
        d = decide(self._night(base_inputs, return_sun_fills=True, tempo_next_color=colour), thr)
        assert d.signal_switch_on is True

    def test_a_tank_still_warm_waits_for_01h00(self, base_inputs, thr):
        d = decide(self._night(base_inputs, 22, 30, tank_middle_c=45.0), thr)
        assert d.signal_switch_on is False

    def test_a_hot_tank_waits(self, base_inputs, thr):
        assert decide(self._night(base_inputs, tank_middle_c=52.0), thr).signal_switch_on is False

    def test_the_cleaner_comes_first(self, base_inputs, thr):
        d = decide(self._night(base_inputs, return_sun_fills=True, cleaning_floor_c=50.0), thr)
        assert d.signal_switch_on and "ménage" in d.reason


class TestSunStartWithTheBatteryCharging:
    """09/12: started at 14:01 on 1.29 kWh of sun for a 2 h hold; the
    battery, at 46 %, finished it."""

    def _start(self, base_inputs, thr, usable, full):
        return decide(replace(base_inputs, grid_smooth_w=-1500.0, solar_usable_hold_kwh=usable,
                              battery_full=full), thr)

    def test_battery_charging_needs_the_whole_hold_and_a_margin(self, base_inputs, thr):
        hold = thr.heater_nominal_w * thr.signal_min_hold_minutes / 60 / 1000
        assert self._start(base_inputs, thr, hold * 0.99, False).signal_switch_on is False

    def test_battery_charging_with_ample_sun_starts(self, base_inputs, thr):
        hold = thr.heater_nominal_w * thr.signal_min_hold_minutes / 60 / 1000
        assert self._start(base_inputs, thr, hold * 1.4, False).signal_switch_on is True

    def test_battery_full_half_the_hold_is_enough(self, base_inputs, thr):
        hold = thr.heater_nominal_w * thr.signal_min_hold_minutes / 60 / 1000
        assert self._start(base_inputs, thr, hold * 0.6, True).signal_switch_on is True
