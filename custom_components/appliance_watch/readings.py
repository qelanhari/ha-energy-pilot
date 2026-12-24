"""Reading configured entities: a value, or None when there is nothing to say.

Shared by the router and the battery. Unread is never zero: a missing
reading taken for 0 W once turned a dishwasher detector into an oven one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry

from .const import CONF_BOOST, entry_value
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

    def boost(self) -> float | None:
        """The water heater's boost: a number of days (Overkiz) or a switch (io card)."""
        if (self.entity(CONF_BOOST) or "").startswith("switch."):
            running = self.is_on(CONF_BOOST)
            return None if running is None else float(running)
        return self.number(CONF_BOOST)

    def total(self, key: str) -> float | None:
        """One entity or several, summed; None if none or any is unread."""
        setting = entry_value(self.entry, key)
        entities = [setting] if isinstance(setting, str) else list(setting or [])
        values = [self._number_of(entity) for entity in entities if entity]
        if not values or any(value is None for value in values):
            return None
        return sum(values)  # type: ignore[arg-type]

    def _number_of(self, entity_id: str | None) -> float | None:
        state = self._state(entity_id)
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

    def state_of(self, entity_id: str | None) -> Any:
        """An entity's whole state (attributes included), or None if unread."""
        return self._state(entity_id)

    def is_on(self, key: str) -> bool | None:
        state = self._state(self.entity(key))
        return None if state is None else state.state == "on"
