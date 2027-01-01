# Home Energy Pilot

Home Assistant integration that follows a dishwasher, a washing machine and a
tumble dryer, exposes the discrete states an iOS Live Activity needs, and
routes the solar surplus — to those machines first, then the water heater,
then the pool pump.

Its domain is still `appliance_watch`, the integration's first name: renaming
a domain would orphan the config entry and every entity id.

It exists for the situations the usual "appliance finished" blueprints do not
handle:

- **an appliance nothing measures at all.** The dishwasher is read from the
  house's unmetered consumption — total draw minus every metered appliance —
  where it sits right next to the oven.
- **two appliances behind one meter.** The washer and the dryer share a single
  Shelly. The washer — an LG — reports itself through **LG ThinQ**, so whatever
  the meter sees while the washer is idle is the dryer.

## What it creates

Three devices, *Lave-vaisselle*, *Lave-linge* and *Sèche-linge*, each with:

| Entity | Use |
|---|---|
| `binary_sensor.*_en_marche` | the trigger for a Live Activity — a discrete transition, never a power sensor |
| `sensor.*_etat` | `veille` / `en_cours` / `termine` |
| `sensor.*_phase` | dishwasher only: `veille` / `chauffe` / `cycle` / `termine` |
| `sensor.*_chauffes` | dishwasher only: heating phases so far, with the learned total as an attribute |
| `sensor.*_etape` | washer only: the stage ThinQ reports — `lavage`, `rincage`, `essorage`, `pause`… |
| `sensor.*_temps_restant` | minutes — feeds `when`. The washer's is ThinQ's own; the others come from the learned duration |
| `sensor.*_fin_prevue` | timestamp of the expected end |
| `sensor.*_progression` | percent — feeds `progress` |
| `sensor.*_puissance` | estimated draw, for a tile or a message |
| `sensor.*_energie` | kWh, `total_increasing` → shows up in the Energy dashboard |
| `sensor.*_debut`, `*_fin`, `*_duree_dernier_cycle`, `*_energie_dernier_cycle` | history |
| `sensor.*_cycles_appris` | dishwasher and dryer: cycles learned from |
| `sensor.lave_vaisselle_conso_non_mesuree` | the residual itself — the number to look at when a cycle is missed or invented |
| `button.seche_linge_oublier_empreintes` | throw away what was learned |
| `switch.lave_linge_depart_solaire` | let the sun start the washer once it is armed — on by default |
| `binary_sensor.lave_linge_attente_soleil` | armed and waiting; attributes give the surplus held, the saving a start now would make, the bar it is held to and why |
| `sensor.lave_linge_depart_prevu` | when the armed washer should start, read off the solar forecast: the first hour that meets the bar, else the best hour; attributes `heure` (« 13:00 », « demain 13:00 ») and `economie_prevue_pct`. Theoretical — the start itself follows the export actually held |
| `binary_sensor.lave_linge_smartthinq_probleme` | problem: SmartThinQ no longer reaches LG — a refused login in its log (cleared by its « reconnected »), its entry not loaded, or its remote-start button no longer provided (only restored from the registry: a login refused at HA's start, logged before this listens, while the entry still says loaded). Its remote-start button cannot tell: it is unavailable whenever the washer is off. SmartThinQ is also polled every 8 h so that its session is never left idle for days |

Entity *ids* follow the Home Assistant UI language — an English instance gets
`binary_sensor.lave_linge_running` for the row above. The unique ids, and the
translation keys, do not move.

Every cycle fires an `appliance_watch_cycle` event (`watcher`, `kind`,
`appliance`, `reason`); `kind` is `started`, `finished` or `cancelled`.

## How it decides

Nothing here is a round number picked by hand: the thresholds come from six days
of recorded traces, and those traces are the test suite (`tests/fixtures/`).

### Dishwasher — a step, not a level

| | measured |
|---|---|
| Dishwasher heating | **+1 940 … 2 015 W** above the ambient base, flat, 4 to 14 minutes at a time |
| Oven | +2 150 … 2 230 W |
| Hob | 2 400-3 700 W, toggling every minute |
| Ambient unmetered base | median 227 W, above 600 W only 6.9 % of the time |

The band kept is **1 850 – 2 080 W of *step*** above a rolling baseline, held
**4 unbroken minutes**. Working on the step rather than the absolute level is
what makes it survive a noisy base: an unusually high base yields a *missed*
cycle, never a false one.

Over five days that filter caught the three real cycles — 13:42, 17:00, and one
at 01:42 on off-peak hours — and nothing else.

Two traps the traces revealed, both handled:

- the **opening burst alternates heating and pumping**, and on one cycle never
  held four unbroken minutes; the plateau that proved the cycle came twenty
  minutes later. The start is therefore back-dated to the first heating.
- **silence does not mean finished**: this dishwasher goes 42 minutes between
  two heating phases, and its final dry draws nothing. The expected duration
  carries the cycle; a late heating extends it.

### Washer — as LG ThinQ reports it

Nothing is inferred. A ThinQ status of `running`, `rinsing`, `spinning`…
opens the cycle, `end` or `power_off` closes it. A `pause`, a `rinse_hold` or
an `error` keeps it open: the drum is still full. Weighing (`detecting`)
alone opens nothing: a delayed start weighs too, then goes `reserved` — on
12 Dec that read as a wash started and over within 45 s. The stage after it
opens the cycle, dated from the weighing.

- **The start is the machine's**, not the moment Home Assistant heard of it:
  predicted end minus programme length. That is what recovers it after a
  restart mid-cycle — unlike the meter-read machines, the washer *is* restored
  — or behind a slow cloud. On 3 Oct ThinQ came up half an hour into a wash
  and dated it 17:21:13; the meter had risen at 17:18:54, for the load sensing.
- ThinQ publishes the status a few milliseconds before the predicted end and
  the length, so the start is corrected on the update after it.
- **Unless the start was seen**: `detecting` straight from an idle status. The
  plan may then date it at most 10 minutes earlier. On 30 Oct the armed
  preview, read before the start, put it 33 minutes early, then ThinQ ended
  the wash at 15:10 instead of 16:10 — 1 h 25 left, read as 25 min. Dated
  right, that end cuts the programme short and its length answers instead.
- The remaining time and the end follow ThinQ's revisions — a few minutes
  either way over the cycle.
- The energy is read off the laundry meter, except while the dryer runs too:
  the meter cannot split them, and the dryer gets the whole reading.
- `unavailable` is "no answer", never "off": a cycle already open stays open.

### Dryer — the laundry meter, when the washer is idle

| | measured |
|---|---|
| Dryer | 1 871-2 206 W in repeated plateaus across the whole cycle, 8.2 min apart. 60-70 min |
| Standby | 30 W, brief 75 W blips — **and 15-minute episodes at ~180 W** |
| Freezer (same circuit) | ~120 W running, **surging to 1.5-2 kW on every compressor start** |

- A rise above 100 W only *arms* a cycle; it is confirmed by a burst above
  1 500 W **held for twenty seconds**, within ten minutes of arming. The 180 W
  episodes — five in six days — arm and expire without ever confirming. The
  freezer's inrush never reaches the state stream at all — the meter averages
  it away.
- **Only while ThinQ says the washer is idle.** A hot wash draws exactly what
  the dryer draws; telling them apart by power is the mistake that named a
  washer "sèche-linge" on 19 Sept. If ThinQ has no answer, no dryer cycle
  opens: a missed dryer beats a washer named a dryer.
- ThinQ can lag the meter. A dryer cycle opened less than **5 minutes** before
  the washer's own start was the washer's opening burst, and is withdrawn
  (`cancelled`).
- The cycle is dated from the rise, not from the burst.
- It closes after **six minutes** of silence — not one: measured dead times
  inside a cycle reach 234-300 s. That delay **tightens as the machine's rhythm
  is learned**: twice the longest dead time ever recorded, never under two
  minutes. Learned as a max, never an average. Visible as `temps_mort_max_s`
  on the running sensor.
- **Both machines at once.** A dryer already running keeps its cycle when the
  washer starts, but the meter never goes quiet then: the dryer is kept alive
  by its heating alone and closes **13 minutes** after its last heat (it
  reheats every 8.2). A dryer started *while* the washer runs is not seen.
- **Known limit**: the dryer's tumbling and the freezer's compressor draw
  alike. A compressor running when the drying finishes delays "terminé" by up
  to one compressor run.

### Washer — started by the sun

Load the machine, choose the programme, press **remote start**: from there
Home Assistant decides *when*, and presses start through ThinQ's operation
select. Two bars, both against the same cycle taken entirely from the grid
(nothing is sold back, so the saving is the share the sun covers):

- **90 % — the heating covered**: start, whatever the outlook. On a clear day
  the panels give up to 3 kW and the heating draws 2.1.
- **50 % — failing better**: only when nothing better is to be expected —
  production **unsteady** (panels' 20th-80th percentile spread over half an
  hour above 30 % of their median; steady mornings measure 0.07-0.28, a
  cloudy afternoon 1.08), the day's **forecast peak an hour behind**, or
  **no hour left today forecast to cover the heating** (the hourly curve, the
  house's draw taken off: on 30 Oct a 2 kW peak gave 87 % at best, and it
  waited two hours for 90 %).
- A programme SmartThinQ does not hold is said first (« programme non
  mémorisé »): no sun would start it.

The share is estimated minute by minute:

- **what the washer draws** — the 3 Oct cycle, measured: two heatings in the
  first twelve minutes (39 Wh at 1.5 kW, 158 Wh at 2.1 kW), then ~90 W of
  tumbling. 317 Wh, 197 of them up front. A longer programme stretches the
  tumbling, never the heating;
- **what the house can give it** — the export *held* 80 % of the last half
  hour on the grid meter, not its average;
- **whether it lasts** — Forecast.Solar's next hour; a drop counts against
  the end of the cycle, a rise is not counted on.

The Tempo price only puts euros on it.

Replayed on twelve days (22 Sept - 4 Oct) against what the sun then actually
gave:

| rule | starts | real saving |
|---|---|---|
| 50 % on a 15-min window | 10 | five at 26-43 % — a cloud on its way looks like sunshine for a quarter of an hour |
| 50 % on a 30-min window | 8 | 51-80 %, mean 0.61 |
| **90 %, else 50 % if unsteady or past the peak** | 8 | 51-82 %, mean 0.68 |
| perfect hindsight | — | 0.80-0.97 |

Forecast.Solar is a weak guide here: its "now" lags the panels and its peak
time moves by an hour or two through the day. That is why it only decides
when the best is *behind*, never when it is ahead.

Every input that permits a start has to be *known*: a remote-start flag or a
washer status ThinQ cannot report is no permission to start a machine. An
unknown steadiness or peak only lowers the bar to 50 % — still a sound start.
A command the cloud drops is asked again five minutes later.
Armed, the machine falls asleep after about twelve minutes and would not take
"start": when the sun is there and ThinQ reports `sleep`, it is sent `wake_up`
first, and started as soon as it reports itself awake. Every start fires
`appliance_watch_solar_start` with its reason.

Woken from that sleep, the washer takes ThinQ's "start" on its **default**
programme: on 26 Oct 2026, armed on Quick 30 (20 °C, 800 rpm), it ran Cotton
(40 °C, 1400 rpm, 189 min). When the HACS integration **SmartThinQ LGE
Sensors** is installed, the start goes through its *Remote Start* button
instead, which sends the programme it read when the machine was armed. It is
used for that and nothing else — status and wake-up stay on ThinQ — and it is
polled only when needed, never on its own clock:

- 30 s after arming, while the machine is still awake: it remembers the
  programme. Its button becoming available confirms it;
- right before the start, once ThinQ has woken the machine;
- on disarming: it forgets, so the next arming is read afresh.

A machine whose programme was not remembered before it fell asleep — Home
Assistant restarted in between, say — is **not started**: a poll after the
sleep would read the default programme. The waiting sensor says
`programme non mémorisé`.

### Solar router — machines, then water heater, then pool pump, then battery

Replaces the `dhwp_smart` and `pool_pump` integrations, which each smoothed
the same grid meter and claimed the same surplus. One smoothed grid
(τ ≈ 2.2 min), handed down in priority order:

1. **Machines a human started or armed** (dishwasher, washer, dryer), until
   their last heating. The heating power they still owe, minus what the meter
   already shows of it, is reserved against the heater's start — the one load
   that cannot be stopped for two hours. The washer's heating is over from the rinse on (ThinQ stage); the
   dishwasher's after its usual number of heats; the dryer heats to the end.
   A washer armed for a solar start owes its 2.1 kW heating while it waits.
   The reserve fades over a cycle's last ten minutes.
2. **Water heater**: sees the real meter, plus what the pump borrowed above v1 — all of its draw in winter, when v1 runs on the sun alone.
   A contactor already closed stays closed: two hours are committed.
   On holiday it comes after the battery, and a pump run off the battery's
   charge lends it nothing (≥ 0.38.1).
3. **Pool pump**: sees the meter plus the heater's claim. It stops in seconds,
   so it may use the sun while a machine waits or pauses between heats; while
   a machine still has to heat, or the heater starts, it steps down at once,
   without its 5-minute dwell.

- **Water heater**: the `dhwp_smart` brain (v0.8.0) with the router's rules:
  Tempo Rouge peak never starts a cycle; at the night checkpoints, below 42 °C
  it heats whatever the sky, between 42 and 48 °C only if tomorrow's sun is
  not guaranteed. On the eve of a Rouge day, it fills the tank with boost
  below 53 °C, comfort floor included. Never heats on peak-hour grid. A Tempo colour that cannot be
  read (RTE's `inconnu`, `unavailable`) counts as Rouge for every rule that
  could spend a peak hour, the washer's included — never as Bleu. A night
  start that would pass the 12 kVA subscription (meter + 1.2 kW > 11 kW:
  car, battery charge, clim) is held back and retried until 04:00; a cycle
  under way is never cut for it. A night cycle cut by something else before
  its 2 h hold (the end-of-cycle automation, a hand) is restarted, until
  04:00, unless the tank is full.
- **Pool pump**: the `pool_pump` brain; the season follows the water
  temperature, the warmth gate reads the water only, and the pump's relay
  (Shelly 1PM) off means the speed is left alone. Winter still filters two
  hours a day (from 06:00 to 06:00): what the sun has not paid for runs at v1
  at the end of the off-peak window, so as to finish at 06:00 — same price
  all night, the coldest hour guarded against frost, no pump at bedtime.
  Of those, 30 minutes a day stir the water at v3 (v2 if the sun pays for
  no more): v1 alone let algae settle in the corners in November 2026. On
  the sun when it can, otherwise at v2 at the start of the night top-up
  (≥ 0.38.1; v3 before): v3 is for the sun.
  Speeds as metered on the pump's own Shelly (Nov-Dec 2026): v1 ≈ 200 W,
  v2 ≈ 680 W; v3 has not run since, still 1 100 W by hand. A step up must
  also show on the live meter, not only on the smoothed one, which trails a
  load that has just started (6 Dec: the pump went to v2 a minute after the
  heater, for three minutes on the battery).
- **Pool pump with a battery** (`logic/pool_need.py`, winter only): the
  "surplus" is what charges the battery, so the pump is held to the day's
  need — 120 min, of which 30 stirred — and stops once it is covered; only
  a battery at its ceiling leaves it the surplus. v2 is expensive: it runs
  for the stir's minutes and nothing else (v3 only on a full battery), the
  rest at v1. When the surplus does not carry it, a driven battery may: by
  day, off a Rouge day, no machine still to heat, heater idle, and only if
  what is left covers the tank's due before 17:00 and the house until
  22:00. Otherwise the off-peak top-up above is the fallback, unchanged.
  **On holiday** (≥ 0.38.1) the battery is served first, but the pump's day
  is still judged as on any other: on the meter with the battery's charge
  put back, smoothed apart from the heater's (measured: 1 250 W into
  the battery, −45 W shown to the pump, the stir left to the night). On
  the sun only — a discharge is a draw, the battery lends it nothing
  (`attente_batterie`: « vacances — la batterie est gardée pour la
  maison ») — and not on a day known Rouge. Need covered, the pump stops
  and the battery takes the sun.
  The sensor shows `besoin_du_jour_min`, `filtration_du_jour_min`,
  `source` (solaire / batterie / heures creuses) and `attente_batterie`.
  Summer has no daily target (v1 is its round-the-clock baseline): left as
  it was.
- **Rainwater pumps** are not routed: they pump when the water is there.
  They are ordinary consumption for the router.

Manual controls on the « Routeur solaire » device, all sovereign over the
automatic logic:

- **Mode du chauffe-eau**: auto, off, boost (the Atlantic's own boost only —
  the off-peak signal is left as it is), off-peak only, solar only.
- **Mode de la piscine**: auto, winter, summer (forced, whatever the water),
  off, speed 1, 2 or 3.
- **Chauffe forcée (boost)**: one day of the Atlantic's boost, ending on its
  own. The boost is a duration in days (Overkiz) or a switch (io-homecontrol
  card, ≥ 0.34.0). The router never cancels a boost it did not set — and always cancels
  its own once its cycle ends, or it would heat on alone, on the grid.
- **Lancer un écumage**: a v3 session now if the sun pays for it, cooldown
  and 5-minute dwell waived.
- **Lancer le lave-linge maintenant**: the armed washer woken and started at
  the next tick, as the router would, whatever the sun — still only with the
  programme held by SmartThinQ. Disarming cancels it.
- **Options**: minimum winter filtration per day (0 to switch off the top-up),
  and the part of it stirred at v2/v3 (0 to switch off the stir).

Configured in the second Options step. It **observes only** until the
« Pilotage » switch is turned on: the « Décision chauffe-eau » and
« Vitesse piscine voulue » sensors show what it would do, with the reason.
Turn `dhwp_smart` and `pool_pump` off before turning it on. On first start
it takes over the weekday hot-water habits `dhwp_smart` has learned.

### Indicator lamp — the draw in colour

Optional, in the same Options step: a lamp, its room's light group, and a
minimum solar production (200 W by default), and the room's lights that do not
count (a table spot, say). While the panels make at least that and no other
lamp of the room is on, the lamp lights up on its own:

- **colour**: the net draw (grid meter, smoothed over ~2.5 s), sweeping the hue
  circle one way at full saturation: green as soon as it exports (lime for a little, pure green from 1.5 kW),
  then cyan (0 W) → blue
  (700 W) → violet (1.2 kW) → magenta (2 kW) → red (3 kW and above);
- **brightness**: the panels, from 16 % at the minimum to 100 % at 5 kW.

It follows every meter reading, at most one update every 2 s, each faded over
1 s. When the sun goes (50 W below the minimum) it turns the lamp off; when the
room is lit it hands the lamp over to the room's scene (and, if the scene left
it in its colour, gives it a lit neighbour's light); turned off by hand it
stays off until either condition has lapsed and come back, but turned off with
another light of the room (within 3 s) it comes straight back. The « Voyant »
switch of the router turns it off for good.

### Not waiting for a sun that will not come

The armed washer reads the rest of the day: Forecast.Solar's curve (remaining
energy, peak time, next hour, sunset), scaled by what the panels really
produce against the forecast. That ratio is the house's weather station:
dry, it ran at a median 1.19 over 30 days; in the rain (« Pluie en cours »),
0.22, which stands in when the panels cannot be compared (dawn, dusk). The
wet-rain sensor is not used: it stays wet after the shower.

When the best production still to come, less what the house draws, cannot
reach the lower bar (the held export that covers half the cycle), for a whole
30-minute window, the washer settles for the best the sun can still give: the
hour of the hourly curve whose surplus — scaled by the panels' ratio today, by
the learned bias tomorrow, less the house's learned draw at that hour and the
pump's v1 — saves the most. Today's if it saves at least 15 %, else
tomorrow's: armed in the evening, it waits for tomorrow's best hour instead of
starting on the grid at night. Once settled on, the hour stands — a passing
cloud does not make it start early, a revised forecast does not push it back
(an earlier hour found worth it brings it forward). Nothing worth 15 %, or no
better than now by 5 points: it starts now, or waits for the off-peak hours on
a Rouge peak. The hour waited for shows as `depart_vise` /
`economie_visee_pct` on `binary_sensor.lave_linge_attente_soleil`.

Without an hourly curve it falls back to the day's totals: start now, or wait
for tomorrow if armed once the day's production is over and tomorrow is
forecast at 16 kWh or more. Before the peak, without the remaining energy and
the sunset, it says nothing and waits. On 3 Oct (sun never above 35 % of the
cycle) it starts at 14:30 instead of never.

### Reading the solar curve, not the day's total

8 kWh spread thin over a grey day never lifts the export above the heater's
650 W; the same 8 kWh in a midday bell runs it for two hours. The router reads
the hourly curve of a forecast integration (Open-Meteo Solar Forecast or
Forecast.Solar, through the Energy dashboard's platform) and counts an hour
only if its forecast, less what the house draws at that hour, carries the
heater with its 200 W margin.

- **Night checkpoints**: tomorrow's sun is "enough" if the usable hours give
  1.5 × the need. Back-tested on 29 nights against what the sun really
  delivered: 26 right with the Open-Meteo curve, 16 with Forecast.Solar's
  daily total (which heated at night before 12 sunny days).
- **Daytime start**: a two-hour hold is committed only if its next two hours
  give at least half of it on the sun — the whole of it plus 30 % while the
  battery is not full (≥ 0.24.2): its "surplus" is then the battery's charge,
  and the shortfall comes back out of it (09/12, 14:01). The meters set the level: the surplus
  measured now, moved hour by hour by how much the curve says production
  rises or falls. The forecast only gives the shape. On 18 Nov the curve alone
  (bias 0.73, house profile swollen by a car charge) saw no usable hour, while
  the panels beat their forecast and ~900 W was exported: heated by hand.
- **Learned**: the forecast's bias, day by day (real over forecast, a
  fortnight's memory), and the house's draw for each hour of the day, without
  any identified load: everything metered (heater, pumps, car, laundry
  circuit) and the dishwasher while it runs. One 7 kW charge on 16 Nov had
  added ~500 W to 13-14h for ten days. Defaults: 30-day medians, 300-400 W by
  day. Without a whole-house meter, only the heater and the pump are left out.
- Without a curve, the daily totals decide as before.

Open-Meteo forecast better here: correlation with actual production 0.86
day-ahead (0.86 hour by hour) against 0.74 for Forecast.Solar. The panels are
set at azimuth 245°, tilt 45°: their physical 225° plus the morning shade of
the main roof, as fitted on 30 days of production.

### Battery and clim — read, learned, and driven on request

A *Batterie* device appears once the battery's state of charge, or the
clim's meter, is set in Options (third step). It is read and learned at once;
it is **driven only while `switch.batterie_pilotage_batterie` is on** (off by
default; the switch exists once an ESS lever is set).

| Entity | Use |
|---|---|
| `sensor.batterie_energie_utilisable` | AC kWh above the floor (20 % by default), after the inverter's losses. Attributes: `derniere_charge_complete`, `charge_complete_due`, `ecart_cellules_mv`, `ecart_cellules_haut_de_charge_mv` |
| `sensor.batterie_place_disponible` | AC kWh it takes to reach the ceiling of the day |
| `sensor.batterie_besoin_nuit` | kWh the house will ask for, from when the forecast stops covering it until it covers it again: learned house profile + clim |
| `sensor.batterie_plan_batterie` | `auto`, `grid_charge` or `balance_charge`, with `raison`, `soc_cible_pct`, `gain_estime_eur`, `debut_charge`, `pilotage`, `consigne_reseau_w`, `raison_consigne`, `priorite` |
| `sensor.batterie_rendement_batterie` | round trip, learned from the GX's DC counters against the MultiPlus's AC ones (94 % × 92 % until then) |
| `sensor.batterie_clim_nuit` | the clim's expected mean draw tonight; attributes list every learned bin, and `profil_semaine_w` / `profil_weekend_w`, the 24 hours expected today |
| `sensor.batterie_clim_pieces` | rooms whose speed (heating or cooling) and drift are learned (clim zones given in Options, with or without the clim's meter); per room: `chauffe_c_h`, `froid_c_h`, `pertes_par_h`, `soleil_c_h_par_kw`, `heures_a_l_arret` |
| `binary_sensor.batterie_batterie_saine` | connected, and every alarm read as `no_alarm` |
| `switch.batterie_pilotage_batterie` | lets the pilot write the grid setpoint and the charge slot, and the heater count on the battery |

**The battery's power is put back into the meter — always, switch or not.**
The ESS pins the grid to its setpoint: the surplus it stores never shows, and
a draw it covers looks like a quiet meter. With the MultiPlus's AC input and
output powers set, their difference (measured; the DC power through the
learned efficiencies otherwise) is taken off:

* the house total (`grid + PV` contains a charging battery), so the
  dishwasher's step and the learned house profile stay the house's;
* the grid the armed washer waits on;
* the grid the router smooths — by priority, below.

Unread, the router takes the meter as it is (a pinned grid starts nothing)
and the residual is suspended, as for any metered load.

**Priorities.** Machines first, as before. Then:

| When | Order | The router's grid |
|---|---|---|
| usual | water heater → pool pump → battery | meter − battery power: stored surplus is surplus to route; the battery takes what the loads leave. Direct use loses nothing, a round trip loses 14 % |
| peak hours of a day *known* Rouge | battery → pool pump (the heater: see Rouge below) | the charge stays hidden; only what a full battery cannot take shows |

In both, a discharge counts as a draw: no load is kept running on the
battery because the meter looks quiet — except the heater's day cycle, on
purpose:

**Hot water by day, done by 17:00** (`logic/day_heat.py`, with the switch on).
The evening's hot water comes before the night's reserve.

1. *At the best of the sun.* While the sky is not lagging its forecast
   (≥ 70 % of the bias-corrected curve, or not watched yet), a start waits
   for a quarter-hour from which the sun alone carries the whole cycle and
   still ends by 16:30: the **latest** when the day's spare sun, less the
   heat, fills the battery anyway (until then it stores), the **earliest**
   when it will not — a winter day, where a late start ends on the battery as
   the sun fades (9 Dec 2026: planned 14:45, started 14:01 after a restart,
   battery at 49 % by 16:00; from 12:30 the sun carried it alone). If the
   curve shows no such window, the start that nets the most. A window is
   waited for only if every hour nets the cycle's **real** draw (1 kW for a
   boost cycle, the signal's 650 W otherwise) + 20 % (9 Dec: a boost cycle
   had been planned on 650 W hours). With no such window, a measured surplus
   starts at once if the curve carries the cycle from now; one the curve does
   not follow (6 Dec, 11:18) still waits for the best window. This holds for the brain's
   own start on a measured surplus too: on 6 Dec 2026 it closed the contactor
   at 11:18 on a surplus that had just crossed 850 W. A full battery (at its
   ceiling) has nothing to store and is not made to wait; a lagging sky is
   not waited for.
2. *Sun and battery otherwise.* As soon as `usable battery + Σ(sun − house)`
   over the run covers the heat × 1.1, the heater starts and the battery makes
   up the difference; past the two-hour hold the cycle finishes on the battery
   (down to 0.3 kWh, the tank done, or 17:00). The heat is
   `1.6 + 0.07 × (target − middle)` kWh — the upper edge of 101 cycles,
   Sept-Dec 2026 — at the heater's draw, two hours at least.
3. *Not too late.* A cycle that cannot end by 17:00 does not start, on the
   battery or on a measured surplus (which then goes to the battery) — unless
   the battery is full. The night's checkpoints remain the fallback.

4. *Short cycles on the boost.* The signal commits the Atlantic to two
   hours; its boost heats with no signal and stops within minutes of being
   cut. For a top-up (middle less than 3 °C short) or when a signal cycle no
   longer fits before 17:00, the router turns the boost on **once**, for a
   length decided at the start — 30 min per degree, 45 min at least, 17:00 at
   most — and off **once**, at that end or when the tank is done and the heat
   pump idle. Never toggled in between (the compressor aborts), never a boost
   somebody else set. Measured on this unit over 28 boosts (Oct-Dec 2026):
   the element stays at 0 W, the heat pump draws 800-1 150 W on average and
   up to 1 320 W, against 600-700 W on the signal — the plan counts 1 kW.

Never on an unread day, never while a machine still has to heat (its draw is
not in the sum), never below 1 °C of need.

**On a Rouge day** the day heat is **manual** (owner's choice, 08/12): the
sun fills the battery for the evening peak, and the tank is filled off-peak
(the eve's fill) or by hand (boost). One exception: a **full** battery and
the sun alone carrying the run — steady, on the curve for every hour of it,
and measured now (what the meter exports ≥ heater + 200 W) — since that
surplus would otherwise leave for the grid. A cycle already on goes on only
while the battery still lasts until 22:00: hour by hour from what it holds
above the floor, the sky less the house profile, the clim (never below its
measured draw of the last half hour) and the heater; a surplus stored again
counts at the learned round trip, every draw × 1.1.

No energy is *reserved* for the heater by raising the GX's minimum SoC:
that would make the house draw from the grid while the panels produce, the
one thing the setpoint rule forbids, and what the house took from the battery
it did not buy.

**The grid setpoint** (`Settings/CGwacs/AcPowerSetPoint`). Never draw while
the panels produce, nor on the peak hours of a Rouge (or unread) day, nor
during a day heat: −50 W. The rest of the time: +30 W, so the battery is not
exported by night. The ESS swings ±70 W around it. "Producing" is ≥ 150 W
held 10 min, until < 100 W held 5 min: below 100 W the panels no longer cover
the 50 W exported, the battery would. Writes go to the GX's flash: only when
the value read differs, 5 min apart, 6 a day at most (counted across restarts),
the last one kept for the relaxed value so the night never starts on −50 W;
never beyond ±100 W.
The relaxed value is written back when the switch goes off, the integration
unloads or Home Assistant stops; after a crash, what stays is at most 100 W.

**The charge slot** — one scheduled-charge slot of the GX, to a SoC, ending
at **05:55**. Below its target the battery is first **held from 22:00**: the
slot is armed at the SoC it has, so the house runs on the grid — a kWh the
battery gave first would be bought back off-peak at the same price, minus the
round trip. The charge itself, by raising the slot's SoC to the target, starts
**as late as that allows**: the energy missing, at
3 kW below 95 % and 1 kW above (the BMS tapers; conservative, not learned
yet — set the option to the GX's charge limit if it is lower), × 1.15,
+ 15 min, never before 22:00. A target of 100 % aims an hour earlier
(04:55): the BMS balances while the charger holds the top, and that hold must
fit in off-peak (duration not measured yet). The SoC still moves until then, so the pilot
arms the slot when that moment comes rather than writing a start in advance.
Once armed it is kept through the night even with the target reached (it is
what holds the charge until the peak), and disarmed by day whoever armed it.
If Home Assistant dies after arming, the GX stops at the SoC or at 05:55 by
itself — and repeats it the next night, which costs off-peak energy and
nothing else; if it dies before, that night is not charged. The slot runs on
the **GX's clock**: check its time zone. Three orders use it, never mixed:

* `grid_charge` — **the eve of a Rouge day.** A kWh bought tonight off-peak
  and given back tomorrow on peak is worth
  `round trip × HP(tomorrow) − HC(tonight)`: +0.47 €/kWh before a Rouge day,
  +0.03 before a Blanc, nothing before a Bleu. The bar is 0.10 €/kWh. Before
  a Rouge day the target is always 100 % (owner's rule, 6 Dec 2026), whatever
  the forecast — except away on holiday (≥ 0.37.0); otherwise it is what tomorrow's peak hours (06:00-22:00) will
  ask beyond the sun — the ceiling while the clim is not learned or the
  forecast is missing.
* `balance_charge` — **a full charge when the cells ask for it.** Not on a
  fixed rhythm: when the spread between cells (max − min), read above 95 %
  where LFP cells show it, passes **30 mV** — they sit at 13 mV at rest
  (6 Dec 2026), and the BMS only balances near the top; at most once a week,
  so that a spread it cannot close does not charge every night. Failing that,
  after **30 days** without 100 % (option; 0 = never on the calendar), for the
  SoC's sake: a coulomb counter with no landmark drifts. A Rouge day's 100 %
  counts. The ceiling is then 100 %: on the sun by day, and what is missing is
  finished in the next off-peak window, any colour. Never on peak hours: the
  slot does not reach them.
* `hold` — **the battery kept for tomorrow's peak** (≥ 0.20.0). A kWh
  already stored, spent tomorrow on peak rather than tonight off-peak, is worth
  `HP(tomorrow) − HC(tonight)` — no round trip, it is spent once either way —
  but it is lost (`HC(tonight)`) if tomorrow's sun refills the battery anyway.
  Held where the gap clears **0.025 €/kWh**: the eve of a Blanc (+0.055 after
  Bleu, +0.037 after Blanc, +0.030 after Rouge) and Bleu after Bleu (+0.029);
  not Blanc → Bleu (+0.011) nor Rouge → Bleu (+0.004). Held only what
  tomorrow's peak hours lack once the sun's surplus is stored as it comes
  (the deepest shortfall, hour by hour), rounded down to 5 %: a wasted kWh
  costs four times what a kept one earns. The battery feeds the night until
  its SoC has come down to that target (an armed slot does not discharge it),
  then the slot is armed at the SoC it has — never charged. No forecast or
  an unlearned clim: no hold.

**The ceiling** (95 % by default) is the pilot's: where it calls the battery
full and stops asking for charge. It is 100 % on a Rouge day and its eve —
emptied within hours of sunset — and while a full charge is due. The ESS
itself charges on any surplus no load takes, whatever the ceiling.

Slot writes (start, duration, SoC, switch) are outside the setpoint's six a
day: a few a night.

An unknown colour, an unread SoC or any alarm gives `auto`, the relaxed
setpoint and no battery-assisted heat.

**The clim is learned on its own meter**, by 2 °C of outdoor temperature,
heating and cooling apart, night and day apart: in winter the night belongs to
heating (966 W of a 1.1 kW house on 2 Dec 2026), and a plan that ignores it
promises energy the bedrooms will need.

**Hour by hour, not one figure.** The house does not draw its clim evenly: the
salon starts at 07:00, the bedrooms at 17:00, the office on working days only.
Each hour of a working day and of a weekend is learned on its own, as watts
per degree of the gap to the outdoors (heating against 20 °C, cooling against
22 °C, never under 3°), trusted after three. Each hour is predicted at its own
usual gap — 03:00 is colder than 15:00 — shifted by how much colder than usual
the hour under way is, and by at most half to twice that usual gap. An hour not yet learned reads its bin, else what
the clim draws lately; the hour under way never reads below that recent draw.
The night need, tomorrow's peak need, the battery's hold and the « soirée
couverte » check of a Rouge day all integrate that profile. A clim unknown is
unknown everywhere: a Rouge day heat is not started on it.

(0.21.0 learned a *shape* over the bins' level instead: that level trails the
last few hours, so the same evening was planned 70 % high at 23:00 and low in
the afternoon. A first fix planned every hour at the outdoor of the moment:
+46 % at night, −32 % in the afternoon. Both replayed in
`tests/test_clim_profile.py`.)

**Each room is learned on its own thermostat** (clim zones, Options), and only
on it. Switched off, an hour teaches how it drifts: `dT/dt = a·(T_out − T_in)
+ b·PV`, its losses and what the sun gives it (the salon faces south; the
panels' output stands for the sunshine). Heating below its setpoint, half an
hour teaches how fast it gets there — only while its `hvac_action` says it is
conditioning, when the integration gives one. Nothing is driven yet: this is what a
planner needs to have a room warm *at* the hour it is wanted.

**Taught from history**: the service `appliance_watch.learn_clim_from_history`
(`days`, 120 by default; `outdoor_entities`, the lowest read taken) replays the
recorder minute by minute through the same models — rooms, outdoor probes and
the clim's mode in detail, the clim's draw and the panels as hourly means
(their detail is purged sooner, their statistics never). What was learned is
replaced, so it may run again; it answers with what each room learned.

Each change of plan, and each command sent, fires `appliance_watch_batterie`
(`type`, `raison`, …).

### Car — what the battery and the water heater leave

On a night the battery is charged from the grid (eve of a Rouge day, or a
balancing charge), « Pilotage » of the « Voiture » device sets the car's
charging current. The battery comes first and never waits for the car.

- **Budget**: car + battery ≤ 8.5 kW (Options), less 1.3 kW while the water
  heater runs, is about to (5 min before 22:30, 01:00 and 03:30 if the tank is
  low) or waits for room. That is 18 A, 13 A with the heater, and 32 A
  again once the battery is full. The rest is the dishwasher's.
- **« Lave-vaisselle cette nuit »**, on by default and back on every night.
  Off, only the whole house counts, aimed at 10.55 kW so that it stays around
  11 kW: about 26 A.
- **In both cases** a house near 11 kW for a minute lowers the car.
- **By levels** (5, 9, 13, 18, 22, 26, 32 A): rather a little too low than an
  order every few minutes. Down at once, up after 10 steady minutes.

Replayed on the nights of 6 and 21 Dec 2026: 9 to 14 orders a night. Any other
night, by day, or away from home, the car is left alone; a current the pilot
had lowered is given back at the next off-peak charge. The car is reached by
Bluetooth (`tesla_ble`): four failures in a row fire `appliance_watch_voiture`
with type `injoignable`, and the tries go on.

### Clim planner — each room's setpoint, observed before it is driven

Options → « Planificateur clim »: which zone is the salon, the bureau, the
parents' and the children's rooms; the house's presence and mine; the work
calendar, the cowork calendar (« Cowork » events) and the children's; the
salon's lights and TV; extra windows for the salon (open plan). Without the
salon's zone it is off. « Plan clim » shows each room's setpoint now, why,
and its next steps.

**Where we are** (0.27, Options → located people `person.*` (iCloud) and a
Woosmap private key). Each person's distance to home, freshness (2 h) and the
HA zone they are in. The house's band, with margins against GPS noise:

- **Close** (closest within « Proche » 10 km, left beyond 12): the absence
  tiers wait, up to 8 h after the house emptied — always on an errand (a
  zone whose icon is not a briefcase/laptop or home-heart: shops, sport,
  school run), somewhere unknown only when the week has the family home.
  At work or with family the tiers apply. Close during a « Vacances » stay:
  we are coming back, the stay ends for the clim and the battery.
- **Far** (everyone read and beyond 100 km, left under 90): a stay for the
  clim and the battery's day, kept through silence up to 24 h. The water
  heater and the night keep to the calendar.
- **Unknown** (nobody fresh): today's presence rules.

**Places outside the zones** (0.28): someone outside every zone who stays
within 150 m for 10 min has stopped; the place is looked up once (Woosmap
Localities nearby, the closest point of interest within 100 m, else the
street address; cached by ~100 m cell in the store). Its types say what it
is: shops, sport, health, school, food… are errands (the house stays warm
nearby); a hotel is a stay; a bare address is « elsewhere ».

**Activities** (Options → activity calendars: events with an address, e.g.
sport and family): an event named like a known zone is there (all the
zone's words in its title, its weekday if it has one: « Ping Pong Malo » on a
Wednesday → « Ping-pong mercredi »); otherwise its address is geocoded once. Someone located within
300 m of an activity while it runs is due home at its end plus the drive
(Woosmap, once per address; else 50 km/h + 5 min): the return is preheated
for it.

**Arrival**: leaving a place or heading home (two fixes ≥ 2 km closer in
90 min) asks Woosmap for the driving time with traffic, at most every 10 min
per person (key in the `X-Api-Key` header); without a key or an answer, the
pace between fixes (20–110 km/h). Released on turning back 2 km, 30 min past
the arrival, or 2 h without news. The arrival is the return: preheat and the
stay's end are timed on it. During a stay (« Vacances », the holiday mode
forced on, or slept away) it counts only once 50 km closer than where we
slept, half the way for a stay under 100 km (0.38.2): a drive around the place
is not a return. A day out, or the next lodging, 50 km closer still is one.

**Driving** (0.25, « Pilotage clim », off by default): each minute, a zone
whose setpoint differs from the plan is written — setpoint then mode, every
zone of the tick together (one Overkiz batch). Below the zone's minimum
(the 12 °C frost guard) the zone is off. Never while the master is not
heating (cooling is not planned). Left alone:

- **a zone changed by anyone else** (Home app, Atlantic app, wall unit): kept
  until the plan's next transition, 4 h at most, or until everyone leaves;
  « Reprendre l'auto » ends every override now. A value back to what it was
  before our write is a write that failed: retried, not an override;
- **an open window** in its area (and the salon's extra ones): never turned
  on nor written; the window automations cutting it is no override. On the
  cleaner's day, until she leaves, a zone already heating is **turned off**
  once a window of its room has been open for 2 min (0.38); it comes back
  after it closes, 30 min after the cut at the earliest;
- **a room off just after a start**: not turned on until its windows are read,
  10 min at most (0.38);
- 5 min after a write (Overkiz echo), on/off once per 30 min, 6 writes per
  zone per hour.

**Room by room** (0.31): each zone has its own switch, « Pilotage <room> », on
by default and kept across restarts. Off, that room is never written — no
preheat, no night setback, no holiday frost guard — and keeps whatever it is
set to; the others stay on the plan. Turned back on (or « Pilotage clim »
is), the room returns to the plan at once: what changed meanwhile is no
override.

Turning it on means disabling the old `heating_*` automations: two brains
would fight over the same zones.

- **Who is home**, quarter by quarter over 24 h: presence and mine now;
  then Chloé away during her work (± her commute), the children at school on
  Mon/Tue/Thu/Fri outside the holidays until they come back with her (end of
  work + commute, between 17:00 and 18:30), me away on a cowork day. An empty
  house stays empty until someone is due back.
- **Today, by hand** (≥ 0.30.0): select « Journée » forces today a school day
  (holidays, but no child home) or a holiday (school, but the children are
  home). Back to the calendar at midnight; kept across a restart.
- **Up**: 1 h 30 before Chloé's work, 07:30 at the latest (the children's
  hour). The salon has reached 20 °C by then and goes on to 22 °C. The
  bedrooms' night ends at 06:00 (end of off-peak), or earlier with the salon
  or the wake: off, they lose 0-0.5 °C by 07:30 (26/11-09/12), and held at
  19 °C the clim would restart one morning in two at peak price.
- **Setpoints**: salon 22 °C (20 °C while Chloé and the children are out,
  19 °C from 22:00 and all night — it loses ~0.25 °C/h, so 18 °C saved
  little and its reheat ran in peak hours, flat out), bureau 23 °C only once I am back on a workday (never
  anticipated, never on a cowork day), the children's rooms 19 °C whenever
  they are home and warm *by* their return — by day off school (Wednesday,
  weekend) only while the house's presence is on, whoever minds them —, the
  parents' room 19 °C at night (and by day on weekends, house lived in).
  Away over 1 h, the salon holds 19 °C; over 6 h, 18 °C and the bedrooms 16 °C.
  In 8 absences of 2-10 h (26/11-09/12) the salon never went below 20 °C (sun,
  south-facing): the 19 °C floor costs nothing and only guards a cold spell.
  Its lights all out after 20:00 (TV not playing) is bedtime.
- **Preheat**: a rise starts early by what the room needs, from the
  temperature it will have drifted to — its learned heating speed (0.7 °C/h
  until learned) — plus a quarter-hour. Once started it runs until the rise
  it is for (≥ 0.34.1), unless that rise moves. A return to the salon is preheated
  to 1 °C under its target only (21 °C), the last degree once someone is
  back: the full 22 °C started 2 h 15 ahead of an empty house (17/12).
- **Guest** (`guest_entity`, Options): while it is on, the bureau follows the
  children's rooms (≥ 0.33.1) — 19 °C day and night off school, off during
  school hours, no work heating, no Rouge cut. Their own outings do not count.
- **Rouge**: 06:00–22:00, salon and bureau −1 °C, −2 °C while the battery is
  below the old automation's trajectory; the salon preheated to 22 °C in
  off-peak from 04:00. Bedrooms never.
- **Holidays** (≥ 0.24.0): an event « Vacances … » in the holiday
  calendar (Options), not « Vacances chloé » nor the school holidays, or
  « Mode vacances » on, and nobody home (presence or mine on cancels it).
  The living room holds 16 °C and the parents' bedroom 18 °C (≥ 0.39.0),
  the other rooms 12 °C; all off when cooling. Warmed to 20 °C once a full
  battery exports ≥ 1 000 W beyond the heater's claim, then held while the
  battery stays ≥ 80 %, the smoothed sun ≥ 500 W and the grid < 300 W: the
  climb from 12 °C draws ~3 kW, the battery covers it. Back warm on the last
  day at 18:00. An event with hours (≥ 0.36.0, over a night at least) gives
  the departure and the return instead: warm at that hour. **Acting now**, unlike the clim: until 22:00 the eve of the
  last day the water heater (in `auto`) runs on the sun's surplus alone, the
  battery is served before it — but after the pool pump's winter day, which
  keeps its place in the sun (≥ 0.38.1, Rouge days excepted) — and its night is planned on the **empty house**
  (`logic/vacant.py`, ≥ 0.37.0): its sleeping draw, the clim's learned hours only where a room is
  warmed above its holiday setpoint, what its meter read on the stay otherwise. It holds as usual, charges before a Rouge day only what that day
  lacks plus a margin (the 50 W exported, one 5 % step; not 100 %), and finishes no balancing on the grid. **Hot water for the return** (≥ 0.35.0): the night before the
  last day fills the tank below 42 °C at 22:30, 48 °C at 01:00 / 03:30, unless that day's sun
  alone fills it by 17:00 (or the return, if earlier); the heater then starts at the first window the sun
  carries, before the battery. The last stay read is kept (store) while the calendar
  cannot be read.
- **Cleaner** (Tuesday 09:00–12:00, holidays included): every room at least
  18 °C by 09:00 (at most 27 °C when cooling); the night before, the tank
  middle is filled to 50 °C at 01:00 / 03:30, sun or not.

Every time and setpoint is an entity of the « Planificateur clim » device,
kept across restarts. « Clim sans demande » turns on after 15 min of the clim
drawing ≥ 300 W while every room is satisfied — read from each zone's
`hvac_action`, which ha-atlantic ≥ 1.4.6 infers from its regulation.

### Dishwasher stages

Its heating *is* the detection signal, so the stage can be stated rather than
guessed — and the count of heating phases places a cycle far better than a
share of a nominal hour: the machine heats for the wash, then for each rinse.
Four on one recorded cycle, two on another, and the opening burst counts as one
despite alternating with the pump every minute.

The expected total is learned like the durations, and left off the display
until it is known rather than invented.

### Learned durations

The expected length starts at the nominal and is blended with the median of
what has actually been observed, in proportion to how many cycles have been
seen (full weight after eight). A cycle more than 2.5× from the known median is
recorded as rejected rather than learned. The washer learns nothing: it
announces its own length.

## Install

HACS → custom repository → `qelanhari/ha-energy-pilot` → Integration. Then
*Settings → Devices & Services → Add integration → Home Energy Pilot*, and point
it at:

- the **whole-house consumption** sensor;
- every **already-metered** appliance, to be subtracted;
- **intermittent meters** (a car charger reports nothing while unplugged);
- the **laundry meter**;
- the washer's ThinQ **current status** sensor. Its remaining-time and total-time
  sensors are found on the same device.

The metered and intermittent lists can be edited later in *Options*: a newly
metered appliance left out would be read as dishwasher.

For the solar start, also in *Options*: the **grid meter** (signed, negative
is export — without it the feature is off), the **panels' meter**, the
**current price** sensor and three **Forecast.Solar** sensors (power now,
energy next hour, peak time today).

To start the armed programme rather than the default one (see *Washer —
started by the sun*), add **SmartThinQ LGE Sensors** (HACS), with a native LG
account — not a Google or Apple login. Then, on its entry, turn **polling
off** (*⋮ → System options*) and disable every entity but the washer's
*Remote Start* button: Home Energy Pilot polls it when it needs to. Polling it
under 300 s gets the account banned by LG for a day.

Upgrading from 0.4: open *Options* once and pick the washer's status sensor —
until then the dryer is not detected. The dryer's learned rhythm is carried
over; the old *Buanderie* device and its entities can be deleted.

A metered sensor that drops to `unavailable` **suspends** the residual rather
than counting 0 W: a missing reading would inflate it by exactly what that
appliance was drawing. The laundry meter is subtracted automatically, listed or
not — leaving it in would push a 2 kW washing machine straight into the
dishwasher's band.

## iOS Live Activities

The integration does not send them; it provides what they need — discrete
transitions and a credible remaining time. Trigger on
`binary_sensor.*_en_marche`, **never** on a power sensor: iOS throttles
frequent updates and will drop the activity. Every machine is named from the
first push, so one activity per cycle is enough.

```yaml
action: notify.mobile_app_<device>
data:
  title: "Lave-vaisselle"          # fixed at start; updates cannot change it
  message: "Cycle en cours"
  data:
    tag: lave_vaisselle
    live_update: true
    chronometer: true              # counts down on-device: no push for an hour
    when: "{{ states('sensor.lave_vaisselle_temps_restant') | int * 60 }}"
    when_relative: true
    progress: 0
    progress_max: 100
    notification_icon: mdi:dishwasher
```

Requires Home Assistant 2026.7+, iOS 17.2+ and a reachable instance (the token
handshake needs it). Beware the **push-to-start budget**: repeatedly starting
activities while testing exhausts it, after which new ones fail *silently* —
the automation succeeds, nothing is logged, the phone stays quiet.

## Re-recording the traces

```bash
python3 scripts/export_traces.py --config ../claude-ha/config.env
python3 -m pytest tests -q          # detection logic, no Home Assistant needed
```

```bash
python3 -m venv .venv-test
.venv-test/bin/pip install -r requirements_test.txt
.venv-test/bin/pytest               # adds the wiring tests
```
