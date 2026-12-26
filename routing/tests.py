from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from routing.models import FuelStation
from routing.services.city_normalizer import normalize_city, spaceless_city
from routing.services.exceptions import LocationOutsideUSAError, UnreachableRouteError
from routing.services.geocoder import resolve_us_location
from routing.services.optimizer import _prune_bucketed_stations, optimize_fuel_stops
from routing.services.osrm import RouteData
from routing.services.spatial import CorridorStation, StationRecord, clear_station_index


def _make_station(
    opis_id: int, mile: float, price: float, lat: float = 40.0, lon: float = -90.0
) -> CorridorStation:
    return CorridorStation(
        station=StationRecord(
            opis_truckstop_id=opis_id,
            name=f"Station {opis_id}",
            address=f"I-80 EXIT {opis_id}",
            city="Testville",
            state="IL",
            rack_id=1,
            retail_price=price,
            latitude=lat,
            longitude=lon,
        ),
        distance_from_start_miles=mile,
        off_route_miles=1.0,
    )


class CityNormalizerAndGeocoderTests(TestCase):
    def setUp(self) -> None:
        cache.clear()

    def test_normalization_handles_abbreviations_and_spaces(self) -> None:
        self.assertEqual(normalize_city("St. Louis"), "saint louis")
        self.assertEqual(normalize_city("Ft. Worth city"), "fort worth")
        self.assertEqual(spaceless_city("De Forest"), "deforest")
        self.assertEqual(spaceless_city("Mc Leansville"), "mcleansville")

    def test_us_cities_resolve_locally_with_zero_external_calls(self) -> None:
        loc_ny, calls_ny = resolve_us_location("New York, NY")
        self.assertEqual(calls_ny, 0)
        self.assertAlmostEqual(loc_ny.latitude, 40.71, delta=0.2)
        self.assertAlmostEqual(loc_ny.longitude, -74.00, delta=0.2)

        loc_df, calls_df = resolve_us_location("De Forest, WI")
        self.assertEqual(calls_df, 0)
        self.assertIn("WI", loc_df.display_name)

        loc_la, calls_la = resolve_us_location("Los Angeles, CA")
        self.assertEqual(calls_la, 0)
        self.assertIn("CA", loc_la.display_name)

    def test_non_us_locations_rejected_immediately(self) -> None:
        with self.assertRaises(LocationOutsideUSAError):
            resolve_us_location("Toronto, ON")
        with self.assertRaises(LocationOutsideUSAError):
            resolve_us_location("London, UK")

    @patch("routing.services.geocoder._session.get")
    def test_nominatim_rejects_non_us_country_code(self, mock_get) -> None:
        mock_get.return_value.raise_for_status = lambda: None
        mock_get.return_value.json.return_value = [
            {
                "lat": "51.5074",
                "lon": "-0.1278",
                "display_name": "London, Greater London, United Kingdom",
                "address": {"country_code": "gb"},
            }
        ]
        with self.assertRaises(LocationOutsideUSAError):
            resolve_us_location("Big Ben London")


class RefuelingOptimizerTests(TestCase):
    def test_short_trip_under_500_miles_requires_zero_stops(self) -> None:
        stations = [_make_station(1, 150.0, 2.95)]
        result = optimize_fuel_stops(300.0, stations, max_range_miles=500.0, mpg=10.0)
        self.assertEqual(result.stops, [])
        self.assertAlmostEqual(result.total_fuel_cost_usd, 0.0)
        self.assertAlmostEqual(result.total_gallons_purchased, 0.0)
        self.assertAlmostEqual(result.ending_tank_gallons, 20.0)
        self.assertIsNotNone(result.cheapest_station_on_route)

    def test_strategic_early_topup_minimizes_total_cost(self) -> None:
        # 900 mi trip starting full (50 gal).
        # At mile 300: 20 gal left, price $2.80 -> top up 30 gal ($84.00) to reach 50 gal.
        # At mile 480: 32 gal left, price $4.50 -> buy only 10 gal ($45.00) to hit 900 mi.
        # Total = $129.00 (vs naive wait-until-480: 40 gal @ $4.50 = $180.00).
        stations = [
            _make_station(1, 300.0, 2.80),
            _make_station(2, 480.0, 4.50),
        ]
        result = optimize_fuel_stops(900.0, stations, max_range_miles=500.0, mpg=10.0)
        self.assertEqual(len(result.stops), 2)
        self.assertAlmostEqual(result.stops[0].gallons_purchased, 30.0, places=4)
        self.assertAlmostEqual(result.stops[0].cost_usd, 84.0, places=2)
        self.assertAlmostEqual(result.stops[1].gallons_purchased, 10.0, places=4)
        self.assertAlmostEqual(result.stops[1].cost_usd, 45.0, places=2)
        self.assertAlmostEqual(result.total_fuel_cost_usd, 129.0, places=2)
        self.assertAlmostEqual(result.ending_tank_gallons, 0.0, places=4)

    def test_equal_price_tie_break_minimizes_stops(self) -> None:
        # All stations cost $3.50 on a 950-mile trip.
        # Starting full (50 gal), car reaches mile 450 on the initial tank,
        # buys 45 gal once at mile 450, and reaches mile 950.
        stations = [
            _make_station(i, m, 3.50)
            for i, m in enumerate([150, 300, 450, 600, 750], 1)
        ]
        result = optimize_fuel_stops(950.0, stations, max_range_miles=500.0, mpg=10.0)
        self.assertEqual(len(result.stops), 1)
        self.assertEqual(
            result.stops[0].corridor_station.distance_from_start_miles, 450.0
        )
        self.assertAlmostEqual(result.stops[0].gallons_purchased, 45.0, places=4)

    def test_unreachable_gap_raises_error(self) -> None:
        stations = [_make_station(1, 520.0, 3.00)]
        with self.assertRaises(UnreachableRouteError):
            optimize_fuel_stops(900.0, stations, max_range_miles=500.0, mpg=10.0)

    def test_micro_stop_suppression_avoids_one_gallon_topoffs(self) -> None:
        # On a 700-mile trip starting full (50 gal), stations at mile 400 ($3.00) and
        # mile 410 ($3.01) should result in 1 clean stop at mile 400 rather than
        # stopping again 10 miles later for 1 gallon.
        stations = [
            _make_station(1, 400.0, 3.00),
            _make_station(2, 410.0, 3.01),
        ]
        result = optimize_fuel_stops(700.0, stations, max_range_miles=500.0, mpg=10.0)
        self.assertEqual(len(result.stops), 1)
        self.assertEqual(result.stops[0].corridor_station.distance_from_start_miles, 400.0)
        self.assertAlmostEqual(result.stops[0].gallons_purchased, 20.0, places=4)

    def test_three_mile_bucket_pruning_keeps_cheapest_and_preserves_reachability(self) -> None:
        # Three stations in the [300, 303) mile bucket should prune to the cheapest one.
        bucketed = _prune_bucketed_stations(
            [
                _make_station(1, 300.2, 3.40),
                _make_station(2, 301.4, 2.85),
                _make_station(3, 302.7, 3.15),
            ]
        )
        self.assertEqual(len(bucketed), 1)
        self.assertEqual(bucketed[0].station.opis_truckstop_id, 2)

        # Boundary safety: [498, 501) holds 499.5 ($3.50, reachable) and 500.8 ($2.90, past 500).
        # Fallback to 0.05-mile pruning keeps 499.5 so the 900-mile trip stays reachable.
        boundary_stations = [
            _make_station(10, 499.5, 3.50),
            _make_station(11, 500.8, 2.90),
        ]
        result = optimize_fuel_stops(900.0, boundary_stations, max_range_miles=500.0, mpg=10.0)
        self.assertEqual(
            [s.corridor_station.station.opis_truckstop_id for s in result.stops], [10, 11]
        )


class RouteAPIIntegrationTests(TestCase):
    def setUp(self) -> None:
        cache.clear()
        clear_station_index()
        self.client = APIClient()
        FuelStation.objects.create(
            opis_truckstop_id=101,
            name="Cheap Stop",
            address="I-80 EXIT 10",
            city="Des Moines",
            state="IA",
            rack_id=1,
            retail_price=2.85,
            latitude=41.0,
            longitude=-90.0,
        )
        FuelStation.objects.create(
            opis_truckstop_id=102,
            name="Expensive Stop",
            address="I-80 EXIT 20",
            city="Omaha",
            state="NE",
            rack_id=2,
            retail_price=4.40,
            latitude=41.0,
            longitude=-93.5,
        )

    def tearDown(self) -> None:
        clear_station_index()

    @patch("routing.services.planner.fetch_driving_route")
    def test_post_and_get_route_api_return_geojson_and_stops(self, mock_route) -> None:
        coords = [(41.0, -84.0), (41.0, -90.0), (41.0, -93.5), (41.0, -100.0)]
        mock_route.return_value = (
            RouteData(
                distance_miles=840.0,
                duration_hours=12.5,
                encoded_polyline="mockpoly",
                coordinates=coords,
            ),
            1,
        )

        post_resp = self.client.post(
            "/api/route/",
            {"start": "New York, NY", "finish": "Denver, CO"},
            format="json",
        )
        self.assertEqual(post_resp.status_code, 200)
        data = post_resp.json()
        self.assertEqual(data["meta"]["external_api_calls"], 1)
        self.assertEqual(data["map"]["geojson"]["type"], "FeatureCollection")
        self.assertIn("/api/route/map/?", data["map"]["interactive_map_url"])
        self.assertGreaterEqual(len(data["fuel_stops"]), 1)
        self.assertGreater(data["fuel_summary"]["total_fuel_cost_usd"], 0)

        get_resp = self.client.get(
            "/api/route/", {"start": "New York, NY", "finish": "Denver, CO"}
        )
        self.assertEqual(get_resp.status_code, 200)

    def test_non_us_city_returns_400(self) -> None:
        resp = self.client.post(
            "/api/route/",
            {"start": "Toronto, ON", "finish": "Chicago, IL"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("outside the USA", resp.json()["error"])

    @patch("routing.services.planner.fetch_driving_route")
    def test_map_html_endpoint_renders_leaflet(self, mock_route) -> None:
        mock_route.return_value = (
            RouteData(
                distance_miles=840.0,
                duration_hours=12.5,
                encoded_polyline="mockpoly",
                coordinates=[
                    (41.0, -84.0),
                    (41.0, -90.0),
                    (41.0, -93.5),
                    (41.0, -100.0),
                ],
            ),
            1,
        )
        resp = self.client.get(
            "/api/route/map/", {"start": "New York, NY", "finish": "Denver, CO"}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin"
        )
        self.assertContains(resp, "leaflet")
        self.assertContains(resp, "basemaps.cartocdn.com")
        self.assertContains(resp, "Optimal Fuel Stops")
