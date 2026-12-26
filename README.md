# Spotter Fuel Route Optimizer API

Django 6.1 REST API that computes the most cost-effective fuel stops along a US driving route using `fuel-prices-for-be-assessment.csv`.

## Vehicle Assumptions
- Max range per full tank: `500` miles
- Fuel efficiency: `10` MPG (`50`-gallon tank)
- Starting state: full tank (`50` gal), optionally overridden via `initial_fuel_gallons` (`0` to `50`)

## Quickstart
```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py load_fuel_stations --reuse-places
.\.venv\Scripts\python.exe manage.py runserver
```

To rebuild `data/us_places.json` from US Census 2024 Gazetteer and GeoNames US postal data, omit `--reuse-places`.

## Architecture
- **Offline geocoding (`load_fuel_stations`)**: excludes Canadian rows (`AB, BC, MB, NB, NL, NS, NT, NU, ON, PE, QC, SK, YT`), deduplicates by `OPIS Truckstop ID` keeping the lowest `Retail Price`, and resolves city coordinates via Census 2024 Places + GeoNames US.
- **1 external API call per cold request**: `City, ST` and `City, State` inputs resolve locally from `data/us_places.json` (`0` geocoding calls), leaving **1** cached call to OSRM (`router.project-osrm.org`). Non-US inputs are rejected (`400`).
- **Spatial corridor search (`routing/services/spatial.py`)**: preloaded `0.25° x 0.25°` in-memory grid finds stations within `15` miles of the route polyline (widens to `30` miles if needed for reachability).
- **Optimal refueling (`routing/services/optimizer.py`)**: 3-mile highway bucket pruning (with automatic fallback to 0.05-mile co-location pruning on tight boundary gaps) ahead of `O(N * W)` window-bounded Khuller-Malekian-Mestre Dynamic Programming over the 500-mile range window `W`. Uses a virtual `$3.00` stop overhead so extra highway stops are only added when they save meaningful fuel (eliminating 1-gallon micro-stops). Reported `total_fuel_cost_usd` reflects pure pump spend (`gallons * price`).

## Endpoints
- `GET /` or `GET /api/route/map/?start=New+York,+NY&finish=Los+Angeles,+CA` — interactive Leaflet map UI
- `GET /api/route/?start=New+York,+NY&finish=Los+Angeles,+CA` — route, stops, cost, GeoJSON, and map URL
- `POST /api/route/` — JSON body `{"start": "New York, NY", "finish": "Los Angeles, CA"}`
- `GET /api/health/` — health status and loaded station count

## Verification
```powershell
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py test -v 2
```

Import `postman_collection.json` into Postman to demo all requests, including the built-in Visualizer table and interactive map link.

## 5-Minute Loom Checklist
1. Show `POST /api/route/` for `New York, NY` -> `Los Angeles, CA` in Postman (`external_api_calls: 1`).
2. Open the returned `interactive_map_url` to show the route line and numbered fuel stops.
3. Show `Dallas, TX` -> `Houston, TX` (`0` stops on a full tank) and `Toronto, ON` -> `Chicago, IL` (`400` validation).
4. Walk briefly through `load_fuel_stations.py`, `spatial.py`, `optimizer.py`, and `views.py`.
