"""Where the household is, from each person's distance to home (Proximity).

Pure — no `homeassistant` import.

iCloud locates a phone every few minutes to half an hour; each new distance
is a fix. From the last two fixes of a person:

* **far**: everyone read is beyond ``far_km`` — a stay away, even without a
  calendar event (a weekend, a trip not written down);
* **arriving**: someone getting closer — at the pace between their two last
  fixes, clamped to a plausible road speed — is due home at that time; the
  preheat is timed on it. Fixes older than ``FIX_MAX_AGE`` say nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

MIN_DROP_KM = 2.0  # closer by less is GPS noise
FIX_MAX_GAP = timedelta(minutes=90)
FIX_MAX_AGE = timedelta(hours=2)
SPEED_KMH = (20.0, 110.0)
AT_HOME_KM = 0.5


@dataclass(frozen=True)
class Fix:
    km: float
    at: datetime


@dataclass
class Whereabouts:
    """The two last fixes of each tracked person."""

    fixes: dict[str, list[Fix]] = field(default_factory=dict)

    def feed(self, person: str, km: float | None, at: datetime) -> None:
        if km is None:
            self.fixes.pop(person, None)
            return
        last = self.fixes.setdefault(person, [])
        if last and abs(last[-1].km - km) < 0.05:
            return  # same reading
        last.append(Fix(km, at))
        del last[:-2]

    def far(self, far_km: float) -> bool:
        """Everyone read is beyond ``far_km`` (none read: not far)."""
        now = [fixes[-1].km for fixes in self.fixes.values() if fixes]
        return bool(now) and min(now) >= far_km

    def arriving(self, now: datetime) -> datetime | None:
        """The earliest arrival of someone on their way home."""
        due = [eta for fixes in self.fixes.values()
               if (eta := _eta(fixes, now)) is not None]
        return min(due) if due else None


def _eta(fixes: list[Fix], now: datetime) -> datetime | None:
    if len(fixes) < 2:
        return None
    before, last = fixes
    gap = last.at - before.at
    drop = before.km - last.km
    if (drop < MIN_DROP_KM or gap <= timedelta(0) or gap > FIX_MAX_GAP
            or now - last.at > FIX_MAX_AGE or last.km <= AT_HOME_KM):
        return None
    speed = min(max(drop / (gap.total_seconds() / 3600), SPEED_KMH[0]), SPEED_KMH[1])
    return max(last.at + timedelta(hours=last.km / speed), now)
