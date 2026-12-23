import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings

from routing.models import FuelStation

CELL_DEG = 0.25
EARTH_RADIUS_MILES = 3958.7613
MILES_PER_DEG_LAT = 69.055
MILES_PER_DEG_LON_EQ = 69.172


@dataclass(frozen=True, slots=True)
class StationRecord:
    opis_truckstop_id: int
    name: str
    address: str
    city: str
    state: str
    rack_id: int
    retail_price: float
    latitude: float
    longitude: float


@dataclass(frozen=True, slots=True)
class CorridorStation:
    station: StationRecord
    distance_from_start_miles: float
    off_route_miles: float


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    rlat1 = math.radians(lat1)
    rlat2 = math.radians(lat2)
    dlat = rlat2 - rlat1
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2.0) ** 2
        + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(a)))


def _cell_key(lat: float, lon: float) -> tuple[int, int]:
    return (int(math.floor(lat / CELL_DEG)), int(math.floor(lon / CELL_DEG)))


class StationIndex:
    def __init__(self, stations: list[StationRecord]) -> None:
        self.stations = stations
        self.grid: dict[tuple[int, int], list[StationRecord]] = defaultdict(list)
        for st in stations:
            self.grid[_cell_key(st.latitude, st.longitude)].append(st)


_cached_index: StationIndex | None = None
_cached_db_count: int = -1


def clear_station_index() -> None:
    global _cached_index, _cached_db_count
    _cached_index = None
    _cached_db_count = -1


def _load_stations_from_db_or_json() -> tuple[list[StationRecord], int]:
    rows = list(
        FuelStation.objects.values_list(
            "opis_truckstop_id",
            "name",
            "address",
            "city",
            "state",
            "rack_id",
            "retail_price",
            "latitude",
            "longitude",
        )
    )
    if rows:
        return [StationRecord(*row) for row in rows], len(rows)

    json_path = Path(settings.DATA_DIR) / "fuel_stations.json"
    if not json_path.exists():
        return [], 0
    raw_items = json.loads(json_path.read_text(encoding="utf-8"))
    return [
        StationRecord(
            opis_truckstop_id=item["opis_truckstop_id"],
            name=item["name"],
            address=item["address"],
            city=item["city"],
            state=item["state"],
            rack_id=item["rack_id"],
            retail_price=item["retail_price"],
            latitude=item["latitude"],
            longitude=item["longitude"],
        )
        for item in raw_items
    ], 0


def get_station_index() -> StationIndex:
    global _cached_index, _cached_db_count
    if _cached_index is not None:
        if not getattr(settings, "TESTING", False):
            return _cached_index
        db_count = FuelStation.objects.count()
        if db_count == _cached_db_count:
            return _cached_index

    stations, db_count = _load_stations_from_db_or_json()
    _cached_index = StationIndex(stations)
    _cached_db_count = db_count
    return _cached_index


def _build_sampled_segments(
    coords: list[tuple[float, float]],
    total_distance_miles: float,
    sample_step_miles: float = 1.0,
) -> list[tuple[float, float, float, float, float, float]]:
    if len(coords) < 2:
        return []

    cumulative: list[float] = [0.0]
    for i in range(1, len(coords)):
        lat1, lon1 = coords[i - 1]
        lat2, lon2 = coords[i]
        cumulative.append(cumulative[-1] + haversine_miles(lat1, lon1, lat2, lon2))

    raw_total = cumulative[-1]
    if raw_total <= 0.0:
        return []
    scale = total_distance_miles / raw_total if total_distance_miles > 0 else 1.0

    # Sample route vertices spaced roughly sample_step_miles apart, always keeping endpoints.
    sampled_pts: list[tuple[float, float, float]] = [(coords[0][0], coords[0][1], 0.0)]
    last_mile = 0.0
    for i in range(1, len(coords) - 1):
        mile = cumulative[i] * scale
        if mile - last_mile >= sample_step_miles:
            sampled_pts.append((coords[i][0], coords[i][1], mile))
            last_mile = mile
    sampled_pts.append((coords[-1][0], coords[-1][1], total_distance_miles))

    segments: list[tuple[float, float, float, float, float, float]] = []
    for i in range(len(sampled_pts) - 1):
        lat1, lon1, m1 = sampled_pts[i]
        lat2, lon2, m2 = sampled_pts[i + 1]
        segments.append((lat1, lon1, m1, lat2, lon2, m2))
    return segments


def _point_to_segment_projection(
    plat: float,
    plon: float,
    lat1: float,
    lon1: float,
    m1: float,
    lat2: float,
    lon2: float,
    m2: float,
) -> tuple[float, float]:
    cos_lat = max(0.2, math.cos(math.radians(plat)))
    scale_x = MILES_PER_DEG_LON_EQ * cos_lat
    scale_y = MILES_PER_DEG_LAT

    ax = (lon1 - plon) * scale_x
    ay = (lat1 - plat) * scale_y
    bx = (lon2 - plon) * scale_x
    by = (lat2 - plat) * scale_y

    abx = bx - ax
    aby = by - ay
    ab_len_sq = abx * abx + aby * aby
    if ab_len_sq <= 1e-12:
        dist = math.hypot(ax, ay)
        return dist, m1

    t = -(ax * abx + ay * aby) / ab_len_sq
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0

    px = ax + t * abx
    py = ay + t * aby
    return math.hypot(px, py), m1 + t * (m2 - m1)


def find_corridor_stations(
    coords: list[tuple[float, float]],
    total_distance_miles: float,
    corridor_miles: float = 15.0,
) -> list[CorridorStation]:
    index = get_station_index()
    if not index.stations or len(coords) < 2:
        return []

    segments = _build_sampled_segments(
        coords, total_distance_miles, sample_step_miles=1.0
    )
    if not segments:
        return []

    # Map route segments into local 0.25-deg cells.
    seg_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for seg_idx, (lat1, lon1, _, lat2, lon2, _) in enumerate(segments):
        min_r = int(math.floor(min(lat1, lat2) / CELL_DEG))
        max_r = int(math.floor(max(lat1, lat2) / CELL_DEG))
        min_c = int(math.floor(min(lon1, lon2) / CELL_DEG))
        max_c = int(math.floor(max(lon1, lon2) / CELL_DEG))
        for r in range(min_r, max_r + 1):
            for c in range(min_c, max_c + 1):
                seg_grid[(r, c)].append(seg_idx)

    # Expand route cells by corridor_miles to gather candidate stations.
    mid_lat = sum(lat for lat, _ in coords) / len(coords)
    miles_per_cell_lat = MILES_PER_DEG_LAT * CELL_DEG
    miles_per_cell_lon = max(
        5.0, MILES_PER_DEG_LON_EQ * math.cos(math.radians(mid_lat)) * CELL_DEG
    )
    d_lat_cells = math.ceil(corridor_miles / miles_per_cell_lat)
    d_lon_cells = math.ceil(corridor_miles / miles_per_cell_lon)

    candidate_stations: dict[int, StationRecord] = {}
    visited_station_cells: set[tuple[int, int]] = set()
    for r, c in seg_grid:
        for nr in range(r - d_lat_cells, r + d_lat_cells + 1):
            for nc in range(c - d_lon_cells, c + d_lon_cells + 1):
                cell = (nr, nc)
                if cell in visited_station_cells:
                    continue
                visited_station_cells.add(cell)
                for st in index.grid.get(cell, ()):
                    candidate_stations[st.opis_truckstop_id] = st

    corridor: list[CorridorStation] = []
    for st in candidate_stations.values():
        sr, sc = _cell_key(st.latitude, st.longitude)
        nearby_seg_indices: set[int] = set()
        for nr in range(sr - d_lat_cells, sr + d_lat_cells + 1):
            for nc in range(sc - d_lon_cells, sc + d_lon_cells + 1):
                for seg_idx in seg_grid.get((nr, nc), ()):
                    nearby_seg_indices.add(seg_idx)
        if not nearby_seg_indices:
            continue

        best_dist = float("inf")
        best_mile = 0.0
        for seg_idx in nearby_seg_indices:
            lat1, lon1, m1, lat2, lon2, m2 = segments[seg_idx]
            dist, mile = _point_to_segment_projection(
                st.latitude, st.longitude, lat1, lon1, m1, lat2, lon2, m2
            )
            if dist < best_dist:
                best_dist = dist
                best_mile = mile

        if best_dist <= corridor_miles:
            corridor.append(
                CorridorStation(
                    station=st,
                    distance_from_start_miles=best_mile,
                    off_route_miles=best_dist,
                )
            )

    corridor.sort(
        key=lambda cs: (
            cs.distance_from_start_miles,
            cs.station.retail_price,
            cs.off_route_miles,
            cs.station.opis_truckstop_id,
        )
    )
    return corridor
