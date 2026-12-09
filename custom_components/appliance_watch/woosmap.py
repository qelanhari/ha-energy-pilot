"""Driving time home, from Woosmap's Distance API (route endpoint).

Route: asked only when someone moves towards home or leaves a place (see
:mod:`logic.whereabouts`), at most every 10 min per person. Localities: the
place of a stop outside the zones, and the address of a calendar activity,
each looked up once and kept. Server side: the
private key goes in the ``X-Api-Key`` header, never in a URL or a log.
"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

from .logic.places import metres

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


NEARBY_URL = "https://api.woosmap.com/localities/nearby"
GEOCODE_URL = "https://api.woosmap.com/localities/geocode"


async def _get(session: aiohttp.ClientSession, key: str, url: str,
               params: dict[str, str]) -> dict[str, Any] | None:
    headers = {"X-Api-Key": key, "accept-language": "fr"}
    try:
        async with session.get(url, params=params, headers=headers, timeout=TIMEOUT) as response:
            if response.status != 200:
                _LOGGER.warning("Woosmap %s : HTTP %s", url.rsplit("/", 1)[-1], response.status)
                return None
            return await response.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.warning("Woosmap injoignable : %s", err)
        return None


async def nearest_poi(session: aiohttp.ClientSession, key: str, point: tuple[float, float],
                      radius_m: int = 100) -> tuple[str, list[str]] | None:
    """The closest point of interest (name, types), else the street address."""
    location = f"{point[0]:.6f},{point[1]:.6f}"
    body = await _get(session, key, NEARBY_URL, {
        "location": location, "types": "point_of_interest", "radius": str(radius_m),
        "limit": "20"})
    best: tuple[float, str, list[str]] | None = None
    for result in (body or {}).get("results") or []:
        where = ((result.get("geometry") or {}).get("location") or {})
        if "lat" not in where or "lng" not in where or not result.get("name"):
            continue
        gap = metres(point, (where["lat"], where["lng"]))
        if best is None or gap < best[0]:
            best = (gap, result["name"], list(result.get("types") or []))
    if best is not None:
        return best[1], best[2]
    body = await _get(session, key, GEOCODE_URL, {"latlng": location, "language": "fr"})
    results = (body or {}).get("results") or []
    if results and results[0].get("formatted_address"):
        return results[0]["formatted_address"], []
    return None


async def geocode(session: aiohttp.ClientSession, key: str,
                  address: str) -> tuple[float, float] | None:
    """An event's address to coordinates."""
    body = await _get(session, key, GEOCODE_URL, {"address": address, "language": "fr",
                                                  "components": "country:fr"})
    results = (body or {}).get("results") or []
    where = ((results[0].get("geometry") or {}).get("location") or {}) if results else {}
    if "lat" in where and "lng" in where:
        return float(where["lat"]), float(where["lng"])
    return None
