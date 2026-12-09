"""The clim and its rooms taught from history, replayed through the live models."""

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "custom_components" / "appliance_watch"))

import pytest  # noqa: E402
from logic.climate_model import HEAT  # noqa: E402
from logic.history_replay import HOURLY, Held, replay  # noqa: E402
from logic.zone_thermal import ZoneReading, reading_of  # noqa: E402

START = datetime(2026, 11, 2, 0, 0)
SALON = "climate.zone_control_salon"


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


# -------------------------------------------------------------------- held

def test_a_reading_holds_until_the_next():
    held = Held([(at(0), 1.0), (at(10), 2.0)])
    assert [held.at(at(m)) for m in (5, 10, 500)] == [1.0, 2.0, 2.0]


def test_nothing_before_the_first_reading():
    assert Held([(at(10), 1.0)]).at(at(5)) is None


def test_an_hourly_mean_holds_for_its_hour_only():
    held = Held([(at(0), 500.0)], HOURLY)
    assert [held.at(at(59)), held.at(at(60))] == [500.0, None]


# ----------------------------------------------------------------- reading

def test_a_thermostat_state_is_read_like_live():
    reading = reading_of("auto", {"temperature": 22, "current_temperature": "19.5",
                                  "hvac_action": "heating"})
    assert reading == ZoneReading(True, 22.0, 19.5, True)


def test_an_unknown_state_is_unread():
    assert reading_of("unavailable", {}).on is None


# ------------------------------------------------------------------ replay

def _heating_room(days: int) -> list:
    """Each morning 06:00–09:00 on, warming at 1.2 °C/h from 18 °C; off and
    drifting down at 0.3 °C/h the rest of the day (−0.1 per 20 min)."""
    series, temp = [], 19.0
    for minute in range(0, days * 1440, 5):
        hour = (minute // 60) % 24
        on = 6 <= hour < 9
        temp = min(temp + 0.1, 22.0) if on else max(temp - 0.025, 16.0)
        series.append((at(minute), ZoneReading(on, 22.0, round(temp, 1),
                                               on and temp < 22.0)))
    return series


def _replayed(days: int = 6, **extra):
    hours = days * 24
    return replay(START, START + timedelta(days=days),
                  outdoor=[[(at(0), 5.0)], [(at(0), 9.0)]],
                  mode=[(at(0), HEAT)],
                  zones={SALON: _heating_room(days)},
                  clim_w=[(at(60 * h), 1200.0 if 6 <= h % 24 < 9 else 100.0)
                          for h in range(hours)],
                  pv_w=[(at(60 * h), 0.0) for h in range(hours)], **extra)


def test_the_heating_speed_is_learned_from_history():
    assert _replayed().zones[SALON].rate_c_h(HEAT) == pytest.approx(1.2, rel=0.2)


def test_the_losses_are_learned_from_history():
    assert _replayed().zones[SALON].drift() is not None


def test_the_clim_hours_are_learned_from_hourly_means():
    model = _replayed().clim
    assert model.hour_w(HEAT, "semaine", 7) == pytest.approx(1200.0, rel=0.05)


def test_the_lowest_outdoor_probe_is_taken():
    # 1200 W at 15 degrees below 20 °C, from the 5 °C probe, not the 9 °C one.
    model = _replayed().clim
    assert model.hours["heure|heat|semaine|07"].degrees == pytest.approx(15.0)


def test_without_a_clim_meter_only_the_rooms_are_learned():
    done = replay(START, START + timedelta(days=2), outdoor=[[(at(0), 5.0)]],
                  mode=[(at(0), HEAT)], zones={SALON: _heating_room(2)})
    assert done.clim is None and done.zones[SALON].rate_c_h(HEAT) is not None


def test_a_missing_hour_of_the_meter_teaches_nothing():
    # Only the first hour has a mean: the next days are not taught 900 W.
    done = replay(START, START + timedelta(days=4), outdoor=[[(at(0), 5.0)]],
                  mode=[(at(0), HEAT)], zones={}, clim_w=[(at(0), 900.0)])
    assert list(done.clim.hours) == ["heure|heat|semaine|00"]


def test_a_dst_night_is_replayed_in_real_minutes():
    from zoneinfo import ZoneInfo
    paris = ZoneInfo("Europe/Paris")
    start = datetime(2026, 10, 25, 0, 0, tzinfo=paris)     # 25 h that night
    done = replay(start, start + timedelta(hours=6), outdoor=[], mode=[], zones={})
    assert done.minutes == 7 * 60
