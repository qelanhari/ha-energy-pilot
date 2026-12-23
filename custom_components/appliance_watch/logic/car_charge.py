"""How many amps the car may take while the grid fills the battery.

Pure — no `homeassistant` import.

The owner's rule (23/12): on the nights the battery is charged for a Rouge
day, the battery comes first. Car and battery together stay under a budget
(8.5 kW), less what the water heater takes, so that the dishwasher can start
at any time under the 12 kVA subscription. The car gets everything else, and
its full current back once the battery is full. A night without a dishwasher
(the owner is asked at 22:00) keeps no such margin: only the meter counts,
the whole house under 11 kW.

Measured over the nights of 6 and 21 Dec 2026: the battery takes 3.7 to
3.9 kW at the meter, the heater on boost 1.13 to 1.29 kW, the car 7.2 kW at
32 A, with 205 to 235 V at the charger. The meter peaked at 10.7 kW.

Lowering is immediate, raising waits, and both go by levels: a load that
comes and goes must not send the car an order each time.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

# The heater's night checkpoints (see loads.water_heater).
HEATER_CHECKPOINTS: tuple[time, ...] = (time(22, 30), time(1, 0), time(3, 30))
CHECKPOINT_LEAD = timedelta(minutes=5)
CHECKPOINT_TAIL = timedelta(minutes=6)
# The battery's room is made this long before its charge begins.
BATTERY_LEAD = timedelta(minutes=5)
# How long a new charge keeps its nominal room, whatever it measures yet;
# after that, the highest reading of the same length of time.
BATTERY_WINDOW = timedelta(minutes=10)
# The meter's guard only believes a draw that lasted: a kettle is not a load.
METER_WINDOW = timedelta(seconds=60)
# Past the limit by this much, there is no waiting to be sure.
METER_ALARM_W = 700.0
# The owner's choice (23/12): rather a little too low than orders all night
# to a car that is hard to reach. The current moves between these levels only:
# down to the one below what is free, up once a level has been free this long.
# 18 A sits under the battery's 20, 13 A under the 14-15 left with the heater.
LEVELS: tuple[int, ...] = (5, 9, 13, 18, 22, 26, 32)
RAISE_HOLD = timedelta(minutes=10)
# Ticks do not fall on the second.
HOLD_SLACK = timedelta(seconds=30)
# Without the dishwasher's margin the order follows the whole house, which
# never holds still: a draw this much over is left alone, and aimed under.
LOOSE_AMPS = 2
# Above this the car is charging, not merely plugged in.
CHARGING_W = 500.0


@dataclass(frozen=True)
class CarLimits:
    budget_w: float = 8500.0          # car + battery (+ heater)
    meter_w: float = 11000.0          # the whole house, as for the heater
    battery_w: float = 3950.0         # the battery's charge, at the meter
    heater_w: float = 1300.0
    # On the high side of 205-235 V: the amps given never pass the budget.
    volts: float = 225.0
    min_amps: int = 5                 # below, a Tesla does not charge
    max_amps: int = 32


@dataclass(frozen=True)
class CarInputs:
    now: datetime                     # local time
    grid_w: float | None              # the house's meter
    car_w: float | None
    battery_w: float | None           # AC, > 0 charging
    battery_charging: bool            # the slot is charging to its target
    battery_starts_at: datetime | None
    heater_on: bool                   # contactor or boost
    heater_waiting: bool              # its start is held back for lack of room
    heater_expected: bool             # the tank is low enough to be heated
    heater_w: float | None = None     # what it draws now, read every 10 min
    dishwasher: bool = True           # may start tonight: its margin is kept


@dataclass(frozen=True)
class CarOrder:
    amps: int
    reason: str
    battery_w: float = 0.0            # room kept for each
    heater_w: float = 0.0
    loose: bool = False               # follows the house, not the budget


@dataclass
class CarRegulator:
    """Turns the readings into amps. Not persisted: rebuilt in minutes."""

    limits: CarLimits = field(default_factory=CarLimits)
    _battery: deque[tuple[datetime, float]] = field(default_factory=deque)
    _others: deque[tuple[datetime, float]] = field(default_factory=deque)
    _asked: deque[tuple[datetime, int]] = field(default_factory=deque)
    _charging_since: datetime | None = None

    def order(self, i: CarInputs) -> CarOrder:
        battery, heater = self._battery_room(i), self._heater_room(i)
        loose = False
        room, reason = self.limits.budget_w - battery - heater, _reason(battery, heater)
        meter = self._meter_room(i, battery, heater)
        if meter is not None and not i.dishwasher:
            # Aimed below the limit by the steps the order ignores.
            room = meter - LOOSE_AMPS * self.limits.volts
            reason = "pas de lave-vaisselle : toute la place de la maison"
            loose = True
        elif meter is not None and meter < room:
            room, reason = meter, "maison proche de la limite de l'abonnement"
        amps = math.floor(room / self.limits.volts)
        amps = max(self.limits.min_amps, min(self.limits.max_amps, amps))
        return CarOrder(amps, reason, battery, heater, loose)

    def settled(self, now: datetime, order: CarOrder, actual: float | None) -> int:
        """The amps to ask for: a level down at once, up once it has held."""
        level = self._level(order.amps)
        _push(self._asked, now, level, RAISE_HOLD)
        if actual is None:
            return level
        slack = LOOSE_AMPS if order.loose else 0
        if order.amps + slack < actual:
            return level
        if now - self._asked[0][0] < RAISE_HOLD - HOLD_SLACK:
            return int(actual)
        return max(int(actual), min(amps for _, amps in self._asked))

    def _level(self, amps: int) -> int:
        if amps >= self.limits.max_amps:
            return self.limits.max_amps
        return max((step for step in LEVELS if step <= amps), default=self.limits.min_amps)

    def _battery_room(self, i: CarInputs) -> float:
        if i.battery_w is not None:
            _push(self._battery, i.now, max(0.0, i.battery_w), BATTERY_WINDOW)
        if not i.battery_charging:
            self._charging_since = None
            soon = (i.battery_starts_at is not None
                    and i.battery_starts_at - i.now <= BATTERY_LEAD)
            if soon:
                return self.limits.battery_w
            return max(0.0, i.battery_w or 0.0)
        if self._charging_since is None:
            self._charging_since = i.now
        if i.battery_w is None or i.now - self._charging_since < BATTERY_WINDOW:
            return self.limits.battery_w
        return max(watts for _, watts in self._battery)

    def _heater_room(self, i: CarInputs) -> float:
        wanted = (i.heater_on or i.heater_waiting
                  or (i.heater_expected and near_checkpoint(i.now)))
        return self.limits.heater_w if wanted else 0.0

    def _meter_room(self, i: CarInputs, battery_room: float,
                    heater_room: float) -> float | None:
        """What the subscription leaves the car, over the last readings."""
        if i.grid_w is None or i.car_w is None:
            self._others.clear()
            return None
        # What the battery and the heater will take, not drawn yet, counts already.
        to_come = (max(0.0, battery_room - max(0.0, i.battery_w or 0.0))
                   + max(0.0, heater_room - (i.heater_w or 0.0)))
        others = i.grid_w - i.car_w + to_come
        _push(self._others, i.now, others, METER_WINDOW)
        if i.grid_w > self.limits.meter_w + METER_ALARM_W:
            return self.limits.meter_w - others
        if i.dishwasher and i.now - self._others[0][0] < METER_WINDOW / 2:
            return None
        return self.limits.meter_w - min(watts for _, watts in self._others)


def _push(window: deque, now: datetime, value: float, span: timedelta) -> None:
    window.append((now, value))
    while now - window[0][0] > span:
        window.popleft()


def _reason(battery_w: float, heater_w: float) -> str:
    kept = [name for name, watts in (("la batterie", battery_w), ("le chauffe-eau", heater_w))
            if watts > 0]
    return f"place gardée pour {' et '.join(kept)}" if kept else "aucune autre charge"


def near_checkpoint(now: datetime) -> bool:
    """Around the instants the heater may start: its room is made before."""
    for at in HEATER_CHECKPOINTS:
        start = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
        if start - CHECKPOINT_LEAD <= now <= start + CHECKPOINT_TAIL:
            return True
    return False


def reads_low(car_w: float | None, amps: float | None, limits: CarLimits) -> bool:
    """The car draws clearly more than the current it is said to be set to:
    that reading is old (the car is asked every 11 min when idle)."""
    return (car_w is not None and amps is not None
            and car_w > (amps + 2) * limits.volts)


__all__ = ["CHARGING_W", "CarInputs", "CarLimits", "CarOrder", "CarRegulator",
           "near_checkpoint", "reads_low"]
