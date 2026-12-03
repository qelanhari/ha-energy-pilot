"""Reading configured entities: a value, or None when there is nothing to say.

Shared by the router and the battery. Unread is never zero: a missing
reading taken for 0 W once turned a dishwasher detector into an oven one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry

from .const import entry_value
from .logic.residual import to_watts

# Reads one entity's state, or None when it has nothing to say.
Reader = Callable[[str | None], Any]


class Readings:
    """The entry's configured entities, read through the coordinator's reader."""

    def __init__(self, entry: ConfigEntry, state: Reader) -> None:
        self.entry = entry
        self._state = state

    def entity(self, key: str) -> str | None:
        return entry_value(self.entry, key) or None

    def number(self, key: str) -> float | None:
        state = self._state(self.entity(key))
        try:
            return float(state.state) if state is not None else None
        except ValueError:
            return None

    def watts(self, key: str) -> float | None:
        state = self._state(self.entity(key))
        try:
            return (to_watts(float(state.state), state.attributes.get("unit_of_measurement"))
                    if state is not None else None)
        except ValueError:
            return None

    def text(self, key: str) -> str | None:
        return self.text_of(self.entity(key))

    def text_of(self, entity_id: str | None) -> str | None:
        """An entity's state by its id, for settings that list several."""
        state = self._state(entity_id)
        return state.state if state is not None else None

    def is_on(self, key: str) -> bool | None:
        state = self._state(self.entity(key))
        return None if state is None else state.state == "on"
