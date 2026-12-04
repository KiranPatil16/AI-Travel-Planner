import csv
from pathlib import Path
from collections import defaultdict

DATA = Path(__file__).parent / "data"

def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))

districts = read_csv(DATA / "india_districts.csv")
tracker = read_csv(DATA / "india_coverage.csv")
attractions = read_csv(DATA / "india_attractions.csv")

report = defaultdict(lambda: {
    "districts": set(),
    "destinations": set(),
    "in_progress": set(),
    "completed": set(),
    "verified": 0,
    "reference_only": 0,
})

# Use LGD names as the canonical list of 36 regions.
state_names = {
    row["state_name"].strip()
    for row in districts
}

for state in state_names:
    report[state]

# Count districts using official LGD state names.
for row in districts:
    state = row["state_name"].strip()
    report[state]["districts"].add(row["district_name"].strip())

# Count destinations only from destination-level tracker entries.
for row in tracker:
    if row.get("region_type", "").strip().lower() != "destination":
        continue

    state = row.get("state_or_ut", "").strip()
    destination = row.get("destination", "").strip()

    if state in report and destination:
        item = report[state]
        item["destinations"].add(destination)

        status = row.get("research_status", "").strip().lower()
        if status == "in_progress":
            item["in_progress"].add(destination)
        elif status == "completed":
            item["completed"].add(destination)

# Count attraction verification statuses.
for row in attractions:
    state = row.get("state", "").strip()
    if state not in report:
        continue

    identity = row.get("identity_status", "").strip().lower()
    locality = row.get("locality_status", "").strip().lower()
    access = row.get("access_status", "").strip().lower()

    if (
        identity == "verified"
        and locality == "confirmed"
        and access == "confirmed_public"
    ):
        report[state]["verified"] += 1
    elif identity == "reference_only":
        report[state]["reference_only"] += 1

fields = [
    "region", "districts_registered", "destinations_registered",
    "destinations_in_progress", "destinations_completed",
    "verified_attractions", "reference_only_attractions"
]

output = DATA / "india_coverage_report.csv"

with output.open("w", encoding="utf-8", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=fields)
    writer.writeheader()

    for state in sorted(report):
        item = report[state]
        writer.writerow({
            "region": state,
            "districts_registered": len(item["districts"]),
            "destinations_registered": len(item["destinations"]),
            "destinations_in_progress": len(item["in_progress"]),
            "destinations_completed": len(item["completed"]),
            "verified_attractions": item["verified"],
            "reference_only_attractions": item["reference_only"],
        })

print("\n========== INDIA DISCOVERY COVERAGE ==========")
print("States/UTs:", len(state_names))
print("Districts:", len(districts))
print("Destinations:", sum(len(x["destinations"]) for x in report.values()))
print("In progress:", sum(len(x["in_progress"]) for x in report.values()))
print("Completed:", sum(len(x["completed"]) for x in report.values()))
print("Verified attractions:", sum(x["verified"] for x in report.values()))
print("Reference-only attractions:", sum(x["reference_only"] for x in report.values()))
print("Report:", output)

print("\n========== DISTRICT COUNTS BY REGION ==========")
for state in sorted(report):
    print(f"{state}: {len(report[state]['districts'])}")
