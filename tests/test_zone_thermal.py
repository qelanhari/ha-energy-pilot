"""Each room's losses, sun and speed, learned from its own thermostat."""

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.zone_thermal import (  # noqa: E402
    COOL,
    FREE,
    HEAT,
    ZoneReading,
    ZoneThermal,
    kind_of,
    thermal_as_dict,
    thermal_from_dict,
)

START = datetime(2026, 12, 7, 8, 0)
STEP_S = 300


def _run(zone, minutes, *, on, setpoint=22.0, temp0=18.0, rate_c_h=0.0,
         outdoor=lambda t: 5.0, pv=lambda t: 0.0, mode=HEAT, start=START):
    """Feed ``minutes`` of a room changing at ``rate_c_h``; return the end time and temp."""
    at, temp = start, temp0
    zone.feed(at, ZoneReading(on, setpoint, temp), outdoor(temp), pv(at), mode, 0)
    for _ in range(minutes * 60 // STEP_S):
        at += timedelta(seconds=STEP_S)
        temp += rate_c_h(temp, at) * STEP_S / 3600 if callable(rate_c_h) else \
            rate_c_h * STEP_S / 3600
        zone.feed(at, ZoneReading(on, setpoint, temp), outdoor(temp), pv(at), mode, STEP_S)
    return at, temp


# ------------------------------------------------------------------- kinds


def test_an_off_zone_drifts():
    assert kind_of(ZoneReading(False, 22.0, 18.0), HEAT) == FREE


def test_an_on_zone_below_its_setpoint_heats():
    assert kind_of(ZoneReading(True, 22.0, 18.0), HEAT) == HEAT


def test_an_on_zone_at_its_setpoint_teaches_nothing():
    assert kind_of(ZoneReading(True, 22.0, 21.8), HEAT) is None


def test_an_on_zone_above_its_setpoint_cools_in_summer():
    assert kind_of(ZoneReading(True, 26.0, 29.0), COOL) == COOL


def test_an_unread_zone_teaches_nothing():
    assert kind_of(ZoneReading(None, 22.0, 18.0), HEAT) is None


# ------------------------------------------------------------- heating speed


def test_the_heating_speed_is_learned():
    zone = ZoneThermal()
    _run(zone, 120, on=True, temp0=15.0, setpoint=30.0, rate_c_h=1.5)
    assert zone.rate_c_h(HEAT) == pytest.approx(1.5)


def test_one_window_is_not_a_speed():
    zone = ZoneThermal()
    _run(zone, 30, on=True, temp0=15.0, setpoint=30.0, rate_c_h=1.5)
    assert zone.rate_c_h(HEAT) is None


def test_the_lead_time_follows_the_speed():
    zone = ZoneThermal()
    _run(zone, 120, on=True, temp0=15.0, setpoint=30.0, rate_c_h=2.0)
    assert zone.lead_time(18.0, 19.0, HEAT) == timedelta(minutes=30)


def test_no_lead_time_once_there():
    assert ZoneThermal().lead_time(19.5, 19.0, HEAT) == timedelta(0)


def test_no_lead_time_without_a_speed():
    assert ZoneThermal().lead_time(17.0, 19.0, HEAT) is None


def test_a_jump_is_a_glitch_not_a_speed():
    zone = ZoneThermal()
    _run(zone, 120, on=True, temp0=0.0, setpoint=40.0, rate_c_h=10.0)
    assert zone.rates == {}


# ----------------------------------------------------------- drift and sun


def _drift(a, b, hours=20, sunny=lambda h: h % 2 == 0):
    """Off for ``hours``, alternating sun, the room following a·(out−in) + b·PV."""
    zone, at, temp = ZoneThermal(), START, 18.0
    for h in range(hours):
        pv_w = 2000.0 if sunny(h) else 0.0
        at, temp = _run(zone, 60, on=False, temp0=temp, start=at,
                        rate_c_h=lambda t, _, pv_w=pv_w: a * (5.0 - t) + b * pv_w / 1000,
                        pv=lambda _, pv_w=pv_w: pv_w)
    return zone


def test_the_losses_are_learned():
    assert _drift(0.1, 0.5).drift()[0] == pytest.approx(0.1, abs=0.02)


def test_the_sun_is_learned():
    assert _drift(0.1, 0.5).drift()[1] == pytest.approx(0.5, abs=0.1)


def test_without_sun_the_losses_alone():
    assert _drift(0.1, 0.0, sunny=lambda h: False).drift() == pytest.approx((0.1, 0.0), abs=0.02)


def test_a_few_hours_are_not_a_drift():
    assert _drift(0.1, 0.5, hours=5).drift() is None


def test_a_switched_on_zone_ends_the_drift_window():
    zone = ZoneThermal()
    _run(zone, 40, on=False, temp0=18.0, rate_c_h=-0.3)
    _run(zone, 30, on=True, temp0=17.8, setpoint=22.0, start=START + timedelta(minutes=40))
    assert zone.free_samples == 0


# ------------------------------------------------------------ persistence


def test_what_is_learned_survives_a_restart():
    zone = _drift(0.1, 0.5)
    _run(zone, 120, on=True, temp0=15.0, setpoint=30.0, rate_c_h=1.5)
    again = thermal_from_dict(thermal_as_dict(zone))
    assert (again.drift(), again.rate_c_h(HEAT)) == (zone.drift(), zone.rate_c_h(HEAT))


def test_an_unreadable_store_is_a_blank_zone():
    assert thermal_from_dict({"libre": "bad"}).free_samples == 0


# ------------------------------------------------------ what the review asked


def test_an_idle_zone_is_not_heating():
    # ha-atlantic: hvac_action idle when the zone's vent is closed.
    assert kind_of(ZoneReading(True, 22.0, 18.0, conditioning=False), HEAT) is None


def test_a_lost_reading_teaches_nothing():
    zone = ZoneThermal()
    _run(zone, 50, on=False, temp0=18.0, rate_c_h=-0.3)
    zone.feed(START + timedelta(minutes=55), ZoneReading(None, None, None), 5.0, 0.0, HEAT, 300)
    assert zone.free_samples == 0


def test_a_thermostat_read_to_a_tenth_still_gives_its_speed():
    zone, at, exact = ZoneThermal(), START, 15.0
    for _ in range(24):
        at += timedelta(seconds=STEP_S)
        exact += 1.5 * STEP_S / 3600
        zone.feed(at, ZoneReading(True, 30.0, round(exact, 1)), 5.0, 0.0, HEAT, STEP_S)
    assert zone.rate_c_h(HEAT) == pytest.approx(1.5, abs=0.2)


def test_a_quick_recovery_counts():
    zone = ZoneThermal()
    for n in range(3):
        start = START + timedelta(hours=n)
        # 18 → 19 °C in under 15 min: at its setpoint less the margin, the window closes.
        _run(zone, 15, on=True, temp0=18.0, setpoint=19.5, rate_c_h=4.2, start=start)
    assert zone.rate_c_h(HEAT) is not None


def test_a_store_with_an_empty_speed_is_a_blank_zone():
    assert thermal_from_dict({"vitesse": {"heat": []}}).rates == {}
