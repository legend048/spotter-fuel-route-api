import csv
import io
import json
import zipfile
from pathlib import Path

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from routing.models import FuelStation
from routing.services.city_normalizer import US_STATES, normalize_city, spaceless_city

GEONAMES_US_ZIP_URL = "https://download.geonames.org/export/zip/US.zip"
CENSUS_PLACES_ZIP_URL = (
    "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/"
    "2024_Gazetteer/2024_Gaz_place_national.zip"
)
REQUEST_HEADERS = {"User-Agent": "SpotterFuelRouteAPI/1.0"}


def _download_zip(url: str) -> zipfile.ZipFile:
    response = requests.get(url, headers=REQUEST_HEADERS, timeout=30)
    response.raise_for_status()
    return zipfile.ZipFile(io.BytesIO(response.content))


def _build_us_places() -> dict[str, dict[str, list[float]]]:
    exact: dict[str, list[float]] = {}
    compact: dict[str, list[float]] = {}

    def record(state: str, city: str, lat: float, lon: float, overwrite: bool) -> None:
        if state not in US_STATES:
            return
        norm = normalize_city(city)
        if not norm:
            return
        exact_key = f"{state}|{norm}"
        compact_key = f"{state}|{spaceless_city(city)}"
        coords = [round(lat, 6), round(lon, 6)]
        if overwrite or exact_key not in exact:
            exact[exact_key] = coords
        if overwrite or compact_key not in compact:
            compact[compact_key] = coords

    # Load GeoNames US postal places first (broad coverage including unincorporated towns).
    gn_zip = _download_zip(GEONAMES_US_ZIP_URL)
    with gn_zip.open("US.txt") as handle:
        for raw_line in handle.read().decode("utf-8", errors="replace").splitlines():
            parts = raw_line.split("\t")
            if len(parts) < 11:
                continue
            try:
                lat = float(parts[9])
                lon = float(parts[10])
            except ValueError:
                continue
            record(parts[4].strip().upper(), parts[2], lat, lon, overwrite=False)

    # Overlay US Census 2024 Gazetteer places so official city centroids take precedence.
    census_zip = _download_zip(CENSUS_PLACES_ZIP_URL)
    with census_zip.open("2024_Gaz_place_national.txt") as handle:
        lines = handle.read().decode("utf-8", errors="replace").splitlines()
    for line in lines[1:]:
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 10:
            continue
        try:
            lat = float(parts[-2])
            lon = float(parts[-1])
        except ValueError:
            continue
        record(parts[0].upper(), parts[3], lat, lon, overwrite=True)

    return {"exact": exact, "compact": compact}


def _lookup_coords(
    places: dict[str, dict[str, list[float]]], city: str, state: str
) -> tuple[float, float] | None:
    exact_key = f"{state}|{normalize_city(city)}"
    coords = places["exact"].get(exact_key)
    if coords is None:
        compact_key = f"{state}|{spaceless_city(city)}"
        coords = places["compact"].get(compact_key)
    if coords is None:
        return None
    return coords[0], coords[1]


class Command(BaseCommand):
    help = (
        "Build offline US gazetteer, geocode fuel CSV stations, and load into SQLite."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--csv",
            dest="csv_path",
            default=str(Path(settings.DATA_DIR) / "fuel-prices-for-be-assessment.csv"),
            help="Path to fuel-prices-for-be-assessment.csv",
        )
        parser.add_argument(
            "--reuse-places",
            action="store_true",
            help="Reuse existing data/us_places.json instead of downloading again.",
        )

    def handle(self, *args, **options) -> None:
        data_dir = Path(settings.DATA_DIR)
        data_dir.mkdir(parents=True, exist_ok=True)
        csv_path = Path(options["csv_path"])
        places_path = data_dir / "us_places.json"
        stations_json_path = data_dir / "fuel_stations.json"

        if not csv_path.exists():
            raise CommandError(f"CSV file not found: {csv_path}")

        if options["reuse_places"] and places_path.exists():
            self.stdout.write(f"Loading cached gazetteer from {places_path}...")
            places = json.loads(places_path.read_text(encoding="utf-8"))
        else:
            self.stdout.write(
                "Downloading GeoNames US and Census 2024 Gazetteer data..."
            )
            places = _build_us_places()
            places_path.write_text(
                json.dumps(places, separators=(",", ":")), encoding="utf-8"
            )
            self.stdout.write(
                f"Saved {len(places['exact'])} exact US place entries to {places_path.name}."
            )

        total_rows = 0
        us_rows = 0
        deduped: dict[int, dict] = {}

        with csv_path.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                total_rows += 1
                state = row["State"].strip().upper()
                if state not in US_STATES:
                    continue
                us_rows += 1
                try:
                    opis_id = int(row["OPIS Truckstop ID"].strip())
                    price = float(row["Retail Price"].strip())
                    rack_id = (
                        int(row["Rack ID"].strip()) if row["Rack ID"].strip() else 0
                    )
                except (ValueError, KeyError):
                    continue
                if price <= 0:
                    continue

                existing = deduped.get(opis_id)
                if existing is None or price < existing["retail_price"]:
                    deduped[opis_id] = {
                        "opis_truckstop_id": opis_id,
                        "name": " ".join(row["Truckstop Name"].split()),
                        "address": " ".join(row["Address"].split()),
                        "city": " ".join(row["City"].split()),
                        "state": state,
                        "rack_id": rack_id,
                        "retail_price": price,
                    }

        geocoded_records: list[dict] = []
        missing_cities: set[tuple[str, str]] = set()
        for station in sorted(deduped.values(), key=lambda s: s["opis_truckstop_id"]):
            coords = _lookup_coords(places, station["city"], station["state"])
            if coords is None:
                missing_cities.add((station["city"], station["state"]))
                continue
            station["latitude"] = coords[0]
            station["longitude"] = coords[1]
            geocoded_records.append(station)

        stations_json_path.write_text(
            json.dumps(geocoded_records, separators=(",", ":")), encoding="utf-8"
        )

        with transaction.atomic():
            FuelStation.objects.all().delete()
            FuelStation.objects.bulk_create(
                [FuelStation(**rec) for rec in geocoded_records], batch_size=1000
            )

        unique_count = len(deduped)
        matched_count = len(geocoded_records)
        pct = (matched_count / unique_count * 100.0) if unique_count else 0.0
        self.stdout.write(
            self.style.SUCCESS(
                f"CSV rows: {total_rows} | US rows: {us_rows} | "
                f"Unique US OPIS IDs: {unique_count} | "
                f"Geocoded: {matched_count}/{unique_count} ({pct:.2f}%)"
            )
        )
        if missing_cities:
            self.stdout.write(
                f"Unmatched cities ({len(missing_cities)}): {sorted(missing_cities)}"
            )
