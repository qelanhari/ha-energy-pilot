"""Driving the zones: what is written, and what is left alone."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from logic.clim_drive import (AUTO, OFF, Setting, ZoneMemory, ZoneView, decide,
                              resume, retake, wanted_setting, wrote)

TZ = ZoneInfo("Europe/Paris")
T0 = datetime(2026, 12, 10, 7, 0, tzinfo=TZ)
SALON = "climate.zone_control_salon"


def view(shown: Setting | None, wanted: float | None, **kw) -> ZoneView:
    return ZoneView(SALON, shown=shown, wanted=wanted,
                    next_change=kw.pop("next_change", T0 + timedelta(hours=8)), **kw)


def write(memory: ZoneMemory, v: ZoneView, at: datetime) -> Setting | None:
    setting, _ = decide(memory, v, at)
    if setting is not None:
        wrote(memory, v, setting, at)
    return setting


def test_a_new_setpoint_is_written() -> None:
    assert write(ZoneMemory(), view(Setting(AUTO, 19), 22), T0) == Setting(AUTO, 22)


def test_a_zone_already_right_is_left_alone() -> None:
    assert write(ZoneMemory(), view(Setting(AUTO, 22), 22), T0) is None


def test_below_the_zones_minimum_is_off() -> None:
    assert wanted_setting(view(None, 12)) == Setting(OFF)


def test_a_setpoint_is_rounded_to_the_half_degree() -> None:
    assert wanted_setting(view(None, 21.3)).target_c == 21.5


def test_off_is_written_when_the_plan_stops() -> None:
    assert write(ZoneMemory(), view(Setting(AUTO, 22), None), T0) == Setting(OFF)


def test_the_overkiz_echo_of_our_write_is_no_override() -> None:
    memory = ZoneMemory()
    write(memory, view(Setting(AUTO, 19), 22), T0)
    decide(memory, view(Setting(AUTO, 22), 22), T0 + timedelta(minutes=1))
    assert memory.override_until is None


def test_a_change_by_hand_is_kept_until_the_next_transition() -> None:
    memory = ZoneMemory()
    decide(memory, view(Setting(AUTO, 22), 22), T0)
    setting, why = decide(memory, view(Setting(AUTO, 24), 22,
                                       next_change=T0 + timedelta(hours=2)),
                          T0 + timedelta(minutes=15))
    assert (setting, why) == (None, "dérogation jusqu'à 09:00")


def test_an_override_lasts_four_hours_at_most() -> None:
    memory = ZoneMemory()
    decide(memory, view(Setting(AUTO, 22), 22), T0)
    decide(memory, view(Setting(AUTO, 24), 22), T0)
    assert memory.override_until == T0 + timedelta(hours=4)


def test_the_plan_returns_after_the_override() -> None:
    memory = ZoneMemory()
    decide(memory, view(Setting(AUTO, 22), 22), T0)
    decide(memory, view(Setting(AUTO, 24), 22), T0)
    assert write(memory, view(Setting(AUTO, 24), 22), T0 + timedelta(hours=4)) == Setting(AUTO, 22)


def test_everyone_leaving_ends_the_override() -> None:
    memory = ZoneMemory()
    decide(memory, view(Setting(AUTO, 22), 22), T0)
    decide(memory, view(Setting(AUTO, 24), 19), T0)
    setting, _ = decide(memory, view(Setting(AUTO, 24), 19), T0 + timedelta(minutes=5),
                        house_emptied=True)
    assert setting == Setting(AUTO, 19)


def test_a_zone_turned_on_from_afar_is_kept() -> None:
    memory = ZoneMemory()
    decide(memory, view(Setting(AUTO, 19), 19), T0)
    setting, _ = decide(memory, view(Setting(AUTO, 22), 19), T0 + timedelta(minutes=5))
    assert setting is None


def test_resume_ends_the_override() -> None:
    memory = ZoneMemory(override_until=T0 + timedelta(hours=3))
    assert resume(memory).override_until is None


def test_a_write_that_did_not_hold_is_retried_not_taken_for_an_override() -> None:
    memory = ZoneMemory()
    write(memory, view(Setting(AUTO, 19), 22), T0)
    decide(memory, view(Setting(AUTO, 22), 22), T0 + timedelta(minutes=1))  # optimistic
    later = T0 + timedelta(minutes=6)
    assert write(memory, view(Setting(AUTO, 19), 22), later) == Setting(AUTO, 22)


def test_nothing_is_decided_while_a_write_settles() -> None:
    memory = ZoneMemory()
    write(memory, view(Setting(AUTO, 19), 22), T0)
    assert decide(memory, view(Setting(AUTO, 19), 21), T0 + timedelta(minutes=2))[1] == "écriture en cours"


def test_an_open_window_is_never_heated() -> None:
    assert decide(ZoneMemory(), view(Setting(OFF), 22, window_open=True), T0)[1] == "fenêtre ouverte"


def test_airing_turns_a_heating_zone_off_whatever_the_gap() -> None:
    """29 Dec: the bedroom preheated at 8:30, its window opened at 8:42."""
    memory = ZoneMemory()
    write(memory, view(Setting(OFF), 18), T0)
    aired = view(Setting(AUTO, 18), 18, window_open=True, cut=True)
    assert write(memory, aired, T0 + timedelta(minutes=12)) == Setting(OFF)


def test_an_open_window_alone_does_not_cut() -> None:
    assert write(ZoneMemory(), view(Setting(AUTO, 18), 18, window_open=True), T0) is None


def test_airing_waits_for_a_write_to_settle() -> None:
    memory = ZoneMemory()
    write(memory, view(Setting(OFF), 18), T0)
    aired = view(Setting(AUTO, 18), 18, window_open=True, cut=True)
    assert write(memory, aired, T0 + timedelta(minutes=2)) is None


def test_the_cut_is_no_override_and_the_zone_comes_back() -> None:
    memory = ZoneMemory()
    write(memory, view(Setting(AUTO, 18), 18, window_open=True, cut=True), T0)
    closed = view(Setting(OFF), 18)
    assert decide(memory, closed, T0 + timedelta(minutes=20))[1] == "marche/arrêt trop récent"
    assert write(memory, closed, T0 + timedelta(minutes=30)) == Setting(AUTO, 18)


def test_a_zone_already_off_is_not_written_while_aired() -> None:
    assert write(ZoneMemory(), view(Setting(OFF), 18, window_open=True, cut=True), T0) is None


def test_a_zone_off_is_not_turned_on_before_its_windows_are_read() -> None:
    assert write(ZoneMemory(), view(Setting(OFF), 18, blind=True), T0) is None


def test_a_zone_on_is_still_adjusted_before_its_windows_are_read() -> None:
    assert write(ZoneMemory(), view(Setting(AUTO, 22), 18, blind=True), T0) == Setting(AUTO, 18)


def test_the_window_automation_cutting_the_zone_is_no_override() -> None:
    memory = ZoneMemory()
    decide(memory, view(Setting(AUTO, 22), 22), T0)
    decide(memory, view(Setting(OFF), 22, window_open=True), T0 + timedelta(minutes=8))
    assert memory.override_until is None


def test_the_zone_comes_back_once_the_window_closes() -> None:
    memory = ZoneMemory()
    decide(memory, view(Setting(AUTO, 22), 22), T0)
    decide(memory, view(Setting(OFF), 22, window_open=True), T0 + timedelta(minutes=8))
    assert write(memory, view(Setting(OFF), 22), T0 + timedelta(minutes=20)) == Setting(AUTO, 22)


def test_on_off_waits_thirty_minutes() -> None:
    memory = ZoneMemory()
    write(memory, view(Setting(OFF), 22), T0)
    decide(memory, view(Setting(AUTO, 22), 22), T0 + timedelta(minutes=1))
    assert decide(memory, view(Setting(AUTO, 22), None),
                  T0 + timedelta(minutes=10))[1] == "marche/arrêt trop récent"


def test_six_writes_an_hour_at_most() -> None:
    memory = ZoneMemory()
    at = T0
    for target in (20, 21, 20, 21, 20, 21):
        shown = memory.written or Setting(AUTO, 19)
        decide(memory, view(shown, None), at)
        assert write(memory, view(shown, target), at) is not None
        at += timedelta(minutes=6)
    assert decide(memory, view(memory.written, 22), at)[1] == "trop d'écritures cette heure"


def test_an_unread_zone_is_not_written() -> None:
    assert decide(ZoneMemory(), view(None, 22), T0)[1] == "zone illisible"


def test_a_change_made_while_paused_is_no_override() -> None:
    memory = ZoneMemory()
    decide(memory, view(Setting(AUTO, 22), 22), T0)
    memory = retake(memory)
    assert write(memory, view(Setting(AUTO, 20), 22), T0 + timedelta(hours=2)) == Setting(AUTO, 22)


def test_retaking_a_zone_keeps_the_on_off_gap() -> None:
    memory = ZoneMemory()
    write(memory, view(Setting(AUTO, 22), None), T0)
    assert retake(memory).toggled_at == T0
