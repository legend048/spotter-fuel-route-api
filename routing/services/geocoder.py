import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import requests
from django.conf import settings
from django.core.cache import cache

from routing.services.city_normalizer import (
    NON_US_PROVINCES,
    normalize_city,
    parse_us_state_code,
    spaceless_city,
)
from routing.services.exceptions import (
    ExternalRoutingError,
    InvalidLocationError,
    LocationOutsideUSAError,
)

NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"
REQUEST_HEADERS = {"User-Agent": "SpotterFuelRouteAPI/1.0"}
_COORD_PATTERN = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")
_US_COUNTRY_TOKENS = frozenset(
    {"us", "usa", "united states", "united states of america"}
)
_FOREIGN_COUNTRY_TOKENS = frozenset(
    {
        "canada",
        "mexico",
        "mx",
        "uk",
        "united kingdom",
        "england",
        "scotland",
        "wales",
        "ireland",
        "france",
        "germany",
        "spain",
        "italy",
        "india",
        "australia",
        "japan",
        "china",
        "brazil",
    }
)

_session = requests.Session()
_session.headers.update(REQUEST_HEADERS)
_places_cache: dict[str, dict[str, list[float]]] | None = None


@dataclass(frozen=True, slots=True)
class ResolvedLocation:
    query: str
    display_name: str
    latitude: float
    longitude: float


def _load_places() -> dict[str, dict[str, list[float]]]:
    global _places_cache
    if _places_cache is None:
        places_path = Path(settings.DATA_DIR) / "us_places.json"
        if places_path.exists():
            _places_cache = json.loads(places_path.read_text(encoding="utf-8"))
        else:
            _places_cache = {"exact": {}, "compact": {}}
    return _places_cache


def _lookup_local_place(city: str, state_code: str) -> tuple[float, float] | None:
    places = _load_places()
    exact_key = f"{state_code}|{normalize_city(city)}"
    coords = places["exact"].get(exact_key)
    if coords is None:
        compact_key = f"{state_code}|{spaceless_city(city)}"
        coords = places["compact"].get(compact_key)
    if coords is None:
        return None
    return float(coords[0]), float(coords[1])


def _resolve_coordinates(
    raw: str, lat: float, lon: float
) -> tuple[ResolvedLocation, int]:
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise InvalidLocationError(f"Coordinates out of range: '{raw}'.")
    # Quick bounding box check covering contiguous US, Alaska, and Hawaii.
    if not (18.0 <= lat <= 72.0 and -179.5 <= lon <= -65.0):
        raise LocationOutsideUSAError(f"Location '{raw}' is outside the USA.")

    cache_key = f"geocode:rev:v1:{lat:.4f},{lon:.4f}"
    cached = cache.get(cache_key)
    if cached is not None:
        if cached["country_code"] != "us":
            raise LocationOutsideUSAError(f"Location '{raw}' is outside the USA.")
        return ResolvedLocation(raw, cached["display_name"], lat, lon), 0

    try:
        resp = _session.get(
            NOMINATIM_REVERSE_URL,
            params={"lat": lat, "lon": lon, "format": "jsonv2"},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        raise ExternalRoutingError(
            f"Geocoding service failed for '{raw}': {exc}"
        ) from exc

    country_code = str(data.get("address", {}).get("country_code", "")).lower()
    display_name = str(data.get("display_name", f"{lat:.4f}, {lon:.4f}"))
    cache.set(cache_key, {"country_code": country_code, "display_name": display_name})
    if country_code != "us":
        raise LocationOutsideUSAError(f"Location '{raw}' is outside the USA.")
    return ResolvedLocation(raw, display_name, lat, lon), 1


def resolve_us_location(raw_query: str) -> tuple[ResolvedLocation, int]:
    raw = (raw_query or "").strip()
    if not raw:
        raise InvalidLocationError("Location cannot be empty.")

    # Case 1: Raw coordinate pair "lat, lon".
    coord_match = _COORD_PATTERN.match(raw)
    if coord_match:
        lat = float(coord_match.group(1))
        lon = float(coord_match.group(2))
        return _resolve_coordinates(raw, lat, lon)

    # Case 2: "City, State" or "City, State, USA" lookup against offline US gazetteer.
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) >= 2:
        last_lower = parts[-1].lower()
        if last_lower in _FOREIGN_COUNTRY_TOKENS:
            raise LocationOutsideUSAError(f"Location '{raw}' is outside the USA.")
        if last_lower in _US_COUNTRY_TOKENS:
            parts = parts[:-1]

    if len(parts) == 2:
        city_part, state_part = parts[0], parts[1]
        state_upper = state_part.upper()
        if (
            state_upper in NON_US_PROVINCES
            or state_part.lower() in _FOREIGN_COUNTRY_TOKENS
        ):
            raise LocationOutsideUSAError(f"Location '{raw}' is outside the USA.")
        state_code = parse_us_state_code(state_part)
        if state_code is not None:
            coords = _lookup_local_place(city_part, state_code)
            if coords is not None:
                display = f"{city_part.title()}, {state_code}, USA"
                return ResolvedLocation(raw, display, coords[0], coords[1]), 0

    # Case 3: General address/landmark via Nominatim global search + country_code check.
    query_digest = hashlib.sha256(raw.lower().encode("utf-8")).hexdigest()[:24]
    cache_key = f"geocode:v1:{query_digest}"
    cached = cache.get(cache_key)
    if cached is not None:
        if cached.get("not_found"):
            raise InvalidLocationError(f"Could not find location: '{raw}'.")
        if cached["country_code"] != "us":
            raise LocationOutsideUSAError(f"Location '{raw}' is outside the USA.")
        return (
            ResolvedLocation(raw, cached["display_name"], cached["lat"], cached["lon"]),
            0,
        )

    try:
        resp = _session.get(
            NOMINATIM_SEARCH_URL,
            params={"q": raw, "format": "jsonv2", "addressdetails": 1, "limit": 1},
            timeout=10,
        )
        resp.raise_for_status()
        results = resp.json()
    except requests.RequestException as exc:
        raise ExternalRoutingError(
            f"Geocoding service failed for '{raw}': {exc}"
        ) from exc

    if not results:
        cache.set(cache_key, {"not_found": True})
        raise InvalidLocationError(f"Could not find location: '{raw}'.")

    top = results[0]
    country_code = str(top.get("address", {}).get("country_code", "")).lower()
    display_name = str(top.get("display_name", raw))
    lat = float(top["lat"])
    lon = float(top["lon"])
    cache.set(
        cache_key,
        {
            "country_code": country_code,
            "display_name": display_name,
            "lat": lat,
            "lon": lon,
        },
    )

    if country_code != "us":
        raise LocationOutsideUSAError(f"Location '{raw}' is outside the USA.")
    return ResolvedLocation(raw, display_name, lat, lon), 1
