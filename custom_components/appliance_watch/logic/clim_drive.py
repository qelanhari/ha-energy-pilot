"""Driving the clim's zones from the plan: what to write, and when not to.

Pure — no `homeassistant` import.

Each tick, per zone, the plan's setpoint now is compared with what the zone
shows; a difference is written, unless:

* **someone changed the zone** (HA, Apple Home, the Atlantic app, the wall
  thermostat): a change we did not write. It is theirs until the plan's next
  transition after it, four hours at most, or until everyone leaves (a
  zone turned on from afar while away is kept);
* **a window is open** in its room: never turned on, nor written to, until it
  closes (the window automations cut it — that is no override). On the
  cleaner's morning, a zone already on is turned off (``cut``): she airs the
  rooms the preheat has just started, and those automations only watch
  outdoor air warmer than the room;
* **its windows are not read yet** (``blind``), just after a start: not turned
  on. On 29 Dec a restart heated two aired rooms, 3 s before their sensors;
* **a write is still on its way**: Overkiz answers in seconds to minutes;
  nothing is decided on a zone written less than ``SETTLE`` ago;
* **the zone was written too often**: at most ``WRITES_PER_HOUR`` per hour,
  and on/off no more than once per ``TOGGLE_GAP`` (each costs the cloud an
  execution and the compressor a start).

A zone whose value comes back to what it showed before our write was not
changed by anyone: the write failed, it is retried. A setpoint below the
zone's minimum (the holiday frost guard, 12 °C) is the zone off.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

SETTLE = timedelta(minutes=5)
WRITES_PER_HOUR = 6
TOGGLE_GAP = timedelta(minutes=30)
OVERRIDE_MAX = timedelta(hours=4)
STEP_C = 0.5
AUTO, OFF = "auto", "off"


@dataclass(frozen=True)
class Setting:
    """A zone's mode and setpoint; the setpoint means nothing when off."""

    mode: str
    target_c: float | None = None

    def same(self, other: Setting | None) -> bool:
        if other is None or self.mode != other.mode:
            return False
        if self.mode == OFF:
            return True
        return (self.target_c is not None and other.target_c is not None
                and abs(self.target_c - other.target_c) < STEP_C / 2)


@dataclass
class ZoneMemory:
    """What we wrote, what we saw, and whose the zone is."""

    written: Setting | None = None
    written_at: datetime | None = None
    before: Setting | None = None  # what the zone showed before our write
    seen: Setting | None = None
    override_until: datetime | None = None
    writes: list[datetime] = field(default_factory=list)
    toggled_at: datetime | None = None


@dataclass(frozen=True)
class ZoneView:
    """One zone this tick."""

    zone: str
    shown: Setting | None  # None: unread
    wanted: float | None  # the plan's setpoint now; None: off
    next_change: datetime | None  # the plan's next transition
    window_open: bool = False
    cut: bool = False  # open long enough, on the cleaner's morning: turn it off
    blind: bool = False  # just started, its windows not read yet
    min_c: float = 16.0
    max_c: float = 30.0


def wanted_setting(view: ZoneView) -> Setting:
    if view.wanted is None or view.wanted < view.min_c:
        return Setting(OFF)
    target = min(round(view.wanted / STEP_C) * STEP_C, view.max_c)
    return Setting(AUTO, target)


def _observe(memory: ZoneMemory, view: ZoneView, now: datetime) -> None:
    """A change nobody here wrote is an override; a revert is a failed write."""
    shown, seen = view.shown, memory.seen
    memory.seen = shown
    if shown is None or seen is None or shown.same(seen):
        return
    if shown.same(memory.written):
        return
    if shown.same(memory.before) and memory.written is not None:
        return  # back where it was: our write did not hold
    if view.window_open and shown.mode == OFF:
        return  # the window automation
    until = now + OVERRIDE_MAX
    if view.next_change is not None and view.next_change > now:
        until = min(until, view.next_change)
    memory.override_until = until


def _budget(memory: ZoneMemory, now: datetime) -> bool:
    memory.writes = [at for at in memory.writes if now - at < timedelta(hours=1)]
    return len(memory.writes) < WRITES_PER_HOUR


def decide(memory: ZoneMemory, view: ZoneView, now: datetime, *,
           house_emptied: bool = False) -> tuple[Setting | None, str]:
    """What to write to the zone now (None: nothing), and why."""
    _observe(memory, view, now)
    if house_emptied:  # everyone just left: the plan takes the zone back
        memory.override_until = None
    if memory.override_until is not None:
        if now < memory.override_until:
            return None, f"dérogation jusqu'à {memory.override_until:%H:%M}"
        memory.override_until = None
    if view.shown is None:
        return None, "zone illisible"
    want = wanted_setting(view)
    if view.window_open and want.mode == AUTO:
        return _airing(memory, view, now)
    if view.blind and view.shown.mode == OFF and want.mode == AUTO:
        return None, "fenêtres pas encore lues"
    if want.same(view.shown):
        return None, "à jour"
    if memory.written_at is not None and now - memory.written_at < SETTLE:
        return None, "écriture en cours"
    toggles = want.mode != view.shown.mode
    if toggles and memory.toggled_at is not None and now - memory.toggled_at < TOGGLE_GAP:
        return None, "marche/arrêt trop récent"
    if not _budget(memory, now):
        return None, "trop d'écritures cette heure"
    return want, "écrit"


def _airing(memory: ZoneMemory, view: ZoneView, now: datetime) -> tuple[Setting | None, str]:
    """An open window: never on, and off at once when ``cut`` — the on/off gap
    would keep heating the garden; it still spaces the restart."""
    settling = memory.written_at is not None and now - memory.written_at < SETTLE
    if (not view.cut or view.shown is None or view.shown.mode == OFF
            or settling or not _budget(memory, now)):
        return None, "fenêtre ouverte"
    return Setting(OFF), "coupé, fenêtre ouverte"


def wrote(memory: ZoneMemory, view: ZoneView, setting: Setting, now: datetime) -> None:
    memory.before = view.shown
    memory.written, memory.written_at = setting, now
    memory.writes.append(now)
    if view.shown is None or setting.mode != view.shown.mode:
        memory.toggled_at = now


def resume(memory: ZoneMemory) -> ZoneMemory:
    """« Reprendre l'auto »: the override ends now."""
    return replace(memory, override_until=None)


def retake(memory: ZoneMemory) -> ZoneMemory:
    """Driven again after a pause: what changed meanwhile is no override.

    The write budget and the on/off gap still count.
    """
    return replace(memory, written=None, before=None, seen=None, override_until=None)
