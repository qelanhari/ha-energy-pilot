"""The clim drawing while no room asks for it.

Pure — no `homeassistant` import.

Overkiz gives no per-zone demand; ha-atlantic ≥ 1.4.6 infers it from each
zone's regulation (starts 0.3 °C short of its setpoint, stops 0.2 °C past),
which agrees with the clim's meter 91 % of the minutes. What is left — the
clim drawing with every room satisfied, for long — is worth a look: a zone
stuck, a thermostat misread, a defrost that does not end. Over 10 days of
December, 152 such minutes, none lasting 15.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

DRAW_W = 300.0
HELD = timedelta(minutes=15)


@dataclass
class ClimWatch:
    since: datetime | None = None  # drawing without demand since

    def feed(self, now: datetime, watts: float | None, calling: bool | None) -> None:
        """``calling``: some zone conditions its room; None while unread."""
        if watts is None or calling is None:
            return
        if watts >= DRAW_W and not calling:
            self.since = self.since or now
        else:
            self.since = None

    def alert(self, now: datetime) -> bool:
        return self.since is not None and now - self.since >= HELD
