from dataclasses import dataclass

import requests
from django.core.cache import cache

from routing.services.exceptions import ExternalRoutingError, InvalidLocationError

OSRM_ROUTE_URL = "https://router.project-osrm.org/route/v1/driving"
METERS_PER_MILE = 1609.344
REQUEST_HEADERS = {"User-Agent": "SpotterFuelRouteAPI/1.0"}

_session = requests.Session()
_session.headers.update(REQUEST_HEADERS)


@dataclass(frozen=True, slots=True)
class RouteData:
    distance_miles: float
    duration_hours: float
    encoded_polyline: str
    coordinates: list[tuple[float, float]]  # (lat, lon)


def decode_polyline(encoded: str) -> list[tuple[float, float]]:
    coords: list[tuple[float, float]] = []
    index = 0
    lat = 0
    lon = 0
    length = len(encoded)

    while index < length:
        shift = 0
        result = 0
        while True:
            byte = ord(encoded[index]) - 63
            index += 1
            result |= (byte & 0x1F) << shift
            shift += 5
            if byte < 0x20:
                break
        lat += ~(result >> 1) if (result & 1) else (result >> 1)

        shift = 0
        result = 0
        while True:
            byte = ord(encoded[index]) - 63
            index += 1
            result |= (byte & 0x1F) << shift
            shift += 5
            if byte < 0x20:
                break
        lon += ~(result >> 1) if (result & 1) else (result >> 1)

        coords.append((lat / 1e5, lon / 1e5))

    return coords


def downsample_geojson_coords(
    coords: list[tuple[float, float]], max_points: int = 400
) -> list[list[float]]:
    if not coords:
        return []
    if len(coords) <= max_points:
        return [[round(lon, 5), round(lat, 5)] for lat, lon in coords]

    step = (len(coords) - 1) / (max_points - 1)
    sampled = [coords[int(round(i * step))] for i in range(max_points - 1)]
    sampled.append(coords[-1])
    return [[round(lon, 5), round(lat, 5)] for lat, lon in sampled]


def fetch_driving_route(
    start_lat: float, start_lon: float, finish_lat: float, finish_lon: float
) -> tuple[RouteData, int]:
    cache_key = (
        f"osrm:v1:{start_lat:.4f},{start_lon:.4f}:{finish_lat:.4f},{finish_lon:.4f}"
    )
    cached = cache.get(cache_key)
    if cached is not None:
        return cached, 0

    url = f"{OSRM_ROUTE_URL}/{start_lon:.6f},{start_lat:.6f};{finish_lon:.6f},{finish_lat:.6f}"
    try:
        resp = _session.get(
            url,
            params={"overview": "full", "geometries": "polyline"},
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
    except requests.RequestException as exc:
        raise ExternalRoutingError(f"Routing service request failed: {exc}") from exc

    code = payload.get("code")
    routes = payload.get("routes") or []
    if code == "NoRoute":
        raise InvalidLocationError("No drivable route found between start and finish.")
    if code != "Ok" or not routes:
        raise ExternalRoutingError(f"Routing service returned error code: {code}")

    best = routes[0]
    encoded = best["geometry"]
    route = RouteData(
        distance_miles=float(best["distance"]) / METERS_PER_MILE,
        duration_hours=float(best["duration"]) / 3600.0,
        encoded_polyline=encoded,
        coordinates=decode_polyline(encoded),
    )
    cache.set(cache_key, route)
    return route, 1
