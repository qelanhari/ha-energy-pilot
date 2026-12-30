"""Where the household is, from each person's location (iCloud via ``person.*``).

Pure — no `homeassistant` import.

Each person is a track: the two last distances to home (fixes), when they
were last seen (a reading, even unchanged), and the HA zone they are in.

* **Band** of the house, with hysteresis (GPS noise must not flap the clim):
  ``NEAR`` — the closest fresh person within ``near_km`` (left beyond
  ×1.2): the absence tiers wait, as for the shops; ``FAR`` — everyone fresh
  and beyond ``far_km`` (left under ×0.9), then kept through silence (a
  valley without signal) until 24 h without any fix; ``MID`` — between;
  ``UNKNOWN`` — nobody fresh (2 h): today's presence rules.
* **Arrival**: an approach is armed by two fixes ≥ 2 km closer within
  90 min; its pace (20–110 km/h) then dates the arrival from each new fix,
  however small the step. It is released by moving 2 km away from the
  closest point, by 30 min past the arrival, or by 2 h of silence. A route
  time (Woosmap) asked when someone moves home or leaves a place replaces
  the pace while it holds.
* **During a stay** (on the calendar, or slept away), it counts only once the
  person is ``STAY_DROP_KM`` closer than where they slept (half the way, for
  a stay nearer than twice that): a drive of 4 km, 322 km
  from home, preheated the bedrooms for that evening.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

NEAR, MID, FAR, UNKNOWN = "proche", "en route", "loin", "inconnu"
MIN_DROP_KM = 2.0  # closer by less is GPS noise
AWAY_KM = 2.0  # this much farther than the closest point: not coming home
FIX_MAX_GAP = timedelta(minutes=90)
FRESH = timedelta(hours=2)
FAR_SILENT = timedelta(hours=24)
ARRIVAL_GRACE = timedelta(minutes=30)
SPEED_KMH = (20.0, 110.0)
AT_HOME_KM = 0.5
STAY_DROP_KM = 50.0
ASLEEP_HOURS = (3, 4)  # where one is then is where one stays
EXIT_NEAR, EXIT_FAR = 1.2, 0.9
# Route requests: on a move home or leaving a place, at most this often.
ROUTE_EVERY = timedelta(minutes=10)
ROUTE_MOVED_KM = 1.0
DEPARTED_FOR = timedelta(minutes=15)
HOME_ZONES = ("home", "not_home")

# What a place is, from its HA zone's icon (editable in the zone's settings).
ERRAND, WORK, FAMILY, ELSEWHERE = "course", "travail", "famille", "ailleurs"
ICON_KINDS = {"mdi:briefcase": WORK, "mdi:laptop": WORK, "mdi:office-building": WORK,
              "mdi:home-heart": FAMILY, "mdi:home-account": FAMILY}


def place_kind(zone: str | None, icon: str | None) -> str:
    """Not in a named place: elsewhere; a named one: work, family, or an
    errand (shops, sport, school run…) unless its icon says otherwise."""
    if zone in (None, *HOME_ZONES):
        return ELSEWHERE
    return ICON_KINDS.get(icon or "", ERRAND)


def kind_while(kind: str, working: bool) -> str:
    """At work by the calendar: work, wherever the phone says. A fix frozen
    while driving (iCloud, 16/12) once made Chloé "on an errand" by a school."""
    return WORK if working else kind


@dataclass(frozen=True)
class Fix:
    km: float
    at: datetime


@dataclass
class Track:
    fixes: list[Fix] = field(default_factory=list)
    seen: datetime | None = None
    zone: str | None = None
    kind: str = ELSEWHERE
    departed: datetime | None = None  # left a named place
    pace_kmh: float | None = None  # armed approach
    closest_km: float | None = None
    start_km: float | None = None  # where the approach began
    slept_km: float | None = None  # last night, away from home
    route_eta: datetime | None = None
    route_at: datetime | None = None
    route_km: float | None = None

    @property
    def km(self) -> float | None:
        return self.fixes[-1].km if self.fixes else None

    def fresh(self, now: datetime) -> bool:
        return self.km is not None and self.seen is not None and now - self.seen <= FRESH

    def release(self) -> None:
        self.pace_kmh = self.closest_km = self.start_km = None
        self.route_eta = self.route_at = self.route_km = None
        self.departed = None

    def leaving_stay(self) -> bool:
        """Closer than the stay by more than an outing."""
        base = self.slept_km if self.slept_km is not None else self.start_km
        if base is None or self.km is None:
            return False
        return self.km <= base - min(STAY_DROP_KM, base / 2)


@dataclass
class Whereabouts:
    tracks: dict[str, Track] = field(default_factory=dict)
    band: str = UNKNOWN

    def feed(self, person: str, km: float | None, at: datetime,
             seen: datetime | None = None, zone: str | None = None,
             kind: str = ELSEWHERE) -> None:
        track = self.tracks.setdefault(person, Track())
        if km is None:
            self.tracks[person] = Track(slept_km=track.slept_km)
            return
        track.seen = max(seen or at, track.seen or at)
        track.kind = kind
        if km <= AT_HOME_KM:
            track.slept_km = None
        if zone != track.zone:
            if track.zone not in (None, *HOME_ZONES) and zone == "not_home":
                track.departed = at
            track.zone = zone
        if track.fixes and abs(track.fixes[-1].km - km) < 0.05:
            return
        track.fixes.append(Fix(km, at))
        del track.fixes[:-2]
        _approach(track)

    # ------------------------------------------------------------- band

    def locate(self, now: datetime, near_km: float, far_km: float) -> str:
        tracks = list(self.tracks.values())
        if now.hour in ASLEEP_HOURS:
            for track in tracks:
                # On the way home at that hour is not asleep.
                if (track.km is not None and track.km > AT_HOME_KM
                        and track.pace_kmh is None and track.route_eta is None):
                    track.slept_km = track.km
        fresh = [t.km for t in tracks if t.fresh(now) and t.km is not None]
        self.band = _band(self.band, tracks, fresh, now, near_km, far_km)
        return self.band

    def nearby(self, now: datetime, near_km: float) -> str | None:
        """Why the house may stay warm while out: someone fresh within reach
        on an errand (``course``), or somewhere unknown (``ailleurs``).
        At work or with family, the absence tiers apply."""
        reach = near_km * (EXIT_NEAR if self.band == NEAR else 1.0)
        kinds = {t.kind for t in self.tracks.values()
                 if t.fresh(now) and t.km is not None and t.km <= reach}
        if ERRAND in kinds:
            return ERRAND
        return ELSEWHERE if ELSEWHERE in kinds else None

    def nearest_km(self, now: datetime) -> float | None:
        fresh = [t.km for t in self.tracks.values() if t.fresh(now) and t.km is not None]
        return min(fresh) if fresh else None

    def slept(self) -> dict[str, float]:
        """Where each slept, away from home: kept across restarts."""
        return {person: track.slept_km for person, track in self.tracks.items()
                if track.slept_km is not None}

    def load_slept(self, slept: dict[str, float]) -> None:
        for person, km in slept.items():
            self.tracks.setdefault(person, Track()).slept_km = km

    # ---------------------------------------------------------- arrival

    def arriving(self, now: datetime, *, stay: bool = False) -> datetime | None:
        """The earliest arrival of someone on their way home. On a ``stay``,
        or having slept away, an outing around the place is not a return."""
        due = [eta for track in self.tracks.values()
               if (eta := _eta(track, now)) is not None
               and (track.leaving_stay() or not (stay or track.slept_km is not None))]
        return min(due) if due else None

    def wants_route(self, person: str, now: datetime) -> bool:
        """Worth a route time now: moving home or just left a place."""
        track = self.tracks.get(person)
        if track is None or not track.fresh(now) or (track.km or 0) <= MIN_DROP_KM:
            return False
        moving = track.pace_kmh is not None or (
            track.departed is not None and now - track.departed <= DEPARTED_FOR)
        if not moving:
            return False
        if track.route_at is not None and now - track.route_at < ROUTE_EVERY:
            return False
        return track.route_km is None or abs((track.km or 0) - track.route_km) >= ROUTE_MOVED_KM

    def set_route(self, person: str, seconds: float, now: datetime) -> None:
        track = self.tracks.get(person)
        if track is None or track.km is None:
            return
        track.route_eta = now + timedelta(seconds=seconds)
        track.route_at, track.route_km = now, track.km
        if track.closest_km is None:
            track.closest_km = track.km
        if track.start_km is None:
            track.start_km = track.km

    def route_asked(self, person: str, now: datetime) -> None:
        """A request went out (answered or not): not again before ROUTE_EVERY."""
        track = self.tracks.get(person)
        if track is not None:
            track.route_at, track.route_km = now, track.km


def _approach(track: Track) -> None:
    last = track.fixes[-1]
    if track.closest_km is not None and last.km >= track.closest_km + AWAY_KM:
        track.release()  # turned back
    if track.closest_km is not None:
        track.closest_km = min(track.closest_km, last.km)
    if track.pace_kmh is not None or len(track.fixes) < 2:
        return
    before = track.fixes[0]
    gap, drop = last.at - before.at, before.km - last.km
    if drop < MIN_DROP_KM or gap <= timedelta(0) or gap > FIX_MAX_GAP:
        return
    speed = drop / (gap.total_seconds() / 3600)
    track.pace_kmh = min(max(speed, SPEED_KMH[0]), SPEED_KMH[1])
    track.closest_km = last.km if track.closest_km is None else min(track.closest_km, last.km)
    if track.start_km is None:
        track.start_km = before.km


def _eta(track: Track, now: datetime) -> datetime | None:
    last = track.fixes[-1] if track.fixes else None
    if last is None or not track.fresh(now) or last.km <= AT_HOME_KM:
        return None
    if track.route_eta is not None:
        # The route was asked at route_km; what was driven since counts.
        eta = track.route_eta
    elif track.pace_kmh is not None:
        eta = last.at + timedelta(hours=last.km / track.pace_kmh)
    else:
        return None
    if now > eta + ARRIVAL_GRACE:
        track.release()
        return None
    return max(eta, now)


def _band(prior: str, tracks: list[Track], fresh: list[float], now: datetime,
          near_km: float, far_km: float) -> str:
    if prior == FAR:
        if fresh and min(fresh) < far_km * EXIT_FAR:
            pass  # back within reach: decided below
        elif any(t.seen is not None and now - t.seen <= FAR_SILENT for t in tracks):
            return FAR
        else:
            return UNKNOWN
    if not fresh:
        return UNKNOWN
    nearest = min(fresh)
    if nearest <= near_km * (EXIT_NEAR if prior == NEAR else 1.0):
        return NEAR
    if tracks and len(fresh) == len(tracks) and nearest >= far_km:
        return FAR
    return MID
