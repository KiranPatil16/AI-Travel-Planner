import csv
import json
import urllib.request
from pathlib import Path
from collections import Counter

BASE_URL = "https://india-lgd-index-api.vercel.app/v1"
DATA_DIR = Path(__file__).parent / "data"

STATES_URL = f"{BASE_URL}/states"
DISTRICTS_URL = f"{BASE_URL}/districts"


def fetch_json(url):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "VoyageAI-India-Discovery/1.0"}
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        return json.loads(response.read().decode("utf-8"))


def main():
    print("Downloading official LGD directory data...")

    states_result = fetch_json(STATES_URL)
    districts_result = fetch_json(DISTRICTS_URL)

    if not states_result.get("success") or not districts_result.get("success"):
        raise RuntimeError("LGD API did not return successful responses.")

    states = states_result.get("data", [])
    districts = districts_result.get("data", [])

    if len(states) != 36:
        raise ValueError(f"Expected 36 states/UTs; received {len(states)}")

    if len(districts) != districts_result.get("meta", {}).get("count"):
        raise ValueError("District count does not match API metadata.")

    state_codes = [str(s["code"]) for s in states]
    district_codes = [str(d["code"]) for d in districts]

    if len(state_codes) != len(set(state_codes)):
        raise ValueError("Duplicate state/UT codes detected.")

    if len(district_codes) != len(set(district_codes)):
        raise ValueError("Duplicate district codes detected.")

    state_by_code = {str(s["code"]): s for s in states}

    invalid = [
        d for d in districts
        if str(d.get("state_code", "")) not in state_by_code
    ]

    if invalid:
        raise ValueError(
            f"{len(invalid)} districts reference unknown state codes."
        )

    district_counts = Counter(str(d["state_code"]) for d in districts)

    missing_regions = [
        s["name"] for s in states
        if district_counts[str(s["code"])] == 0
    ]

    if missing_regions:
        raise ValueError(
            f"Regions without districts: {missing_regions}"
        )

    output = DATA_DIR / "india_districts.csv"
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    fields = [
        "state_code",
        "state_name",
        "region_type",
        "district_code",
        "district_name",
        "source",
        "source_date",
    ]

    rows = []

    for district in districts:
        state = state_by_code[str(district["state_code"])]

        rows.append({
            "state_code": str(state["code"]),
            "state_name": state["name"],
            "region_type": (
                "Union Territory" if state["type"] == "U" else "State"
            ),
            "district_code": str(district["code"]),
            "district_name": district["name"],
            "source": "Ministry of Panchayati Raj - LGD",
            "source_date": districts_result["meta"]["source_date"],
        })

    rows.sort(key=lambda r: (
        r["state_name"].casefold(),
        r["district_name"].casefold()
    ))

    with output.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    metadata = {
        "source": districts_result["meta"]["attribution"]["source"],
        "official_directory": districts_result["meta"]["attribution"]["lgd_url"],
        "data_mirror": districts_result["meta"]["attribution"]["data_mirror_url"],
        "license": districts_result["meta"]["attribution"]["license"],
        "source_date": districts_result["meta"]["source_date"],
        "ingested_at": districts_result["meta"]["ingested_at"],
        "state_count": len(states),
        "district_count": len(districts),
        "region_type_counts": {
            "states": sum(s["type"] == "S" for s in states),
            "union_territories": sum(s["type"] == "U" for s in states),
        },
    }

    metadata_path = DATA_DIR / "india_lgd_metadata.json"
    metadata_path.write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )

    print("\n========== LGD IMPORT VALIDATION ==========")
    print("States/UTs:", len(states))
    print("States:", metadata["region_type_counts"]["states"])
    print("Union Territories:", metadata["region_type_counts"]["union_territories"])
    print("Districts:", len(rows))
    print("Unique state codes:", len(set(state_codes)))
    print("Unique district codes:", len(set(district_codes)))
    print("Regions with districts:", len(district_counts))
    print("Source date:", metadata["source_date"])
    print("District CSV:", output)
    print("Metadata JSON:", metadata_path)
    print("\nImport completed successfully.")


if __name__ == "__main__":
    main()
