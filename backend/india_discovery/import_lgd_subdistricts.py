import csv
import json
import time
import urllib.request
import urllib.error
from pathlib import Path
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

BASE_URL = "https://india-lgd-index-api.vercel.app/v1"
DATA_DIR = Path(__file__).parent / "data"
CACHE_DIR = DATA_DIR / "lgd_subdistrict_cache"

DISTRICTS_FILE = DATA_DIR / "india_districts.csv"
OUTPUT_FILE = DATA_DIR / "india_subdistricts.csv"
METADATA_FILE = DATA_DIR / "india_lgd_subdistrict_metadata.json"

REQUEST_DELAY = 2
MAX_ATTEMPTS = 6


def retry_after_seconds(value):
    if not value:
        return None

    try:
        return max(0, float(value))
    except ValueError:
        try:
            retry_date = parsedate_to_datetime(value)
            if retry_date.tzinfo is None:
                retry_date = retry_date.replace(tzinfo=timezone.utc)
            return max(
                0,
                (retry_date - datetime.now(timezone.utc)).total_seconds()
            )
        except Exception:
            return None


def fetch_json(url):
    last_error = None

    for attempt in range(MAX_ATTEMPTS):
        # Keep requests spaced apart, including retries.
        time.sleep(REQUEST_DELAY)

        request = urllib.request.Request(
            url,
            headers={"User-Agent": "VoyageAI-India-Discovery/1.0"}
        )

        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                return json.loads(response.read().decode("utf-8"))

        except urllib.error.HTTPError as exc:
            last_error = exc

            if exc.code == 429:
                server_delay = retry_after_seconds(
                    exc.headers.get("Retry-After")
                )
                fallback_delay = min(60 * (2 ** attempt), 900)
                delay = max(server_delay or 0, fallback_delay)

                print(
                    f"HTTP 429 rate limit. Waiting {delay:.0f} seconds "
                    f"before retry {attempt + 1}/{MAX_ATTEMPTS}."
                )

            else:
                delay = min(3 * (2 ** attempt), 60)
                print(
                    f"HTTP {exc.code}. Waiting {delay:.0f} seconds "
                    f"before retry {attempt + 1}/{MAX_ATTEMPTS}."
                )

            if attempt < MAX_ATTEMPTS - 1:
                time.sleep(delay)

        except Exception as exc:
            last_error = exc
            delay = min(3 * (2 ** attempt), 60)

            if attempt < MAX_ATTEMPTS - 1:
                print(
                    f"Request error: {exc}. "
                    f"Retrying in {delay} seconds."
                )
                time.sleep(delay)

    raise RuntimeError(f"Request failed: {url}: {last_error}")


def validate_response(result, district):
    if not isinstance(result, dict) or not result.get("success"):
        return False

    records = result.get("data")
    metadata = result.get("meta")

    if not isinstance(records, list) or not isinstance(metadata, dict):
        return False

    if metadata.get("count") != len(records):
        return False

    for row in records:
        if str(row.get("district_code")) != district["district_code"]:
            return False
        if str(row.get("state_code")) != district["state_code"]:
            return False
        if not row.get("code") or not row.get("name"):
            return False

    return True


def fetch_district(district):
    code = district["district_code"]
    cache_file = CACHE_DIR / f"{code}.json"

    if cache_file.exists():
        try:
            result = json.loads(cache_file.read_text(encoding="utf-8"))
            if validate_response(result, district):
                return district, result, "cached"
        except Exception:
            pass

    url = f"{BASE_URL}/subdistricts?district={code}"
    result = fetch_json(url)

    if not validate_response(result, district):
        raise ValueError(
            f"Invalid LGD response for {district['district_name']} "
            f"(district code {code})"
        )

    cache_file.write_text(
        json.dumps(result, ensure_ascii=False),
        encoding="utf-8"
    )

    return district, result, "downloaded"


def main():
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    with DISTRICTS_FILE.open(encoding="utf-8-sig", newline="") as file:
        districts = list(csv.DictReader(file))

    if len(districts) != 784:
        raise ValueError(
            f"Expected 784 districts, found {len(districts)}"
        )

    cached_count = sum(
        1 for district in districts
        if (CACHE_DIR / f"{district['district_code']}.json").exists()
    )

    print(f"Total districts: {len(districts)}")
    print(f"Existing cache files: {cached_count}")
    print("Processing sequentially; cached responses will be reused.")
    print(f"Delay between requests: {REQUEST_DELAY} seconds.")

    all_rows = []
    source_dates = set()
    completed = 0
    downloaded = 0
    failed = []

    for district in districts:
        try:
            district, result, status = fetch_district(district)
            records = result["data"]
            source_dates.add(result["meta"].get("source_date"))

            if status == "downloaded":
                downloaded += 1

            for record in records:
                all_rows.append({
                    "state_code": district["state_code"],
                    "state_name": district["state_name"],
                    "district_code": district["district_code"],
                    "district_name": district["district_name"],
                    "subdistrict_code": str(record["code"]),
                    "subdistrict_name": record["name"],
                    "source": "Ministry of Panchayati Raj - LGD",
                    "source_date": result["meta"].get("source_date", ""),
                })

            completed += 1
            print(
                f"[{completed}/{len(districts)}] "
                f"{district['district_name']}, "
                f"{district['state_name']}: {len(records)} sub-districts "
                f"({status})"
            )

        except Exception as exc:
            failed.append({
                "district_code": district["district_code"],
                "district_name": district["district_name"],
                "state_name": district["state_name"],
                "error": str(exc),
            })
            print(
                f"FAILED: {district['district_name']}, "
                f"{district['state_name']}: {exc}"
            )

    print("\nDownloaded during this run:", downloaded)
    print("Successfully processed:", completed)
    print("Failed:", len(failed))

    if failed:
        print("\nImport incomplete. Successful responses remain cached.")
        print("Run the script again later to retry failed districts.")
        raise SystemExit(1)

    codes = [row["subdistrict_code"] for row in all_rows]

    if len(codes) != len(set(codes)):
        raise ValueError("Duplicate sub-district LGD codes detected.")

    all_rows.sort(key=lambda row: (
        row["state_name"].casefold(),
        row["district_name"].casefold(),
        row["subdistrict_name"].casefold()
    ))

    fields = [
        "state_code", "state_name",
        "district_code", "district_name",
        "subdistrict_code", "subdistrict_name",
        "source", "source_date"
    ]

    with OUTPUT_FILE.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(all_rows)

    metadata = {
        "source": "Ministry of Panchayati Raj - Local Government Directory",
        "official_directory": "https://lgdirectory.gov.in/",
        "data_mirror": "https://github.com/ramSeraph/opendata",
        "license": "GODL-India",
        "source_dates": sorted(x for x in source_dates if x),
        "districts_requested": len(districts),
        "districts_completed": completed,
        "districts_failed": len(failed),
        "subdistrict_count": len(all_rows),
        "unique_subdistrict_codes": len(set(codes)),
        "cache_directory": str(CACHE_DIR),
    }

    METADATA_FILE.write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )

    print("\n========== SUB-DISTRICT IMPORT VALIDATION ==========")
    print("Districts processed:", completed)
    print("Sub-districts:", len(all_rows))
    print("Unique LGD codes:", len(set(codes)))
    print("Source dates:", metadata["source_dates"])
    print("CSV:", OUTPUT_FILE)
    print("Metadata:", METADATA_FILE)
    print("\nImport completed successfully.")


if __name__ == "__main__":
    main()
