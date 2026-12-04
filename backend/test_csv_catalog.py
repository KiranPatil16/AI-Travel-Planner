import csv

from india_discovery.csv_catalog import find_verified_attractions


def test_only_verified_public_attractions_are_returned(tmp_path):
    path = tmp_path / "test.csv"

    fields = [
        "state", "district", "destination", "attraction_name",
        "locality", "category", "latitude", "longitude",
        "source_url", "source_name", "identity_status",
        "locality_status", "access_status", "coordinate_status",
        "last_verified",
    ]

    rows = [
        {
            "state": "Karnataka",
            "destination": "Jamkhandi",
            "attraction_name": "Verified Heritage Site",
            "locality": "Jamkhandi",
            "category": "heritage",
            "identity_status": "verified",
            "locality_status": "confirmed",
            "access_status": "confirmed_public",
            "source_url": "https://example.org/place",
        },
        {
            "state": "Karnataka",
            "destination": "Jamkhandi",
            "attraction_name": "Unverified Heritage Site",
            "identity_status": "reference_only",
            "locality_status": "source_claimed",
            "access_status": "unknown",
            "source_url": "https://example.org/place2",
        },
    ]

    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    results = find_verified_attractions("Jamkhandi", "Karnataka", path)

    assert len(results) == 1
    assert results[0]["attraction_name"] == "Verified Heritage Site"
    assert results[0]["map_ready"] is False


def test_wrong_destination_returns_no_results(tmp_path):
    path = tmp_path / "empty.csv"
    path.write_text(
        "state,destination,attraction_name\n"
        "Karnataka,Jamkhandi,Example\n",
        encoding="utf-8",
    )

    assert find_verified_attractions(
        "Hampi", "Karnataka", path
    ) == []


def test_rejects_unconfirmed_identity_locality_and_access(tmp_path):
    fields = [
        "state", "destination", "attraction_name", "locality",
        "category", "source_url", "identity_status",
        "locality_status", "access_status",
        "latitude", "longitude", "coordinate_status",
    ]

    base = {
        "state": "Karnataka",
        "destination": "Test Town",
        "attraction_name": "Named Temple",
        "locality": "Test Town",
        "category": "Temple",
        "source_url": "https://example.org/temple",
        "identity_status": "verified",
        "locality_status": "confirmed",
        "access_status": "confirmed_public",
    }

    for field, invalid_value in [
        ("identity_status", "reference_only"),
        ("locality_status", "source_claimed"),
        ("access_status", "unknown"),
    ]:
        path = tmp_path / f"{field}.csv"
        row = {**base, field: invalid_value}

        with path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=fields)
            writer.writeheader()
            writer.writerow(row)

        assert find_verified_attractions("Test Town", "Karnataka", path) == []


def test_rejects_invalid_coordinate_pairs_and_ranges(tmp_path):
    fields = [
        "state", "destination", "attraction_name", "locality",
        "category", "source_url", "identity_status",
        "locality_status", "access_status",
        "latitude", "longitude", "coordinate_status",
    ]

    base = {
        "state": "Karnataka",
        "destination": "Test Town",
        "attraction_name": "Named Temple",
        "locality": "Test Town",
        "category": "Temple",
        "source_url": "https://example.org/temple",
        "identity_status": "verified",
        "locality_status": "confirmed",
        "access_status": "confirmed_public",
        "coordinate_status": "verified",
    }

    invalid_rows = [
        {**base, "latitude": "16.5", "longitude": ""},
        {**base, "latitude": "invalid", "longitude": "75.2"},
        {**base, "latitude": "95", "longitude": "75.2"},
        {**base, "latitude": "16.5", "longitude": "190"},
    ]

    for index, row in enumerate(invalid_rows):
        path = tmp_path / f"coordinates_{index}.csv"

        with path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=fields)
            writer.writeheader()
            writer.writerow(row)

        assert find_verified_attractions("Test Town", "Karnataka", path) == []


def test_rejects_non_https_source_url(tmp_path):
    fields = [
        "state", "destination", "attraction_name", "locality",
        "category", "source_url", "identity_status",
        "locality_status", "access_status",
    ]

    row = {
        "state": "Karnataka",
        "destination": "Test Town",
        "attraction_name": "Named Temple",
        "locality": "Test Town",
        "category": "Temple",
        "source_url": "http://example.org/temple",
        "identity_status": "verified",
        "locality_status": "confirmed",
        "access_status": "confirmed_public",
    }

    path = tmp_path / "bad_source.csv"
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)

    assert find_verified_attractions("Test Town", "Karnataka", path) == []
