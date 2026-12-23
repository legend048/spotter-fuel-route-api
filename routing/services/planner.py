import time

from routing.services.exceptions import UnreachableRouteError
from routing.services.geocoder import ResolvedLocation, resolve_us_location
from routing.services.optimizer import FuelStopPlan, optimize_fuel_stops
from routing.services.osrm import downsample_geojson_coords, fetch_driving_route
from routing.services.spatial import CorridorStation, find_corridor_stations

MAX_RANGE_MILES = 500.0
MPG = 10.0
TANK_CAPACITY_GALLONS = MAX_RANGE_MILES / MPG


def _serialize_stop(stop: FuelStopPlan) -> dict:
    st = stop.corridor_station.station
    return {
        "stop_number": stop.stop_number,
        "opis_truckstop_id": st.opis_truckstop_id,
        "name": st.name,
        "address": st.address,
        "city": st.city,
        "state": st.state,
        "lat": round(st.latitude, 6),
        "lon": round(st.longitude, 6),
        "distance_from_start_miles": round(
            stop.corridor_station.distance_from_start_miles, 2
        ),
        "off_route_miles": round(stop.corridor_station.off_route_miles, 2),
        "retail_price_per_gallon": round(st.retail_price, 4),
        "tank_on_arrival_gallons": round(stop.tank_on_arrival_gallons, 2),
        "gallons_purchased": round(stop.gallons_purchased, 2),
        "tank_on_departure_gallons": round(stop.tank_on_departure_gallons, 2),
        "cost_usd": stop.cost_usd,
    }


def _serialize_corridor_station(cs: CorridorStation | None) -> dict | None:
    if cs is None:
        return None
    st = cs.station
    return {
        "opis_truckstop_id": st.opis_truckstop_id,
        "name": st.name,
        "address": st.address,
        "city": st.city,
        "state": st.state,
        "lat": round(st.latitude, 6),
        "lon": round(st.longitude, 6),
        "distance_from_start_miles": round(cs.distance_from_start_miles, 2),
        "off_route_miles": round(cs.off_route_miles, 2),
        "retail_price_per_gallon": round(st.retail_price, 4),
    }


def _build_geojson(
    start: ResolvedLocation,
    finish: ResolvedLocation,
    coords: list[tuple[float, float]],
    serialized_stops: list[dict],
) -> dict:
    features: list[dict] = [
        {
            "type": "Feature",
            "properties": {"kind": "route"},
            "geometry": {
                "type": "LineString",
                "coordinates": downsample_geojson_coords(coords, max_points=400),
            },
        },
        {
            "type": "Feature",
            "properties": {"kind": "start", "label": start.display_name},
            "geometry": {
                "type": "Point",
                "coordinates": [round(start.longitude, 6), round(start.latitude, 6)],
            },
        },
        {
            "type": "Feature",
            "properties": {"kind": "finish", "label": finish.display_name},
            "geometry": {
                "type": "Point",
                "coordinates": [round(finish.longitude, 6), round(finish.latitude, 6)],
            },
        },
    ]

    for stop in serialized_stops:
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "kind": "fuel_stop",
                    "stop_number": stop["stop_number"],
                    "name": stop["name"],
                    "city": stop["city"],
                    "state": stop["state"],
                    "retail_price_per_gallon": stop["retail_price_per_gallon"],
                    "gallons_purchased": stop["gallons_purchased"],
                    "cost_usd": stop["cost_usd"],
                    "distance_from_start_miles": stop["distance_from_start_miles"],
                },
                "geometry": {
                    "type": "Point",
                    "coordinates": [stop["lon"], stop["lat"]],
                },
            }
        )

    return {"type": "FeatureCollection", "features": features}


def plan_fuel_route(
    start_query: str,
    finish_query: str,
    initial_fuel_gallons: float = TANK_CAPACITY_GALLONS,
) -> dict:
    t0 = time.perf_counter()
    external_calls = 0

    start, calls_s = resolve_us_location(start_query)
    external_calls += calls_s
    finish, calls_f = resolve_us_location(finish_query)
    external_calls += calls_f

    # Same start and finish short-circuits with 0 OSRM calls.
    if (
        abs(start.latitude - finish.latitude) < 1e-5
        and abs(start.longitude - finish.longitude) < 1e-5
    ):
        coords = [(start.latitude, start.longitude)]
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "start": {
                "query": start.query,
                "display_name": start.display_name,
                "lat": round(start.latitude, 6),
                "lon": round(start.longitude, 6),
            },
            "finish": {
                "query": finish.query,
                "display_name": finish.display_name,
                "lat": round(finish.latitude, 6),
                "lon": round(finish.longitude, 6),
            },
            "route": {
                "distance_miles": 0.0,
                "duration_hours": 0.0,
                "encoded_polyline": "",
            },
            "fuel_summary": {
                "vehicle_range_miles": MAX_RANGE_MILES,
                "mpg": MPG,
                "tank_capacity_gallons": TANK_CAPACITY_GALLONS,
                "initial_tank_gallons": round(initial_fuel_gallons, 2),
                "ending_tank_gallons": round(initial_fuel_gallons, 2),
                "total_trip_fuel_consumed_gallons": 0.0,
                "total_gallons_purchased": 0.0,
                "total_fuel_cost_usd": 0.0,
                "stops_count": 0,
                "cheapest_station_on_route": None,
            },
            "fuel_stops": [],
            "meta": {
                "external_api_calls": external_calls,
                "compute_time_ms": elapsed_ms,
                "corridor_miles_used": 0.0,
            },
            "map": {
                "interactive_map_url": None,
                "geojson": _build_geojson(start, finish, coords, []),
            },
        }

    route, calls_r = fetch_driving_route(
        start.latitude, start.longitude, finish.latitude, finish.longitude
    )
    external_calls += calls_r

    corridor_miles_used = 15.0
    corridor = find_corridor_stations(
        route.coordinates, route.distance_miles, corridor_miles=corridor_miles_used
    )
    try:
        opt = optimize_fuel_stops(
            total_distance_miles=route.distance_miles,
            corridor_stations=corridor,
            max_range_miles=MAX_RANGE_MILES,
            mpg=MPG,
            initial_tank_gallons=initial_fuel_gallons,
        )
    except UnreachableRouteError:
        corridor_miles_used = 30.0
        corridor = find_corridor_stations(
            route.coordinates, route.distance_miles, corridor_miles=corridor_miles_used
        )
        opt = optimize_fuel_stops(
            total_distance_miles=route.distance_miles,
            corridor_stations=corridor,
            max_range_miles=MAX_RANGE_MILES,
            mpg=MPG,
            initial_tank_gallons=initial_fuel_gallons,
        )

    serialized_stops = [_serialize_stop(stop) for stop in opt.stops]
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "start": {
            "query": start.query,
            "display_name": start.display_name,
            "lat": round(start.latitude, 6),
            "lon": round(start.longitude, 6),
        },
        "finish": {
            "query": finish.query,
            "display_name": finish.display_name,
            "lat": round(finish.latitude, 6),
            "lon": round(finish.longitude, 6),
        },
        "route": {
            "distance_miles": round(route.distance_miles, 2),
            "duration_hours": round(route.duration_hours, 2),
            "encoded_polyline": route.encoded_polyline,
        },
        "fuel_summary": {
            "vehicle_range_miles": MAX_RANGE_MILES,
            "mpg": MPG,
            "tank_capacity_gallons": TANK_CAPACITY_GALLONS,
            "initial_tank_gallons": round(opt.initial_tank_gallons, 2),
            "ending_tank_gallons": round(opt.ending_tank_gallons, 2),
            "total_trip_fuel_consumed_gallons": round(
                opt.total_trip_fuel_consumed_gallons, 2
            ),
            "total_gallons_purchased": round(opt.total_gallons_purchased, 2),
            "total_fuel_cost_usd": opt.total_fuel_cost_usd,
            "stops_count": len(serialized_stops),
            "cheapest_station_on_route": _serialize_corridor_station(
                opt.cheapest_station_on_route
            ),
        },
        "fuel_stops": serialized_stops,
        "meta": {
            "external_api_calls": external_calls,
            "compute_time_ms": elapsed_ms,
            "corridor_miles_used": corridor_miles_used,
        },
        "map": {
            "interactive_map_url": None,
            "geojson": _build_geojson(
                start, finish, route.coordinates, serialized_stops
            ),
        },
    }
