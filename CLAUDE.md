# CLAUDE.md — ha-energy-pilot

Guidance for working in this repository.

## Shape

- `custom_components/appliance_watch/logic/` — **pure**: no `homeassistant`
  import anywhere under it. That is what lets the detection suite replay real
  traces under plain `pytest`, in milliseconds.
- everything above it is Home Assistant plumbing: state subscriptions, a 30 s
  clock tick, persistence, entities.

Put judgement in `logic/`, I/O in `coordinator.py`. If a rule needs `hass` to be
decided, it is in the wrong file.

## Thresholds are measurements, not preferences

Every default in `logic/detector.py` comes from a recorded trace, and the traces
are in `tests/fixtures/`. Changing a default without a trace to justify it is a
regression, and the guard tests at the end of `tests/test_detector.py` exist to
make that loud.

Re-record with `scripts/export_traces.py` (needs the token from `../claude-ha`).
The **negatives matter more than the positives**: the oven, the hob, the
garage's 180 W episodes and every wash replayed with the washer running are
what a naive detector gets wrong. `laundry` traces (`thinq_*`) carry ThinQ's
states next to the meter, and `tests/test_laundry.py` replays them in the
coordinator's order.

## The washer tells, the dryer is deduced

The washer (LG) reports itself through ThinQ: `logic/washer.py` follows it and
infers nothing. The laundry meter is the dryer's **only while the washer is
known to be idle** — ThinQ `unavailable` is "no answer", never "off", and no
dryer cycle opens on it. Do not bring back a power rule to tell the two apart:
a hot wash draws what the dryer draws, which is how a washer was named
"sèche-linge" on 19 Sept 2026.

## Starting a machine is an action, not a guess

`logic/solar_start.py` presses start on a real appliance. Every input must be
*known* — remote-start flag, washer status, an observed window of grid
readings — and a missing one means "do not start", never "assume it is fine".
Its thresholds are judged on what the sun **then actually gave**
(`realised_saving` in `tests/test_solar_start.py`), not on the estimate:
that is how a 15-minute window was shown to start into clouds.

## What survives a restart, and what must not

Persisted in `Store(hass, 1, f"{DOMAIN}.{entry_id}")`:

- learned fingerprints (durations, energies, rejected count);
- cumulative energy per watcher, last cycle duration/energy, last finish time;
- the solar-start switch.

**Deliberately not persisted: a cycle in flight.** After a restart the meter-read
detectors have no trace behind them, so they can neither confirm nor end a
cycle they did not see start — restoring one would leave a countdown running
for ever. The washer needs no persistence: ThinQ reports it running on the
first refresh, and its start is `ends_at - total`.

Also not persisted: rolling windows and hysteresis timers. They describe the
last few minutes; an hour later they are a lie.

**A restart must not change a plan** (audit of 09/12, `tests/test_restart.py`).
Tempo, Overkiz, the GX and the forecast load after us; on the first ticks:
- an unread off-peak sensor is read from the clock (22:00–06:00), never as
  peak: taken for peak, it cut a night cycle at 03:05 (not configured: no
  off-peak at all);
- an unread contactor holds the router, like an unread meter;
- our boost is kept while its entity is unread, for 30 min after a start,
  and cancelled once read;
- the router's night decisions (deferred, under way, to relaunch) are
  persisted for 2 h; the smoothed grid for 5 min;
- the GX keeps its setpoint over a stop or a reload (no release: two of the
  day's six writes per restart), the first PV reading is taken as it is, and
  an unread Tempo colour leaves the setpoint alone for 10 min after a start,
  when Rouge and Bleu would want different ones;
- the forecast curve is asked again every minute until it is read.

`_save_state()` is called on every finish, not only at the end of a cycle of the
main loop — most early returns never reach the bottom.

## A reading holds until the next one

That is true of these meters and of every window statistic here — and it cuts
both ways. A window covered by a single sample is *not* evidence: before
concluding anything from `Trace.mean`, check that the trace actually spans the
window. Skipping that check let a restart mid-burst confirm a cycle on one
reading.

## Reading sensors

`_read()` returns `None` for `unavailable`/`unknown`, never `0.0`, and
`residual_watts` propagates that as "no answer". A missing reading coerced to
zero inflates the residual by whatever that appliance was drawing, which is the
one failure mode that turns a dishwasher detector into an oven detector.

## Release

HACS only sees GitHub **releases**, not tags:

1. bump `manifest.json`
2. `git commit` + `git tag vX.Y.Z`
3. `gh release create vX.Y.Z --generate-notes`

## Solar router

`logic/router.py` allocates, `logic/loads/` holds the two ported brains
(deviations marked `ROUTEUR:`), `logic/router_state.py` their memory and
clocks; `solar_router.py` is the Home Assistant side. Its memory follows the
**real** contactor and pump whoever moved them, so observing and driving
share one state. It never acts while `memory.piloting` is false.

The upstream repos `ha-water-heater` and `ha-pool` may still move: port their
fixes into `logic/loads/` by three-way merge against the commit last ported
(`ha-water-heater` 83d50a8, `ha-pool` unchanged since the port).

## Battery and clim

`logic/battery.py` (usable energy, health, learned efficiencies, ceiling of
the day, balancing clock), `logic/climate_model.py`, `logic/night_need.py`,
`logic/energy_plan.py` (the night's order), `logic/battery_control.py` (grid
setpoint, charge slot, the meter behind a battery), `logic/day_heat.py` (the
heater's day cycle on sun + battery); `battery_manager.py` is the Home
Assistant side: `observe()` before the router, `process()` after it.

It writes only while « Pilotage batterie » is on, and only two things: the
GX's grid setpoint and one scheduled-charge slot. Both must stay safe if
Home Assistant dies — a bounded setpoint, a slot the GX ends by itself (armed at its latest
start, so a death before that skips the night). Do
not add a lever that needs Home Assistant to undo it (force charge, min SoC).
An unknown Tempo colour, an unread SoC or any alarm not read as `no_alarm`
gives `auto`, the relaxed setpoint and no assisted heat.

Every write to the GX is a write to its flash: read first, write on
difference, through `WriteBudget`.

`sensor.load` is grid + PV: the battery's AC power is taken off the residual
and off the router's grid (`router_grid_w`). With an external current sensor
the MultiPlus's "AC input power" is the *grid* and "AC output" the house: the
battery is input − output, neither alone (verified 4 Dec 2026: in 50 W, out
1 932 W, DC −2 017 W). The GX's DC counters fall back to 0 on reconnection.

`logic/pool_need.py` holds the winter pump to its daily need when a battery
stores; `PUMP_W` v1/v2 are metered values — a trace before changing them.
Short cycles run on the Atlantic's boost alone: on once, off once
(`WaterMemory.boost_until`) — never recompute it mid-cycle.
The need constants in `day_heat.py` (kWh per °C) are measurements like the
detector's: 101 heater cycles, Sept-Dec 2026.
