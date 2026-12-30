"""A restart must not change a plan: replays of the restart audit (09/12).

Each case reloads the entry with an input still unread, as when Tempo,
Overkiz or the forecast load after us, and checks nothing is done on it.
"""

from datetime import timedelta

import pytest

pytest.importorskip("pytest_homeassistant")

from homeassistant.util import dt as dt_util  # noqa: E402

from custom_components.appliance_watch.const import DOMAIN
from test_battery_setup import (BATTERY, DRIVEN, SETPOINT, battery_of, battery_ok, charge,
                                ess_as_found, on_holiday, speeds, with_time, written)
from test_router_setup import (BOOST, CONTACTOR, HC, HEATER, MIDDLE, POOL_WATER, ROUTER,
                               SPEED, TEMPO, drive, mocked, run, sunny_noon)
from test_setup import GRID, power, setup_entry


async def _reload(hass, entry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def _night_cycle_cut(hass, freezer, hc_state: str, tempo_state: str) -> list:
    """A cycle started at 01:00, restarted at 03:05 past its 2 h hold."""
    await hass.config.async_set_time_zone("Europe/Paris")
    freezer.move_to("2026-12-10 02:05:00+00:00")
    sunny_noon(hass, export_w=-1500)                # the heater draws on the grid
    hass.states.async_set("sun.sun", "below_horizon")
    hass.states.async_set(HC, "on")
    hass.states.async_set(CONTACTOR, "on")
    power(hass, HEATER, 700)
    hass.states.async_set(MIDDLE, "49")
    hass.states.async_set(POOL_WATER, "12")
    _, turn_off, _ = await mocked(hass)
    entry = await setup_entry(hass, ROUTER)
    await drive(hass, entry)
    await run(hass, freezer, minutes=1)
    router = hass.data[DOMAIN][entry.entry_id].router
    router.memory.water.signal_on_at = dt_util.utcnow() - timedelta(minutes=126)
    router.memory.water.last_switch_change_at = router.memory.water.signal_on_at
    turn_off.clear()
    hass.states.async_set(HC, hc_state)
    hass.states.async_set(TEMPO, tempo_state)
    await _reload(hass, entry)
    await run(hass, freezer, minutes=1)
    return [call for call in turn_off if call.data["entity_id"] == CONTACTOR]


async def test_an_unread_off_peak_sensor_does_not_cut_a_night_cycle(hass, freezer):
    assert await _night_cycle_cut(hass, freezer, "unavailable", "unavailable") == []


async def test_an_unread_off_peak_sensor_alone_does_not_cut_it_either(hass, freezer):
    assert await _night_cycle_cut(hass, freezer, "unavailable", "Bleu") == []


async def test_the_winter_top_up_goes_on_with_the_off_peak_unread(hass, freezer):
    await hass.config.async_set_time_zone("Europe/Paris")
    freezer.move_to("2026-12-10 02:50:00+00:00")   # 03:50
    sunny_noon(hass, export_w=-300)
    hass.states.async_set(SPEED, "0")
    hass.states.async_set(POOL_WATER, "12")
    hass.states.async_set(HC, "on")
    hass.states.async_set("sun.sun", "below_horizon")
    _, _, set_value = await mocked(hass)
    entry = await setup_entry(hass, ROUTER)
    await drive(hass, entry)
    await run(hass, freezer, minutes=30)            # the top-up under way at 04:20
    before = written(set_value, SPEED)
    hass.states.async_set(HC, "unavailable")
    await _reload(hass, entry)
    await run(hass, freezer, minutes=6)
    assert 0.0 not in written(set_value, SPEED)[len(before):]


async def test_our_boost_is_kept_while_its_entity_is_unread(hass, freezer):
    freezer.move_to("2026-07-15 10:00:00+00:00")
    sunny_noon(hass, export_w=0)
    _, _, set_value = await mocked(hass)
    entry = await setup_entry(hass, ROUTER)
    router = hass.data[DOMAIN][entry.entry_id].router
    await drive(hass, entry)
    router.memory.water.boost_requested = True
    router.memory.water.boost_until = dt_util.utcnow() - timedelta(minutes=1)
    hass.states.async_set(BOOST, "unavailable")
    await run(hass, freezer, minutes=1)
    hass.states.async_set(BOOST, "1")               # Overkiz is back: still ours to cancel
    await run(hass, freezer, minutes=3)
    assert written(set_value, BOOST) == [0.0]


async def test_a_stale_smoothed_grid_is_not_trusted_after_a_long_stop(hass, freezer):
    freezer.move_to("2026-07-15 10:00:00+00:00")
    sunny_noon(hass, export_w=0)
    turn_on, _, _ = await mocked(hass)
    entry = await setup_entry(hass, ROUTER)
    await drive(hass, entry)
    await run(hass, freezer, minutes=2)
    router = hass.data[DOMAIN][entry.entry_id].router
    router.memory.grid_smooth_w = -2500.0           # stored before a long stop
    await router.async_flush()
    await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(timedelta(hours=1))
    power(hass, GRID, 300)                          # importing now
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [call for call in turn_on if call.data["entity_id"] == CONTACTOR] == []


async def test_an_evening_restart_with_tempo_unread_spends_no_gx_write(hass, freezer):
    await hass.config.async_set_time_zone("Europe/Paris")
    freezer.move_to("2026-12-09 18:00:00+00:00")   # 19:00, Bleu peak, dark
    sunny_noon(hass, export_w=-800)
    hass.states.async_set("sun.sun", "below_horizon")
    battery_ok(hass)
    ess_as_found(hass, pv_w=0)
    _, _, set_value = await with_time(hass)
    hass.states.async_set(TEMPO, "unavailable")
    entry = await setup_entry(hass, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)
    await run(hass, freezer, minutes=1)
    hass.states.async_set(TEMPO, "Bleu")
    await run(hass, freezer, minutes=8)
    assert written(set_value, SETPOINT) == []


async def test_without_an_off_peak_sensor_the_night_is_not_off_peak(hass, freezer):
    from custom_components.appliance_watch.const import CONF_TEMPO_HC
    await hass.config.async_set_time_zone("Europe/Paris")
    freezer.move_to("2026-12-10 02:00:00+00:00")   # 03:00
    sunny_noon(hass, export_w=-300)
    entry = await setup_entry(hass, {k: v for k, v in ROUTER.items() if k != CONF_TEMPO_HC})
    await run(hass, freezer, minutes=1)
    assert hass.data[DOMAIN][entry.entry_id].router.is_hc(dt_util.now()) is False


async def test_in_full_sun_an_unread_colour_does_not_delay_the_setpoint(hass, freezer):
    freezer.move_to("2026-07-15 10:00:00+00:00")
    sunny_noon(hass)
    battery_ok(hass)
    ess_as_found(hass, pv_w=2000)
    hass.states.async_set(TEMPO, "unavailable")
    _, _, set_value = await with_time(hass)
    entry = await setup_entry(hass, DRIVEN)
    await battery_of(hass, entry).async_set_driving(True)
    await run(hass, freezer, minutes=1)
    assert written(set_value, SETPOINT) == [-50.0]


async def test_a_holiday_stir_under_way_is_judged_on_the_same_meter_after_a_restart(
        hass, freezer):
    """The meter without the battery is stored with its warm-up: the pump is
    neither cut nor left unjudged for five minutes."""
    coordinator, turn_on, set_value = await on_holiday(hass, freezer, ROUTER | BATTERY)
    await run(hass, freezer, minutes=6)
    charge(hass, 570)                               # v2 runs off the charge
    await run(hass, freezer, minutes=10)
    assert speeds(set_value) == [2.0]

    await _reload(hass, coordinator.entry)
    await run(hass, freezer, minutes=1)
    router = hass.data[DOMAIN][coordinator.entry.entry_id].router
    assert router.vacation is True
    assert router.allocation.grid_for_pool_w == pytest.approx(-615.0, abs=5.0)
    assert speeds(set_value) == [2.0]
    assert CONTACTOR not in [call.data["entity_id"] for call in turn_on]
