"""India-wide administrative lookup using Ministry of Panchayati Raj LGD data."""

import csv
import re
from functools import lru_cache
from pathlib import Path

DATA_DIR = Path(__file__).parent / "data"
DISTRICTS_FILE = DATA_DIR / "india_districts.csv"
SUBDISTRICTS_FILE = DATA_DIR / "india_subdistricts.csv"


def normalize(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


@lru_cache(maxsize=1)
def load_lgd_directory():
    """Load and validate the district and sub-district reference files."""
    if not DISTRICTS_FILE.exists() or not SUBDISTRICTS_FILE.exists():
        raise FileNotFoundError("LGD district or sub-district CSV is missing.")

    with DISTRICTS_FILE.open(encoding="utf-8-sig", newline="") as f:
        districts = list(csv.DictReader(f))

    with SUBDISTRICTS_FILE.open(encoding="utf-8-sig", newline="") as f:
        subdistricts = list(csv.DictReader(f))

    if not districts or not subdistricts:
        raise ValueError("LGD directory files are empty.")

    district_codes = {
        row["district_code"]
        for row in districts
        if row.get("district_code")
    }

    for row in subdistricts:
        if row.get("district_code") not in district_codes:
            raise ValueError(
                f"Unknown district code in sub-district CSV: "
                f"{row.get('district_code')}"
            )

    return districts, subdistricts


def resolve_administrative_area(destination, state=None, district=None):
    """Resolve an exact LGD state, district, or sub-district name.

    This is administrative identification only. It does not establish
    attraction identity, public access, or geographic coordinates.
    """
    requested = normalize(destination)
    requested_state = normalize(state)
    requested_district = normalize(district)

    if not requested:
        return None

    districts, subdistricts = load_lgd_directory()

    matches = []

    for row in subdistricts:
        if normalize(row.get("subdistrict_name")) != requested:
            continue
        if requested_state and normalize(row.get("state_name")) != requested_state:
            continue
        if requested_district and normalize(row.get("district_name")) != requested_district:
            continue

        matches.append({
            "level": "subdistrict",
            "name": row["subdistrict_name"],
            "state": row["state_name"],
            "state_code": row["state_code"],
            "district": row["district_name"],
            "district_code": row["district_code"],
            "subdistrict": row["subdistrict_name"],
            "subdistrict_code": row["subdistrict_code"],
            "source": row["source"],
            "source_date": row["source_date"],
        })

    if matches:
        if len(matches) == 1:
            return {"status": "matched", **matches[0]}

        return {
            "status": "ambiguous",
            "level": "subdistrict",
            "matches": matches,
        }

    district_matches = []

    for row in districts:
        if normalize(row.get("district_name")) != requested:
            continue
        if requested_state and normalize(row.get("state_name")) != requested_state:
            continue

        district_matches.append({
            "level": "district",
            "name": row["district_name"],
            "state": row["state_name"],
            "state_code": row["state_code"],
            "district": row["district_name"],
            "district_code": row["district_code"],
            "subdistrict": None,
            "subdistrict_code": None,
            "source": row["source"],
            "source_date": row["source_date"],
        })

    if district_matches:
        if len(district_matches) == 1:
            return {"status": "matched", **district_matches[0]}

        return {
            "status": "ambiguous",
            "level": "district",
            "matches": district_matches,
        }

    state_matches = {}

    for row in districts:
        if normalize(row.get("state_name")) == requested:
            state_matches[row["state_code"]] = {
                "level": "state",
                "name": row["state_name"],
                "state": row["state_name"],
                "state_code": row["state_code"],
                "district": None,
                "district_code": None,
                "subdistrict": None,
                "subdistrict_code": None,
                "source": row["source"],
                "source_date": row["source_date"],
            }

    if len(state_matches) == 1:
        return {"status": "matched", **next(iter(state_matches.values()))}

    return None
