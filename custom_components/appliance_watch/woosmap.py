"""Driving time home, from Woosmap's Distance API (route endpoint).

Asked only when someone moves towards home or leaves a place (see
:mod:`logic.whereabouts`), at most every 10 min per person. Server side: the
private key goes in the ``X-Api-Key`` header, never in a URL or a log.
"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

ROUTE_URL = "https://api.woosmap.com/distance/route/json"
TIMEOUT = aiohttp.ClientTimeout(total=15)


async def route_seconds(session: aiohttp.ClientSession, key: str,
                        origin: tuple[float, float], home: tuple[float, float]) -> float | None:
    """Seconds by car from ``origin`` to ``home`` with traffic; None on failure."""
    params = {"origin": f"{origin[0]:.6f},{origin[1]:.6f}",
              "destination": f"{home[0]:.6f},{home[1]:.6f}",
              "mode": "driving", "departure_time": "now"}
    try:
        async with session.get(ROUTE_URL, params=params, headers={"X-Api-Key": key},
                               timeout=TIMEOUT) as response:
            if response.status != 200:
                _LOGGER.warning("Woosmap : HTTP %s", response.status)
                return None
            body: dict[str, Any] = await response.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.warning("Woosmap injoignable : %s", err)
        return None
    if body.get("status") != "OK" or not body.get("routes"):
        _LOGGER.warning("Woosmap : %s", body.get("status"))
        return None
    legs = body["routes"][0].get("legs") or []
    seconds = sum(leg.get("duration", {}).get("value", 0) for leg in legs)
    return float(seconds) if seconds > 0 else None
