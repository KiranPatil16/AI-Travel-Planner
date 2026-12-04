import csv
from pathlib import Path

DEFAULT_CSV = Path(__file__).parent / "data" / "india_attractions.csv"


def normalize(value):
    return " ".join(str(value or "").casefold().split())


def feature_type_for(category):
    category = normalize(category)

    allowed_categories = {
        "temple": "verified_cultural_site",
        "heritage": "historic_feature",
    }

    return allowed_categories.get(category)


def find_verified_attractions(destination, state, csv_path=DEFAULT_CSV):
    results = []

    if not csv_path.exists() or not state:
        return results

    with csv_path.open("r", encoding="utf-8-sig", newline="") as file:
        for row in csv.DictReader(file):
            if normalize(row.get("destination")) != normalize(destination):
                continue
            if normalize(row.get("state")) != normalize(state):
                continue
            if row.get("identity_status", "").strip().lower() != "verified":
                continue
            if row.get("locality_status", "").strip().lower() != "confirmed":
                continue
            if row.get("access_status", "").strip().lower() != "confirmed_public":
                continue

            source_url = row.get("source_url", "").strip()
            locality = row.get("locality", "").strip()
            attraction_name = row.get("attraction_name", "").strip()
            feature_type = feature_type_for(row.get("category"))

            if not source_url.startswith("https://"):
                continue
            if not locality or not attraction_name or not feature_type:
                continue

            lat = row.get("latitude", "").strip()
            lon = row.get("longitude", "").strip()

            if bool(lat) != bool(lon):
                continue

            latitude = longitude = None

            if lat and lon:
                try:
                    latitude, longitude = float(lat), float(lon)
                except ValueError:
                    continue

                if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                    continue
                if row.get("coordinate_status", "").strip().lower() != "verified":
                    continue

            results.append({
                **row,
                "latitude": latitude,
                "longitude": longitude,
                "feature_type": feature_type,
                "map_ready": latitude is not None and longitude is not None,
            })

    return results
