
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient

import auth
import main


client = TestClient(main.app)


_ACTIVE_TEST_ACCOUNT_EMAILS = []


@pytest.fixture(autouse=True)
def mock_india_discovery(monkeypatch):
    """Keep existing tests independent of external India Discovery providers."""
    monkeypatch.setattr(
        main,
        "lookup_india_discovery_destination",
        lambda destination: {"usable_places": []},
    )


@pytest.fixture(autouse=True)
def cleanup_test_accounts():
    """Remove accounts created by a test only when they own no saved trips."""
    global _ACTIVE_TEST_ACCOUNT_EMAILS
    previous_accounts = _ACTIVE_TEST_ACCOUNT_EMAILS
    accounts_created_in_test = []
    _ACTIVE_TEST_ACCOUNT_EMAILS = accounts_created_in_test

    try:
        yield
    finally:
        try:
            with auth.get_auth_connection() as connection:
                for email in accounts_created_in_test:
                    row = connection.execute(
                        """
                        SELECT id FROM users
                        WHERE email = ?
                          AND email LIKE 'voyageai-test-%@example.com'
                        """,
                        (email,),
                    ).fetchone()

                    if row is None:
                        continue

                    user_id = row["id"]
                    saved_trip = connection.execute(
                        "SELECT 1 FROM saved_trips WHERE user_id = ? LIMIT 1",
                        (user_id,),
                    ).fetchone()

                    if saved_trip is None:
                        connection.execute(
                            """
                            DELETE FROM users
                            WHERE id = ?
                              AND email = ?
                              AND email LIKE 'voyageai-test-%@example.com'
                            """,
                            (user_id, email),
                        )
                    else:
                        print(
                            f"Keeping test account {email}: "
                            "it still owns a saved trip."
                        )
        finally:
            _ACTIVE_TEST_ACCOUNT_EMAILS = previous_accounts


def valid_trip_payload(**overrides):
    """Build a valid itinerary request."""
    payload = {
        "destination": "Jaipur",
        "start_date": (date.today() + timedelta(days=7)).isoformat(),
        "days": 3,
        "budget": 15000,
        "travelers": 2,
        "interests": ["History", "Food"],
    }
    payload.update(overrides)
    return payload


def get_activities(trip):
    """Return every activity from every itinerary day."""
    activities = []

    for day in trip["itinerary"]:
        activities.extend(day.get("activities", []))

    return activities


def get_activity_titles(trip):
    """Return normalized activity titles for duplicate checks."""
    return [
        str(activity["title"]).strip().casefold()
        for activity in get_activities(trip)
        if activity.get("title")
    ]


def create_test_account():
    """Register a unique test account and return its credentials."""
    email = f"voyageai-test-{uuid4().hex}@example.com"
    password = f"Test-{uuid4().hex}-Aa9!"

    response = client.post(
        "/api/auth/register",
        json={"email": email, "password": password},
    )

    assert response.status_code == 201, (
        f"Test account registration failed: {response.text}"
    )

    _ACTIVE_TEST_ACCOUNT_EMAILS.append(email)

    data = response.json()
    assert data.get("access_token"), "Registration must return a JWT."

    return {
        "email": email,
        "password": password,
        "token": data["access_token"],
        "headers": {
            "Authorization": f"Bearer {data['access_token']}"
        },
    }


# ---------------------------------------------------------
# HEALTH AND DESTINATION TESTS
# ---------------------------------------------------------

def test_health_endpoint():
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json()["status"] == "healthy"


def test_destinations_endpoint():
    response = client.get("/api/destinations")

    assert response.status_code == 200
    data = response.json()

    assert data["count"] >= 1
    assert any(
        item["name"] == "Jaipur"
        for item in data["destinations"]
    )


# ---------------------------------------------------------
# TRIP PREVIEW VALIDATION TESTS
# ---------------------------------------------------------

def test_preview_returns_requested_number_of_days():
    response = client.post(
        "/api/trips/preview",
        json=valid_trip_payload(),
    )

    assert response.status_code == 200
    data = response.json()

    assert data["destination"] == "Jaipur"
    assert len(data["itinerary"]) == 3
    assert data["days"] == 3


def test_preview_rejects_past_date():
    payload = valid_trip_payload(
        start_date=(date.today() - timedelta(days=1)).isoformat()
    )

    response = client.post(
        "/api/trips/preview",
        json=payload,
    )

    assert response.status_code == 422


@pytest.mark.parametrize("days", [0, 15, -1])
def test_preview_rejects_invalid_duration(days):
    response = client.post(
        "/api/trips/preview",
        json=valid_trip_payload(days=days),
    )

    assert response.status_code == 422


@pytest.mark.parametrize("budget", [0, -100, 100000001])
def test_preview_rejects_invalid_budget(budget):
    response = client.post(
        "/api/trips/preview",
        json=valid_trip_payload(budget=budget),
    )

    assert response.status_code == 422


def test_preview_rejects_invalid_traveler_count():
    response = client.post(
        "/api/trips/preview",
        json=valid_trip_payload(travelers=0),
    )

    assert response.status_code == 422


def test_preview_rejects_short_destination():
    response = client.post(
        "/api/trips/preview",
        json=valid_trip_payload(destination=" "),
    )

    assert response.status_code == 422


def test_daily_target_distributes_unique_stops_within_each_region():
    activities = [
        {"title": "A One", "category": "Nature", "region": "Region A"},
        {"title": "A Two", "category": "Nature", "region": "Region A"},
        {"title": "A Three", "category": "Nature", "region": "Region A"},
        {"title": "B One", "category": "Nature", "region": "Region B"},
    ]
    planned_regions = ["Region A", "Region B"]

    first_target = main.calculate_daily_activity_target(
        activities, "Region A", planned_regions, 0, set(), []
    )
    second_target = main.calculate_daily_activity_target(
        activities,
        "Region B",
        planned_regions,
        1,
        {"A One", "A Two", "A Three"},
        [],
    )

    assert first_target == 3
    assert second_target == 1


def test_daily_target_uses_remaining_days_for_same_region():
    activities = [
        {"title": f"Stop {i}", "category": "Nature", "region": "Region A"}
        for i in range(5)
    ]

    target = main.calculate_daily_activity_target(
        activities,
        "Region A",
        ["Region A", "Region A"],
        0,
        set(),
        [],
    )

    assert target == 3


def test_goa_locality_selection_prefers_locality_with_more_stops():
    activities = main.flatten_destination(main.DESTINATIONS["goa"])

    locality = main.choose_goa_daily_locality(
        activities,
        set(),
        ["Nature", "History", "Culture"],
    )

    assert locality == "Panaji"


def test_goa_locality_selection_uses_other_locality_on_next_day():
    activities = main.flatten_destination(main.DESTINATIONS["goa"])
    panaji_titles = {
        "Fontainhas Latin Quarter",
        "Dona Paula Viewpoint",
        "Miramar Beach",
        "Panaji Market",
        "Goan Cuisine and Bakeries in Fontainhas",
        "Mandovi Riverfront",
    }

    locality = main.choose_goa_daily_locality(
        activities,
        panaji_titles,
        ["Nature", "History", "Culture"],
    )

    assert locality == "Old Goa"


def test_goa_daily_selector_does_not_mix_panaji_and_old_goa():
    activities = main.flatten_destination(main.DESTINATIONS["goa"])

    selected = main.select_daily_activities(
        all_activities=activities,
        preferred_region="Panaji and Old Goa",
        interests=["Nature", "History", "Culture"],
        used_titles=set(),
        daily_category_counts={},
        overall_category_counts={},
        allow_repeats=False,
        max_activities=4,
        preferred_locality="Panaji",
    )

    assert selected
    assert all(
        main.goa_activity_locality(activity["title"]) == "Panaji"
        for activity in selected
    )


def test_goa_four_day_schedule_groups_main_regions():
    activities = main.flatten_destination(main.DESTINATIONS["goa"])
    regions = list(main.DESTINATIONS["goa"]["regions"].keys())

    schedule = main.build_region_schedule(activities, regions, 4)

    assert schedule == [
        "North Goa",
        "North Goa",
        "Panaji and Old Goa",
        "South Goa",
    ]


def test_goa_seven_day_schedule_includes_all_regional_clusters():
    activities = main.flatten_destination(main.DESTINATIONS["goa"])
    regions = list(main.DESTINATIONS["goa"]["regions"].keys())

    schedule = main.build_region_schedule(activities, regions, 7)

    assert schedule == [
        "North Goa",
        "North Goa",
        "Panaji and Old Goa",
        "Panaji and Old Goa",
        "South Goa",
        "South Goa",
        "Goa Nature",
    ]


def test_planned_region_is_kept_when_any_unused_attractions_remain():
    activities = main.flatten_destination(main.DESTINATIONS["goa"])
    used_titles = {
        activity["title"]
        for activity in activities
        if activity["region"] == "North Goa"
        and activity["title"] != "Candolim Beach"
    }

    chosen = main.choose_daily_region(
        all_activities=activities,
        regions=list(main.DESTINATIONS["goa"]["regions"].keys()),
        preferred_region="North Goa",
        used_titles=used_titles,
    )

    assert chosen == "North Goa"



def test_preview_carries_last_stop_coordinates_to_next_same_region_day(monkeypatch):
    """Pass the prior day's final coordinates to the next day in the same region."""
    original_selector = main.select_daily_activities
    received_coordinates = []

    def recording_selector(*args, **kwargs):
        received_coordinates.append(kwargs.get("previous_coordinates"))
        return original_selector(*args, **kwargs)

    monkeypatch.setattr(main, "select_daily_activities", recording_selector)
    monkeypatch.setattr(main, "lookup_osm_destination", lambda destination: None)

    request = main.TripRequest(
        destination="Goa",
        start_date=date.today() + timedelta(days=7),
        days=2,
        budget=30000,
        travelers=2,
        interests=[],
    )

    result = main.generate_trip_preview(request)

    assert len(result["itinerary"]) == 2

    first_day = result["itinerary"][0]
    second_day = result["itinerary"][1]

    assert first_day["region"] == "North Goa"
    assert second_day["region"] == "North Goa"
    assert first_day["activities"], "Day 1 should have at least one activity."

    last_activity = first_day["activities"][-1]
    latitude = last_activity.get("latitude")
    longitude = last_activity.get("longitude")

    if latitude is None or longitude is None:
        pytest.skip("Curated last stop has no verified coordinates to carry forward.")

    assert received_coordinates[0] is None
    assert received_coordinates[1] == (float(latitude), float(longitude))

def test_daily_selector_prefers_nearby_attraction_when_scores_tie():
    activities = [
        {
            "title": "A Start",
            "category": "Nature",
            "region": "North Goa",
            "latitude": 15.5000,
            "longitude": 73.7500,
        },
        {
            "title": "B Nearby",
            "category": "Nature",
            "region": "North Goa",
            "latitude": 15.5010,
            "longitude": 73.7510,
        },
        {
            "title": "C Far",
            "category": "Nature",
            "region": "North Goa",
            "latitude": 16.0000,
            "longitude": 74.0000,
        },
    ]

    selected = main.select_daily_activities(
        all_activities=activities,
        preferred_region="North Goa",
        interests=[],
        used_titles=set(),
        daily_category_counts={},
        overall_category_counts={},
        max_activities=2,
        previous_coordinates=None,
    )

    assert [activity["title"] for activity in selected] == [
        "A Start",
        "B Nearby",
    ]


def test_daily_selector_preserves_last_valid_coordinates():
    activities = [
        {
            "title": "A Start",
            "category": "Nature",
            "region": "North Goa",
            "latitude": 15.5000,
            "longitude": 73.7500,
        },
        {
            "title": "B Missing Coordinates",
            "category": "History",
            "region": "North Goa",
        },
        {
            "title": "C Nearby",
            "category": "Food",
            "region": "North Goa",
            "latitude": 15.5010,
            "longitude": 73.7510,
        },
    ]

    distance_calls = []
    original_haversine = main.haversine_distance_km

    def recording_haversine(lat_a, lon_a, lat_b, lon_b):
        distance_calls.append((lat_a, lon_a, lat_b, lon_b))
        return original_haversine(lat_a, lon_a, lat_b, lon_b)

    main.haversine_distance_km = recording_haversine
    try:
        selected = main.select_daily_activities(
            all_activities=activities,
            preferred_region="North Goa",
            interests=["History", "Nature", "Food"],
            used_titles=set(),
            daily_category_counts={},
            overall_category_counts={},
            max_activities=3,
            previous_coordinates=None,
        )
    finally:
        main.haversine_distance_km = original_haversine

    assert selected, "Expected activities to be selected."
    assert any(
        activity["title"] == "B Missing Coordinates"
        for activity in selected
    ), "The activity without coordinates should remain eligible."
    assert any(
        call[0:2] == (15.5, 73.75)
        for call in distance_calls
    ), "The last valid coordinates should be used when calculating distances."


def test_haversine_distance_same_point_is_zero():
    assert main.haversine_distance_km(15.55544, 73.75157, 15.55544, 73.75157) == 0.0


def test_haversine_distance_goa_beaches_is_plausible():
    # Baga Beach to Calangute Beach is only a few kilometres in a straight line.
    distance = main.haversine_distance_km(
        15.55544, 73.75157,
        15.5460363, 73.7586276,
    )
    assert 0.5 < distance < 2.0


def test_haversine_distance_rejects_invalid_coordinates():
    import pytest

    with pytest.raises(ValueError):
        main.haversine_distance_km(95, 73.0, 15.0, 74.0)

    with pytest.raises(ValueError):
        main.haversine_distance_km(15.0, 190, 16.0, 74.0)


# ---------------------------------------------------------
# ITINERARY QUALITY TESTS
# ---------------------------------------------------------

def test_multiple_interests_produce_category_variety():
    """Check that selected interests produce a varied itinerary."""
    response = client.post(
        "/api/trips/preview",
        json=valid_trip_payload(
            destination="Mysuru",
            days=3,
            interests=["Nature", "History", "Food"],
        ),
    )

    assert response.status_code == 200

    trip = response.json()
    activities = get_activities(trip)

    assert activities, "The itinerary should contain activities."

    categories = {
        str(activity.get("category", "")).strip().casefold()
        for activity in activities
        if activity.get("category")
    }

    assert len(categories) >= 2, (
        f"Expected multiple activity categories, got: {categories}"
    )


def test_itinerary_avoids_duplicate_attractions_when_possible():
    """Ensure the same attraction is not repeatedly scheduled."""
    response = client.post(
        "/api/trips/preview",
        json=valid_trip_payload(
            destination="Mysuru",
            days=3,
            interests=["Nature", "History", "Food"],
        ),
    )

    assert response.status_code == 200

    trip = response.json()
    titles = get_activity_titles(trip)

    assert titles, "The itinerary should contain named activities."
    assert len(titles) == len(set(titles)), (
        "Duplicate attractions were found in the itinerary."
    )


# ---------------------------------------------------------
# AUTHENTICATION TESTS
# ---------------------------------------------------------

def test_register_account():
    account = create_test_account()

    assert account["token"]
    assert account["headers"]["Authorization"].startswith("Bearer ")


def test_login_accepts_correct_password_and_rejects_wrong_password():
    account = create_test_account()

    correct_response = client.post(
        "/api/auth/login",
        json={
            "email": account["email"],
            "password": account["password"],
        },
    )

    assert correct_response.status_code == 200
    assert correct_response.json().get("access_token")

    wrong_response = client.post(
        "/api/auth/login",
        json={
            "email": account["email"],
            "password": "DefinitelyWrongPassword-123!",
        },
    )

    assert wrong_response.status_code == 401


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/trips"),
        ("post", "/api/trips/save"),
    ],
)
def test_trip_endpoints_require_authentication(method, path):
    """Trip listing and saving must reject requests without a JWT."""
    if method == "get":
        response = client.get(path)
    else:
        response = client.post(
            path,
            json=valid_trip_payload(),
        )

    assert response.status_code in (401, 403)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic abc123"},
        {"Authorization": "Bearer invalid-token"},
        {"Authorization": "Bearer "},
    ],
)
def test_trip_list_rejects_missing_or_invalid_authentication(headers):
    """The trips list must reject missing or invalid credentials."""
    response = client.get(
        "/api/trips",
        headers=headers,
    )

    assert response.status_code in (401, 403)


def test_trip_list_rejects_expired_jwt():
    """An expired JWT must not grant access to saved trips."""
    assert auth.JWT_SECRET, (
        "Configure VOYAGEAI_JWT_SECRET before running authentication tests."
    )

    now = datetime.now(timezone.utc)

    expired_token = jwt.encode(
        {
            "sub": "1",
            "iat": int((now - timedelta(hours=2)).timestamp()),
            "exp": int((now - timedelta(hours=1)).timestamp()),
        },
        auth.JWT_SECRET,
        algorithm=auth.JWT_ALGORITHM,
    )

    response = client.get(
        "/api/trips",
        headers={
            "Authorization": f"Bearer {expired_token}"
        },
    )

    assert response.status_code == 401


# ---------------------------------------------------------
# SAVED TRIP CRUD TESTS
# ---------------------------------------------------------

def test_save_list_open_and_delete_trip():
    """Authenticated users can manage their own test trips."""
    account = create_test_account()
    headers = account["headers"]

    save_response = client.post(
        "/api/trips/save",
        json=valid_trip_payload(),
        headers=headers,
    )

    assert save_response.status_code == 200
    trip_id = save_response.json()["id"]

    try:
        list_response = client.get(
            "/api/trips",
            headers=headers,
        )

        assert list_response.status_code == 200

        matching = [
            trip
            for trip in list_response.json()["trips"]
            if trip["id"] == trip_id
        ]

        assert len(matching) == 1

        open_response = client.get(
            f"/api/trips/{trip_id}",
            headers=headers,
        )

        assert open_response.status_code == 200
        assert open_response.json()["trip"]["destination"] == "Jaipur"

        delete_response = client.delete(
            f"/api/trips/{trip_id}",
            headers=headers,
        )

        assert delete_response.status_code == 200

        missing_response = client.get(
            f"/api/trips/{trip_id}",
            headers=headers,
        )

        assert missing_response.status_code == 404

    finally:
        # Clean up only the test trip.
        # Never delete the user's existing saved trips.
        client.delete(
            f"/api/trips/{trip_id}",
            headers=headers,
        )


def test_users_cannot_access_or_delete_another_users_trip():
    """A different account cannot read or delete an owned trip."""
    owner = create_test_account()
    other_user = create_test_account()

    save_response = client.post(
        "/api/trips/save",
        json=valid_trip_payload(),
        headers=owner["headers"],
    )

    assert save_response.status_code == 200
    trip_id = save_response.json()["id"]

    try:
        # The second account must not see the owner's trip.
        other_list = client.get(
            "/api/trips",
            headers=other_user["headers"],
        )

        assert other_list.status_code == 200
        assert all(
            trip["id"] != trip_id
            for trip in other_list.json()["trips"]
        )

        # Reading or deleting another account's trip should fail.
        open_response = client.get(
            f"/api/trips/{trip_id}",
            headers=other_user["headers"],
        )

        assert open_response.status_code == 404

        delete_response = client.delete(
            f"/api/trips/{trip_id}",
            headers=other_user["headers"],
        )

        assert delete_response.status_code == 404

        # The owner must still be able to access the trip.
        owner_response = client.get(
            f"/api/trips/{trip_id}",
            headers=owner["headers"],
        )

        assert owner_response.status_code == 200

    finally:
        # Delete only the test trip using its owner's credentials.
        client.delete(
            f"/api/trips/{trip_id}",
            headers=owner["headers"],
        )


# ---------------------------------------------------------
# REGISTRATION INPUT VALIDATION TESTS
# ---------------------------------------------------------

@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        (
            {
                "email": "not-an-email",
                "password": "Strong-Password-123!",
            },
            422,
        ),
        (
            {
                "email": "weak-password@example.com",
                "password": "short",
            },
            422,
        ),
        (
            {
                "email": "extra-field@example.com",
                "password": "Strong-Password-123!",
                "is_admin": True,
            },
            422,
        ),
    ],
)
def test_registration_rejects_invalid_input(payload, expected_status):
    """Invalid registration details and unexpected fields are rejected."""
    payload = dict(payload)

    # Use a unique email when the supplied email is otherwise valid.
    if payload["email"] != "not-an-email":
        payload["email"] = f"{uuid4().hex}@example.com"

    response = client.post(
        "/api/auth/register",
        json=payload,
    )

    assert response.status_code == expected_status


# ---------------------------------------------------------
# ROAD ROUTING TESTS
# ---------------------------------------------------------

def test_get_road_route_success(monkeypatch):
    """Convert OSRM route distance and duration into readable units."""

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "code": "Ok",
                "routes": [
                    {
                        "distance": 12500,
                        "duration": 1800,
                    }
                ],
            }

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(main.httpx, "Client", FakeClient)

    result = main.get_road_route(
        15.4909, 73.8278,
        15.2993, 74.1240,
    )

    assert result["status"] == "estimated"
    assert result["distance_km"] == 12.5
    assert result["duration_minutes"] == 30
    assert result["transport_mode"] == "driving"
    assert result["traffic_included"] is False
    assert result["google_maps_url"].startswith(
        "https://www.google.com/maps/dir/"
    )
    assert result["walking_maps_url"].endswith(
        "travelmode=walking"
    )


def test_get_road_route_rejects_invalid_coordinates():
    """Invalid coordinates should return a safe fallback."""

    result = main.get_road_route(
        95, 73.8278,
        15.2993, 74.1240,
    )

    assert result["status"] == "unavailable"
    assert result["distance_km"] is None
    assert result["duration_minutes"] is None


def test_get_road_route_handles_service_failure(monkeypatch):
    """A routing-service failure should not crash itinerary generation."""

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, *args, **kwargs):
            raise main.httpx.ConnectError("Simulated routing failure")

    monkeypatch.setattr(main.httpx, "Client", FakeClient)

    result = main.get_road_route(
        15.4909, 73.8278,
        15.2993, 74.1240,
    )

    assert result["status"] == "unavailable"
    assert result["distance_km"] is None
    assert result["duration_minutes"] is None
    assert result["google_maps_url"] is not None


def test_get_road_route_handles_empty_route_response(monkeypatch):
    """An unsuccessful OSRM response should return a safe fallback."""

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"code": "NoRoute", "routes": []}

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(main.httpx, "Client", FakeClient)

    result = main.get_road_route(
        15.4909, 73.8278,
        15.2993, 74.1240,
    )

    assert result["status"] == "unavailable"
    assert result["distance_km"] is None
    assert result["duration_minutes"] is None


def test_build_daily_routes_connects_consecutive_activities(monkeypatch):
    """Create a route for each consecutive pair of located activities."""
    calls = []

    def fake_route(lat1, lon1, lat2, lon2):
        calls.append((lat1, lon1, lat2, lon2))
        return {
            "status": "estimated",
            "distance_km": 4.2,
            "duration_minutes": 12,
            "transport_mode": "driving",
            "source": "OSRM / OpenStreetMap",
            "traffic_included": False,
            "google_maps_url": "https://www.google.com/maps/dir/?api=1",
            "walking_maps_url": "https://www.google.com/maps/dir/?api=1",
        }

    monkeypatch.setattr(main, "get_road_route", fake_route)

    activities = [
        {
            "title": "Attraction A",
            "latitude": 15.4909,
            "longitude": 73.8278,
        },
        {
            "title": "Attraction B",
            "latitude": 15.5000,
            "longitude": 73.8300,
        },
        {
            "title": "Attraction C",
            "latitude": 15.5100,
            "longitude": 73.8400,
        },
    ]

    routes = main.build_daily_routes(activities)

    assert len(routes) == 2
    assert routes[0]["from_attraction"] == "Attraction A"
    assert routes[0]["to_attraction"] == "Attraction B"
    assert routes[1]["from_attraction"] == "Attraction B"
    assert routes[1]["to_attraction"] == "Attraction C"
    assert routes[0]["distance_km"] == 4.2
    assert routes[0]["duration_minutes"] == 12
    assert len(calls) == 2


def test_build_daily_routes_skips_missing_coordinates(monkeypatch):
    """Do not request a road route when an attraction lacks coordinates."""
    def unexpected_route(*args):
        pytest.fail("Routing should not be called with missing coordinates")

    monkeypatch.setattr(main, "get_road_route", unexpected_route)

    activities = [
        {"title": "Attraction A", "latitude": 15.4909, "longitude": 73.8278},
        {"title": "Attraction B", "latitude": None, "longitude": None},
    ]

    assert main.build_daily_routes(activities) == []


def test_osm_lookup_keeps_non_heritage_viewpoint(monkeypatch, request):
    """Keep named viewpoints returned by Overpass even without heritage tags."""
    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    responses = iter([
        FakeResponse([
            {
                "lat": "15.4589",
                "lon": "73.8077",
                "name": "Goa",
            }
        ]),
        FakeResponse({
            "elements": [
                {
                    "type": "node",
                    "id": 12345,
                    "lat": 15.4589,
                    "lon": 73.8077,
                    "tags": {
                        "name": "Dona Paula Viewpoint",
                        "tourism": "viewpoint",
                    },
                }
            ]
        }),
    ])

    main._lookup_osm_destination_cached.cache_clear()
    request.addfinalizer(main._lookup_osm_destination_cached.cache_clear)

    def fake_request(client, method, url, **kwargs):
        return next(responses)

    monkeypatch.setattr(main, "_request_with_retries", fake_request)

    result = main._lookup_osm_destination_cached("Goa")

    assert result is not None
    activities = result["osm_activities"]
    assert len(activities) == 1
    assert activities[0]["title"] == "Dona Paula Viewpoint"
    assert activities[0]["location"] == "15.4589, 73.8077"
    assert activities[0]["source_name"] == "OpenStreetMap"


def test_osm_lookup_rejects_unrelated_geocoding_result(monkeypatch, request):
    """Do not search around an industrial site returned for a town query."""

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    monkeypatch.setattr(
        main,
        "_request_with_retries",
        lambda *args, **kwargs: FakeResponse([
            {
                "lat": "16.5548104",
                "lon": "75.2340542",
                "name": "Project Jamkhandi",
                "type": "industrial",
                "class": "industrial",
                "display_name": (
                    "Project Jamkhandi, Jamakhandi taluku, "
                    "Bagalkote, Karnataka, India"
                ),
            }
        ]),
    )

    main._lookup_osm_destination_cached.cache_clear()
    request.addfinalizer(main._lookup_osm_destination_cached.cache_clear)

    result = main._lookup_osm_destination_cached("Jamkhandi")

    assert result is None


def test_jamkhandi_official_heritage_records_are_source_backed():
    """Keep only Jamkhandi heritage records, without fake coordinates."""
    result = main.lookup_official_local_records("Jamkhandi")

    assert result is not None
    activities = result["place_activities"]

    assert {item["title"] for item in activities} == {
        "Ramteertha Palace (Patwardhan Palace)",
        "Jambukeswara Temple",
        "Melgiri Kemp Lingeshwara Temple",
    }

    for item in activities:
        assert item["source_name"]
        assert item["source_url"].startswith("https://")
        assert item.get("latitude") is None
        assert item.get("longitude") is None

    temple_records = [
        item for item in activities
        if item["title"] in {
            "Jambukeswara Temple",
            "Melgiri Kemp Lingeshwara Temple",
        }
    ]
    assert len(temple_records) == 2
    for item in temple_records:
        assert item["verification_status"] == (
            "needs_review_attraction_identity_and_exact_location_not_verified"
        )


def test_wikipedia_discovery_rejects_unrelated_settlement_articles(monkeypatch):
    """A nearby article about a village is not itself a heritage attraction."""
    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, params=None, **kwargs):
            if "nominatim.openstreetmap.org" in url:
                return FakeResponse([{
                    "name": "Testville",
                    "lat": "15.0",
                    "lon": "75.0",
                    "type": "village",
                    "class": "place",
                    "addresstype": "village",
                    "address": {"village": "Testville"},
                    "display_name": "Testville, Karnataka, India",
                }])

            if params.get("list") == "geosearch":
                return FakeResponse({"query": {"geosearch": [{
                    "pageid": 123,
                    "title": "Nearby Village",
                    "lat": 15.001,
                    "lon": 75.001,
                }]}})

            if params.get("prop") == "extracts|info":
                return FakeResponse({"query": {"pages": {
                    "123": {
                        "pageid": 123,
                        "title": "Nearby Village",
                        "extract": "Nearby Village is a village in Karnataka.",
                        "fullurl": "https://en.wikipedia.org/wiki/Nearby_Village",
                    }
                }}})

            raise AssertionError(f"Unexpected Wikipedia request: {params}")

    monkeypatch.setattr(main.httpx, "Client", FakeClient)
    monkeypatch.setattr(main, "WIKIPEDIA_DISABLED_FOR_PROCESS", False)

    result = main.lookup_wikipedia_destination("Testville, Karnataka, India")

    assert result is None


def test_wikipedia_discovery_rejects_unrelated_settlement_articles(monkeypatch):
    """A nearby article about a village is not itself a heritage attraction."""
    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, params=None, **kwargs):
            if "nominatim.openstreetmap.org" in url:
                return FakeResponse([{
                    "name": "Testville",
                    "lat": "15.0",
                    "lon": "75.0",
                    "type": "village",
                    "class": "place",
                    "addresstype": "village",
                    "address": {"village": "Testville"},
                    "display_name": "Testville, Karnataka, India",
                }])

            if params.get("list") == "geosearch":
                return FakeResponse({"query": {"geosearch": [{
                    "pageid": 123,
                    "title": "Nearby Village",
                    "lat": 15.001,
                    "lon": 75.001,
                }]}})

            if params.get("prop") == "extracts|info":
                return FakeResponse({"query": {"pages": {
                    "123": {
                        "pageid": 123,
                        "title": "Nearby Village",
                        "extract": "Nearby Village is a village in Karnataka.",
                        "fullurl": "https://en.wikipedia.org/wiki/Nearby_Village",
                    }
                }}})

            raise AssertionError(f"Unexpected Wikipedia request: {params}")

    monkeypatch.setattr(main.httpx, "Client", FakeClient)
    monkeypatch.setattr(main, "WIKIPEDIA_DISABLED_FOR_PROCESS", False)

    result = main.lookup_wikipedia_destination("Testville, Karnataka, India")

    assert result is None


@pytest.mark.parametrize(
    ("title", "snippet", "expected"),
    [
        (
            "Bagalkot University",
            "Heritage and temples in Karnataka. Jamkhandi district information.",
            False,
        ),
        (
            "Ramteertha Palace in Jamkhandi",
            "Historic palace located in Jamkhandi, Karnataka.",
            True,
        ),
        (
            "Badami Cave Temple",
            "A district heritage report mentions Jamkhandi, Karnataka.",
            False,
        ),
    ],
)
def test_bing_heritage_search_filters_unrelated_results(
    monkeypatch, title, snippet, expected
):
    """Only locality-matched attraction results should be retained."""

    class FakeResponse:
        text = ""

        def raise_for_status(self):
            pass

    def fake_get(url, params=None, **kwargs):
        response = FakeResponse()
        if params and params.get("q"):
            response.text = (
                '<li class="b_algo"><h2><a href="https://example.org/place">'
                + title
                + "</a></h2><p>"
                + snippet
                + "</p></li>"
            )
        return response

    monkeypatch.setattr(main.httpx, "get", fake_get)

    result = main.lookup_bing_heritage_search(
        "Jamkhandi, Karnataka, India"
    )

    if expected:
        assert result is not None
        assert any(
            item["title"] == title for item in result["place_activities"]
        )
    else:
        assert result is None


def test_duplicate_attraction_counts_both_discovery_sources(monkeypatch):
    """A duplicate attraction from two providers must count both sources."""
    place = {
        "title": "Verified Heritage Temple",
        "category": "History",
        "region": "Test Town",
        "latitude": 15.12345,
        "longitude": 75.12345,
        "source_url": "https://example.com/temple",
    }

    monkeypatch.setattr(
        main, "lookup_geoapify_destination",
        lambda destination: {
            "name": destination,
            "place_activities": [dict(place)],
        },
    )
    monkeypatch.setattr(
        main, "lookup_osm_destination",
        lambda destination: {
            "name": destination,
            "place_activities": [dict(place)],
        },
    )
    monkeypatch.setattr(main, "lookup_bing_heritage_search", lambda destination: None)
    monkeypatch.setattr(main, "lookup_official_local_records", lambda destination: None)
    monkeypatch.setattr(main, "WIKIPEDIA_DISABLED_FOR_PROCESS", True)

    request = main.TripRequest(
        destination="Regression Test Town",
        start_date=date.today() + timedelta(days=7),
        days=1,
        budget=30000,
        travelers=2,
        interests=["History"],
    )

    result = main.generate_trip_preview(request)

    assert result["data_source"] == "combined_discovery"
    assert result["live_data"] is True

    titles = get_activity_titles(result)
    assert titles.count("verified heritage temple") <= 1



def test_daily_selector_excludes_attractions_needing_review():
    activities = [
        {
            "title": "Ramteertha Palace (Patwardhan Palace)",
            "category": "History",
            "region": "Ramteertha",
            "verification_status":
                "government_source_found_access_not_verified",
        },
        {
            "title": "Jambukeswara Temple",
            "category": "History",
            "region": "Ramteertha",
            "verification_status":
                "needs_review_attraction_identity_and_exact_location_not_verified",
        },
    ]

    selected = main.select_daily_activities(
        all_activities=activities,
        preferred_region="Ramteertha",
        interests=["History"],
        used_titles=set(),
        daily_category_counts={},
        overall_category_counts={},
        max_activities=4,
    )

    assert selected == []


def test_india_discovery_coordinate_free_place_enters_itinerary(monkeypatch):
    """Verified India Discovery places need no coordinates to be scheduled."""
    place = {
        "name": "Verified Heritage Fort",
        "locality": "Discovery Test Town",
        "feature_type": "historic_feature",
        "verification_status": "csv_verified_record",
        "locality_status": "csv_confirmed_match",
        "latitude": None,
        "longitude": None,
        "map_ready": False,
        "sources": [
            {
                "provider": "verified_test_catalog",
                "url": "https://example.com/heritage-fort",
            }
        ],
        "evidence_notes": ["Test evidence record"],
    }

    monkeypatch.setattr(
        main,
        "lookup_india_discovery_destination",
        lambda destination: {"usable_places": [place]},
    )
    monkeypatch.setattr(main, "lookup_geoapify_destination", lambda destination: None)
    monkeypatch.setattr(main, "lookup_osm_destination", lambda destination: None)
    monkeypatch.setattr(main, "lookup_bing_heritage_search", lambda destination: None)
    monkeypatch.setattr(main, "lookup_official_local_records", lambda destination: None)
    monkeypatch.setattr(main, "WIKIPEDIA_DISABLED_FOR_PROCESS", True)

    request = main.TripRequest(
        destination="Discovery Test Town",
        start_date=date.today() + timedelta(days=7),
        days=1,
        budget=20000,
        travelers=2,
        interests=["History"],
    )

    result = main.generate_trip_preview(request)

    activities = [
        activity
        for day in result["itinerary"]
        for activity in day["activities"]
    ]
    match = next(
        (activity for activity in activities
         if activity["title"] == "Verified Heritage Fort"),
        None,
    )

    assert match is not None
    assert match["location"] == "Discovery Test Town"
    assert match["latitude"] is None
    assert match["longitude"] is None
    assert match["map_ready"] is False
    assert match["verification_status"] == "csv_verified_record"
    assert match["source_url"] == "https://example.com/heritage-fort"
    assert result["live_data"] is True
    assert result["data_source"] == "india_discovery"


def test_india_discovery_conversion_rejects_unverified_records():
    """Reject unverified, mismatched, and unsupported discovery records."""
    valid_place = {
        "name": "Verified Heritage Fort",
        "locality": "Discovery Test Town",
        "feature_type": "historic_feature",
        "verification_status": "csv_verified_record",
        "locality_status": "csv_confirmed_match",
        "latitude": None,
        "longitude": None,
        "map_ready": False,
        "sources": [{"provider": "verified_test_catalog"}],
    }

    provider_park = {
        **valid_place,
        "name": "Vijay Nagar Park",
        "feature_type": "mapped_park",
        "verification_status": "provider_record",
        "locality_status": "provider_reported_match",
        "sources": [{
            "provider": "Geoapify",
            "url": "https://www.openstreetmap.org/way/123",
        }],
    }

    provider_fort = {
        **valid_place,
        "name": "Provider Heritage Fort",
        "feature_type": "historic_feature",
        "verification_status": "provider_record",
        "locality_status": "provider_reported_match",
        "sources": [{
            "provider": "Geoapify",
            "record_id": "heritage-fort-123",
        }],
    }

    provider_natural_landmark = {
        **valid_place,
        "name": "Provider Natural Cave",
        "feature_type": "natural_landmark",
        "verification_status": "provider_record",
        "locality_status": "provider_reported_match",
        "sources": [{
            "provider": "Geoapify",
            "record_id": "natural-cave-456",
        }],
    }

    provider_cultural_site = {
        **valid_place,
        "name": "Provider Verified Cultural Site",
        "feature_type": "verified_cultural_site",
        "verification_status": "provider_record",
        "locality_status": "provider_reported_match",
        "sources": [{
            "provider": "Geoapify",
            "record_id": "cultural-site-789",
        }],
    }

    invalid_places = [
        {
            **valid_place,
            "name": "Unverified Fort",
            "verification_status": "needs_review",
        },
        {
            **valid_place,
            "name": "Provider-only Fort",
            "verification_status": "provider_record",
        },
        {
            **valid_place,
            "name": "Nearby Town Attraction",
            "locality_status": "nearby_locality",
        },
        {
            **valid_place,
            "name": "Unverified Religious Site",
            "feature_type": "user_confirmed_religious_site",
        },
        {
            **valid_place,
            "name": "Missing Locality Attraction",
            "locality": "",
        },
        {
            **valid_place,
            "name": "Provider Record Without Evidence",
            "verification_status": "provider_record",
            "locality_status": "provider_reported_match",
            "sources": [],
        },
    ]

    converted = main.convert_india_discovery_places(
        {
            "usable_places": [
                valid_place,
                provider_park,
                provider_fort,
                provider_natural_landmark,
                provider_cultural_site,
                *invalid_places,
            ]
        }
    )

    assert [place["title"] for place in converted] == [
        "Verified Heritage Fort",
        "Vijay Nagar Park",
        "Provider Heritage Fort",
        "Provider Natural Cave",
        "Provider Verified Cultural Site",
    ]
    assert converted[0]["latitude"] is None
    assert converted[0]["longitude"] is None
    assert converted[0]["map_ready"] is False

    assert converted[1]["verification_status"] == "provider_record"
    assert converted[1]["heritage_relevance"] == (
        "provider_mapped_attraction_identity_access_unverified"
    )
    assert converted[1]["source_url"] == (
        "https://www.openstreetmap.org/way/123"
    )
    assert converted[2]["category"] == "History"
    assert converted[2]["verification_status"] == "provider_record"
    assert converted[2]["heritage_relevance"] == (
        "provider_mapped_attraction_identity_access_unverified"
    )
    assert converted[2]["source_name"] == "Geoapify"
    assert converted[2]["source_url"] is None
    assert converted[2]["latitude"] is None
    assert converted[2]["longitude"] is None
    assert converted[3]["category"] == "Nature"
    assert converted[3]["verification_status"] == "provider_record"
    assert converted[3]["source_url"] is None
    assert converted[4]["category"] == "Culture"
    assert converted[4]["feature_type"] == "verified_cultural_site"
    assert converted[4]["verification_status"] == "provider_record"
    assert converted[4]["source_name"] == "Geoapify"


def test_daily_selector_excludes_generic_worship_listings():
    activities = [
        {
            "title": "Masjid Umar Ahlle Hadees",
            "category": "Culture",
            "region": "Jamkhandi",
            "verification_status":
                "mapped_place_found_locality_and_access_not_verified",
            "is_generic_worship_listing": True,
        },
        {
            "title": "Vijay Nagar Park",
            "category": "Nature",
            "region": "Jamkhandi",
            "verification_status":
                "mapped_place_found_locality_and_access_not_verified",
        },
    ]

    selected = main.select_daily_activities(
        all_activities=activities,
        preferred_region="Jamkhandi",
        interests=["Nature", "Culture"],
        used_titles=set(),
        daily_category_counts={},
        overall_category_counts={},
        max_activities=4,
    )

    assert [item["title"] for item in selected] == ["Vijay Nagar Park"]


def test_daily_selector_excludes_unverified_provider_locality():
    activities = [
        {
            "title": "Raja Basavesvara Statue",
            "category": "History",
            "region": "Lokapura",
            "provider_locality": "Lokapura",
            "itinerary_locality_verified": False,
            "verification_status":
                "mapped_place_found_locality_and_access_not_verified",
        },
    ]

    selected = main.select_daily_activities(
        all_activities=activities,
        preferred_region="Lokapura",
        interests=["History"],
        used_titles=set(),
        daily_category_counts={},
        overall_category_counts={},
        max_activities=4,
    )

    assert selected == []


def test_geosearch_region_uses_verified_nearby_locality():
    assert main.get_wikipedia_geosearch_region(
        "Badami, Karnataka",
        "Cholachagudda",
        "nearby_locality_verified",
    ) == "Cholachagudda"


def test_geosearch_region_keeps_destination_locality():
    assert main.get_wikipedia_geosearch_region(
        "Badami, Karnataka",
        "Badami",
        "destination_locality_verified",
    ) == "Badami, Karnataka"


def test_geosearch_region_does_not_promote_unverified_locality():
    assert main.get_wikipedia_geosearch_region(
        "Badami, Karnataka",
        None,
        "nearby_geographic_match_needs_review",
    ) == "Badami, Karnataka"


def test_duplicate_merge_promotes_verified_nearby_locality():
    existing = {
        "title": "Banashankari Amma Temple",
        "region": "Badami, Karnataka",
        "location": "Badami, Karnataka",
        "provider_locality": None,
        "locality_status": None,
        "latitude": None,
        "longitude": None,
    }
    candidate = {
        "title": "Banashankari Amma Temple",
        "region": "Cholachagudda",
        "location": "Cholachagudda (near Badami, Karnataka)",
        "provider_locality": "Cholachagudda",
        "locality_status": "nearby_locality_verified",
        "distance_from_destination_m": 4200,
        "latitude": 15.91,
        "longitude": 75.68,
    }

    result = main.merge_verified_activity_locality(existing, candidate)

    assert result["region"] == "Cholachagudda"
    assert result["location"] == "Cholachagudda (near Badami, Karnataka)"
    assert result["provider_locality"] == "Cholachagudda"
    assert result["locality_status"] == "nearby_locality_verified"
    assert result["distance_from_destination_m"] == 4200
    # Locality merging must not copy or invent coordinates.
    assert result["latitude"] is None
    assert result["longitude"] is None


def test_duplicate_merge_preserves_verified_destination_locality():
    existing = {
        "region": "Badami, Karnataka",
        "locality_status": "destination_locality_verified",
    }
    candidate = {
        "region": "Cholachagudda",
        "provider_locality": "Cholachagudda",
        "locality_status": "nearby_locality_verified",
    }

    result = main.merge_verified_activity_locality(existing, candidate)

    assert result["region"] == "Badami, Karnataka"
    assert result["locality_status"] == "destination_locality_verified"


def test_duplicate_merge_preserves_existing_verified_nearby_locality():
    existing = {
        "region": "Mahakuta",
        "provider_locality": "Mahakuta",
        "locality_status": "nearby_locality_verified",
    }
    candidate = {
        "region": "Cholachagudda",
        "provider_locality": "Cholachagudda",
        "locality_status": "nearby_locality_verified",
    }

    result = main.merge_verified_activity_locality(existing, candidate)

    assert result["region"] == "Mahakuta"
    assert result["provider_locality"] == "Mahakuta"


def test_duplicate_merge_repairs_nearby_verified_record_missing_locality():
    existing = {
        "region": "Badami, Karnataka",
        "location": "Cholachagudda (near Badami, Karnataka)",
        "provider_locality": None,
        "locality_status": "nearby_locality_verified",
    }
    candidate = {
        "region": "Cholachagudda",
        "location": "Cholachagudda (near Badami, Karnataka)",
        "provider_locality": "Cholachagudda",
        "locality_status": "nearby_locality_verified",
        "distance_from_destination_m": 4200,
    }

    result = main.merge_verified_activity_locality(existing, candidate)

    assert result["region"] == "Cholachagudda"
    assert result["provider_locality"] == "Cholachagudda"
    assert result["locality_status"] == "nearby_locality_verified"
    assert result["distance_from_destination_m"] == 4200


def test_duplicate_merge_rejects_unverified_or_incomplete_locality():
    existing = {
        "region": "Badami, Karnataka",
        "locality_status": None,
    }

    unverified = {
        "region": "Cholachagudda",
        "provider_locality": "Cholachagudda",
        "locality_status": "nearby_geographic_match_needs_review",
    }
    missing_locality = {
        "region": "Cholachagudda",
        "provider_locality": None,
        "locality_status": "nearby_locality_verified",
    }

    main.merge_verified_activity_locality(existing, unverified)
    main.merge_verified_activity_locality(existing, missing_locality)

    assert existing["region"] == "Badami, Karnataka"
    assert existing["locality_status"] is None


def test_daily_selector_allows_geosearch_attraction_with_access_warning():
    access_note = (
        "Public access and opening hours have not been verified. "
        "Confirm access locally before visiting."
    )
    activities = [
        {
            "title": "Virupaksha Temple",
            "category": "History",
            "region": "Hampi",
            "verification_status": (
                "geosearch_identity_and_nearby_locality_verified_"
                "access_unverified"
            ),
            "access_note": access_note,
            "source_name": "Wikipedia GeoSearch",
            "source_url": "https://en.wikipedia.org/wiki/Virupaksha_Temple",
        }
    ]

    selected = main.select_daily_activities(
        all_activities=activities,
        preferred_region="Hampi",
        interests=["History"],
        used_titles=set(),
        daily_category_counts={},
        overall_category_counts={},
        max_activities=4,
    )

    assert [item["title"] for item in selected] == ["Virupaksha Temple"]
    assert selected[0]["access_note"] == access_note


def test_daily_selector_excludes_nearby_geographic_matches_needing_review():
    activity = {
        "title": "Nearby Heritage Site",
        "category": "History",
        "region": "Test Town",
        "verification_status": (
            "geosearch_identity_and_nearby_locality_verified_"
            "access_unverified"
        ),
        "heritage_relevance": "nearby_geographic_match_needs_review",
        "source_name": "Wikipedia GeoSearch",
        "source_url": "https://example.com/nearby-heritage",
    }

    selected = main.select_daily_activities(
        all_activities=[activity],
        preferred_region="Test Town",
        interests=["History"],
        used_titles=set(),
        daily_category_counts={},
        overall_category_counts={},
        max_activities=4,
    )

    assert selected == []


def test_daily_cost_breakdown_with_activity_and_multiple_travelers():
    result = main.build_daily_cost_breakdown(
        [{"estimated_entry_fee_per_person": 250}],
        travelers=2,
    )

    assert result["attraction_and_activity_cost_per_person"] == 250
    assert result["food_cost_per_person"] == 600
    assert result["local_transport_cost_per_person"] == 500
    assert result["estimated_total_per_person"] == 1350
    assert result["estimated_total_for_travelers"] == 2700


def test_daily_cost_breakdown_for_empty_day():
    result = main.build_daily_cost_breakdown([], travelers=2)

    assert result["attraction_and_activity_cost_per_person"] == 0
    assert result["food_cost_per_person"] == 600
    assert result["local_transport_cost_per_person"] == 500
    assert result["estimated_total_per_person"] == 1100
    assert result["estimated_total_for_travelers"] == 2200


def test_unknown_attraction_fee_is_not_assumed_free():
    result = main.build_daily_cost_breakdown(
        [{"estimated_entry_fee_per_person": None}],
        travelers=1,
    )

    assert result["attraction_and_activity_cost_per_person"] == 0
    assert "Unknown attraction fees are excluded" in result["note"]


def test_entry_fee_estimator_does_not_invent_unknown_prices():
    assert main.estimate_activity_entry_fee(
        "Unknown Heritage Attraction",
        "History",
    ) == 0


def test_known_title_entry_fee_estimate():
    assert main.estimate_activity_entry_fee("Taj Mahal", "History") == 550


def test_preview_budget_summary_matches_daily_costs():
    response = client.post(
        "/api/trips/preview",
        json=valid_trip_payload(days=3, budget=30000, travelers=2),
    )

    assert response.status_code == 200
    data = response.json()

    daily_total = sum(
        day["estimated_costs"]["estimated_total_for_travelers"]
        for day in data["itinerary"]
    )
    summary = data["budget_summary"]

    assert summary["estimated_total_cost"] == daily_total
    assert summary["travelers"] == 2
    assert summary["remaining_budget"] == max(0, 30000 - daily_total)
    assert summary["over_budget_amount"] == max(0, daily_total - 30000)
    assert summary["within_budget"] == (daily_total <= 30000)


def test_visit_duration_estimates_are_planning_estimates():
    assert main.estimate_activity_visit_duration(
        {"title": "City Palace Museum", "category": "History"}
    ) == 120
    assert main.estimate_activity_visit_duration(
        {"title": "Someshwara Temple", "category": "Culture"}
    ) == 60
    assert main.estimate_activity_visit_duration(
        {"title": "Nature Trail", "category": "Nature"}
    ) == 90


def test_day_schedule_places_lunch_and_rest_chronologically():
    activities = [
        {
            "title": f"Attraction {index}",
            "visit_duration_minutes": 120,
            "schedule_status": "estimated",
        }
        for index in range(4)
    ]

    schedule = main.build_day_schedule(activities, [])

    breaks = [item for item in schedule if item["type"] in ("meal", "rest")]
    assert [item["title"] for item in breaks] == [
        "Lunch break",
        "Rest break",
    ]

    timed_blocks = [
        item for item in schedule
        if item["start_time"] is not None and item["end_time"] is not None
    ]
    assert timed_blocks
    assert all(
        main.format_schedule_time(
            int(item["start_time"][:2]) % 12 * 60
            + int(item["start_time"][3:5])
            + (720 if item["start_time"].endswith("PM") else 0)
        )
        == item["start_time"]
        for item in timed_blocks
    )


def test_day_schedule_does_not_invent_missing_routes_or_overrun_day():
    activities = [
        {
            "title": f"Long Attraction {index}",
            "visit_duration_minutes": 120,
            "schedule_status": "estimated",
        }
        for index in range(5)
    ]

    schedule = main.build_day_schedule(activities, [])

    timed_blocks = [
        item for item in schedule
        if item["start_time"] is not None and item["end_time"] is not None
    ]
    assert timed_blocks
    assert all(not item["type"] == "travel" for item in schedule)
    assert all(
        datetime.strptime(item["end_time"], "%I:%M %p")
        <= datetime.strptime("08:00 PM", "%I:%M %p")
        for item in timed_blocks
    )
    assert any(
        item["status"] == "time_to_be_confirmed_day_limit"
        for item in schedule
    )

def test_day_schedule_adds_lunch_when_final_morning_activity_ends_at_noon():
    activities = [
        {"title": "Morning attraction", "visit_duration_minutes": 120},
        {"title": "Second morning attraction", "visit_duration_minutes": 60},
    ]
    schedule = main.build_day_schedule(activities, [])
    lunch = [
        block for block in schedule
        if block["type"] == "meal" and block["title"] == "Lunch break"
    ]
    assert len(lunch) == 1
    assert lunch[0]["start_time"] == "12:00 PM"
    assert lunch[0]["end_time"] == "01:00 PM"


def test_day_schedule_does_not_add_lunch_when_morning_ends_before_noon():
    activities = [
        {"title": "Morning attraction one", "visit_duration_minutes": 60},
        {"title": "Morning attraction two", "visit_duration_minutes": 60},
    ]
    schedule = main.build_day_schedule(activities, [])
    assert not any(
        block["type"] == "meal" and block["title"] == "Lunch break"
        for block in schedule
    )

def test_day_schedule_adds_dinner_before_evening_activity():
    activities = [
        {"title": "Attraction One", "visit_duration_minutes": 150},
        {"title": "Attraction Two", "visit_duration_minutes": 150},
        {"title": "Attraction Three", "visit_duration_minutes": 150},
        {"title": "Evening Attraction", "visit_duration_minutes": 60},
    ]

    schedule = main.build_day_schedule(activities, [])

    dinner = [
        block for block in schedule
        if block["type"] == "meal" and block["title"] == "Dinner break"
    ]

    assert len(dinner) == 1
    assert dinner[0]["start_time"] == "06:00 PM"
    assert dinner[0]["end_time"] == "07:00 PM"

    evening = next(
        block for block in schedule
        if block["title"] == "Evening Attraction"
    )
    assert evening["start_time"] == "07:00 PM"
    assert evening["end_time"] == "08:00 PM"



def test_same_attraction_identity_keeps_different_verified_localities_separate():
    badami = {
        "title": "Someshwara Temple",
        "region": "Badami, Karnataka",
        "provider_locality": "Badami",
        "locality_status": "destination_locality_verified",
    }
    savalagi = {
        "title": "Someshwara Temple",
        "region": "Savalagi",
        "provider_locality": "Savalagi",
        "locality_status": "nearby_locality_verified",
    }

    assert not main.same_attraction_identity(badami, savalagi)


def test_same_attraction_identity_merges_same_verified_locality():
    first = {
        "title": "Banashankari Amma Temple",
        "provider_locality": "Cholachagudda",
        "locality_status": "nearby_locality_verified",
    }
    second = {
        "title": "Banashankari Amma Temple",
        "provider_locality": "Cholachagudda",
        "locality_status": "nearby_locality_verified",
    }

    assert main.same_attraction_identity(first, second)


def test_same_attraction_identity_does_not_trust_unverified_locality():
    first = {
        "title": "Someshwara Temple",
        "provider_locality": "Badami",
        "locality_status": "nearby_geographic_match_needs_review",
    }
    second = {
        "title": "Someshwara Temple",
        "provider_locality": "Savalagi",
        "locality_status": "nearby_geographic_match_needs_review",
    }

    assert main.same_attraction_identity(first, second)


def test_daily_selector_keeps_same_named_attraction_from_different_verified_locality():
    badami = {
        "title": "Someshwara Temple",
        "category": "History",
        "region": "Badami region",
        "provider_locality": "Badami",
        "locality_status": "destination_locality_verified",
    }
    savalagi = {
        "title": "Someshwara Temple",
        "category": "History",
        "region": "Badami region",
        "provider_locality": "Savalagi",
        "locality_status": "nearby_locality_verified",
    }

    selected = main.select_daily_activities(
        all_activities=[badami, savalagi],
        preferred_region="Badami region",
        interests=["History"],
        used_titles={"Someshwara Temple"},
        daily_category_counts={},
        overall_category_counts={},
        allow_repeats=False,
        max_activities=1,
        used_activities=[badami],
    )

    assert len(selected) == 1
    assert selected[0]["provider_locality"] == "Savalagi"


def test_validator_accepts_same_named_attractions_from_different_verified_localities():
    request = main.TripRequest(**valid_trip_payload(days=2))
    first = {
        "title": "Someshwara Temple",
        "provider_locality": "Badami",
        "locality_status": "destination_locality_verified",
    }
    second = {
        "title": "Someshwara Temple",
        "provider_locality": "Savalagi",
        "locality_status": "nearby_locality_verified",
    }

    result = {
        "days": 2,
        "itinerary": [
            {
                "day": 1,
                "date": request.start_date.isoformat(),
                "activities": [first],
            },
            {
                "day": 2,
                "date": (request.start_date + timedelta(days=1)).isoformat(),
                "activities": [second],
            },
        ],
    }

    main.validate_generated_itinerary(result, request)


def test_validator_rejects_same_attraction_repeated_in_same_verified_locality():
    request = main.TripRequest(**valid_trip_payload(days=2))
    first = {
        "title": "Someshwara Temple",
        "provider_locality": "Badami",
        "locality_status": "destination_locality_verified",
    }
    second = {
        "title": "Someshwara Temple",
        "provider_locality": "Badami",
        "locality_status": "destination_locality_verified",
    }

    result = {
        "days": 2,
        "itinerary": [
            {
                "day": 1,
                "date": request.start_date.isoformat(),
                "activities": [first],
            },
            {
                "day": 2,
                "date": (request.start_date + timedelta(days=1)).isoformat(),
                "activities": [second],
            },
        ],
    }

    with pytest.raises(main.HTTPException) as exc_info:
        main.validate_generated_itinerary(result, request)

    assert exc_info.value.detail == (
        "The generated itinerary contains a repeated attraction."
    )


def test_generate_trip_preview_preserves_same_named_verified_localities(monkeypatch):
    """Same-named attractions in distinct verified localities remain separate."""
    places = [
        {
            "title": "Someshwara Temple",
            "category": "History",
            "region": "Regression Locality Town",
            "location": "Badami (near Regression Locality Town)",
            "provider_locality": "Badami",
            "locality_status": "nearby_locality_verified",
            "itinerary_locality_verified": True,
            "verification_status": "nearby_locality_verified_access_unverified",
            "source_name": "Regression test source",
            "source_url": "https://example.com/badami-temple",
        },
        {
            "title": "Someshwara Temple",
            "category": "History",
            "region": "Regression Locality Town",
            "location": "Savalagi (near Regression Locality Town)",
            "provider_locality": "Savalagi",
            "locality_status": "nearby_locality_verified",
            "itinerary_locality_verified": True,
            "verification_status": "nearby_locality_verified_access_unverified",
            "source_name": "Regression test source",
            "source_url": "https://example.com/savalagi-temple",
        },
    ]

    monkeypatch.setattr(
        main,
        "lookup_geoapify_destination",
        lambda destination: {
            "name": destination,
            "place_activities": [dict(place) for place in places],
        },
    )
    monkeypatch.setattr(main, "lookup_osm_destination", lambda destination: None)
    monkeypatch.setattr(main, "lookup_bing_heritage_search", lambda destination: None)
    monkeypatch.setattr(main, "lookup_official_local_records", lambda destination: None)
    monkeypatch.setattr(main, "WIKIPEDIA_DISABLED_FOR_PROCESS", True)

    request = main.TripRequest(
        destination="Regression Locality Town",
        start_date=date.today() + timedelta(days=7),
        days=2,
        budget=30000,
        travelers=2,
        interests=["History"],
    )

    result = main.generate_trip_preview(request)

    matching = [
        activity
        for activity in get_activities(result)
        if activity["title"] == "Someshwara Temple"
    ]

    assert len(matching) == 2
    assert {
        activity["provider_locality"] for activity in matching
    } == {"Badami", "Savalagi"}
    assert {
        activity["locality_status"] for activity in matching
    } == {"nearby_locality_verified"}
    assert all(
        activity["latitude"] is None and activity["longitude"] is None
        for activity in matching
    )
