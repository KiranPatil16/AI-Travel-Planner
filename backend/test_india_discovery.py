import pytest
from india_discovery.discovery import _deduplicate, discover_destination


def test_deduplicate_by_normalized_name_and_coordinates():
    records = [
        {"name": "Old Fort", "latitude": 15.0, "longitude": 75.0, "sources": []},
        {"name": " old   fort ", "latitude": 15.00001, "longitude": 75.00001, "sources": []},
        {"name": "Lake", "latitude": 15.1, "longitude": 75.1, "sources": []},
    ]
    assert len(_deduplicate(records)) == 2


def test_deduplicate_by_provider_record_id():
    records = [
        {"name": "Museum A", "latitude": None, "longitude": None,
         "sources": [{"record_id": "abc"}]},
        {"name": "Museum renamed", "latitude": None, "longitude": None,
         "sources": [{"record_id": "abc"}]},
    ]
    assert len(_deduplicate(records)) == 1


@pytest.mark.asyncio
async def test_missing_key_returns_no_fabricated_places(monkeypatch):
    import india_discovery.discovery as discovery

    monkeypatch.delenv("GEOAPIFY_API_KEY", raising=False)
    monkeypatch.delenv("GEOAPIFY_KEY", raising=False)

    async def no_official_records(destination, state):
        return [], {
            "provider": "incredible_india",
            "status": "empty",
            "candidates_received": 0,
            "message": "No official page found.",
        }

    monkeypatch.setattr(
        discovery, "discover_incredible_india_places",
        no_official_records,
    )

    result = await discover_destination("Some Village", "Karnataka")
    assert result["places"] == []
    assert result["requested_destination"] == "Some Village"
    assert any("fabricated" in item for item in result["limitations"])



def test_incredible_india_extracts_supported_jamkhandi_attractions():
    from india_discovery.discovery import parse_incredible_india_page

    html = """
    <html><body>
      <img src="https://example.com/ramatirtha_palace_jamkhandi-attr-hero">
      <div class="inc-container-text">
        <p>Jamkhandi is known for its Patwardhan Palace,
        an architectural masterpiece.</p>
        <p>Of particular note is Melgiri Kemp Lingeshwara Temple
        on top of a hill.</p>
      </div>
      <div class="nearby-attractions">Gol Gumbaz</div>
    </body></html>
    """

    places = parse_incredible_india_page(
        html,
        "https://www.incredibleindia.gov.in/en/karnataka/vijayapura/jamkhandi",
        "Jamkhandi",
        "Karnataka",
    )

    names = {place["name"] for place in places}
    assert "Patwardhan Palace (Ramatirtha Palace)" in names
    assert "Melgiri Kemp Lingeshwara Temple" in names
    assert "Gol Gumbaz" not in names

    for place in places:
        assert place["latitude"] is None
        assert place["longitude"] is None
        assert place["sources"][0]["provider"] == "incredible_india"


def test_incredible_india_rejects_wrong_destination_page():
    from india_discovery.discovery import parse_incredible_india_page

    html = """
    <div class="inc-container-text">
      Patwardhan Palace
      Melgiri Kemp Lingeshwara Temple
    </div>
    """

    places = parse_incredible_india_page(
        html,
        "https://www.incredibleindia.gov.in/en/karnataka/vijayapura/badami",
        "Jamkhandi",
        "Karnataka",
    )
    assert places == []


def test_incredible_india_extracts_generic_destination_cards():
    from india_discovery.discovery import parse_incredible_india_page

    html = """
    <div class="row inc-attraction-v1">
      <div class="inc-attraction-v1-content">
        <a href="/en/karnataka/badami/badami-fort">Badami Fort</a>
        <a href="/en/karnataka/badami/badami-fort">Explore</a>
        <img alt="Badami Fort in Karnataka"
             src="https://example.com/badami-fort.jpg">
      </div>
    </div>
    <div class="row inc-attraction-v1">
      <a href="/en/karnataka/badami/aihole">Aihole</a>
      <img alt="Aihole near Badami"
           src="https://example.com/aihole.jpg">
    </div>
    <div class="nearby-attractions">
      <a href="/en/karnataka/hampi/virupaksha-temple">Virupaksha Temple</a>
    </div>
    """

    places = parse_incredible_india_page(
        html,
        "https://www.incredibleindia.gov.in/en/karnataka/badami",
        "Badami",
        "Karnataka",
    )

    by_name = {place["name"]: place for place in places}

    assert "Badami Fort" in by_name
    assert "Aihole" in by_name
    assert "Virupaksha Temple" not in by_name

    for name in ("Badami Fort", "Aihole"):
        place = by_name[name]
        assert place["locality"] is None
        assert place["locality_status"] == "not_verified"
        assert place["latitude"] is None
        assert place["longitude"] is None
        assert place["verification_status"] == (
            "official_destination_card_locality_unverified"
        )
        assert place["sources"][0]["url"].startswith(
            "https://www.incredibleindia.gov.in/en/karnataka/badami/"
        )


def test_incredible_india_rejects_external_card_links():
    from india_discovery.discovery import parse_incredible_india_page

    html = """
    <div class="row inc-attraction-v1">
      <a href="https://example.com/attraction">Unknown Attraction</a>
    </div>
    """

    places = parse_incredible_india_page(
        html,
        "https://www.incredibleindia.gov.in/en/karnataka/badami",
        "Badami",
        "Karnataka",
    )

    assert places == []


def test_jamakhandi_spelling_variant_matches_jamkhandi():
    from india_discovery.discovery import _same_locality

    assert _same_locality("Jamakhandi", "Jamkhandi")
    assert _same_locality("Jamkhandi", "Jamakhandi")
    assert not _same_locality("Yallati", "Jamkhandi")


def test_osm_feature_classification():
    from india_discovery.discovery import _classify_feature

    assert _classify_feature({"historic": "ruins"}) == "historic_feature"
    assert _classify_feature({"historic": "monument"}) == "historic_feature"
    assert _classify_feature({"historic": "building"}) == "historic_building"
    assert _classify_feature({"natural": "peak"}) == "natural_landmark"
    assert _classify_feature({"natural": "cave_entrance"}) == "natural_landmark"
    assert _classify_feature({"tourism": "attraction"}) == "mapped_tourism_attraction"
    assert _classify_feature({"leisure": "park"}) == "mapped_park"
    assert _classify_feature({"building": "yes"}) == "mapped_building"
    assert _classify_feature({}) == "other_mapped_feature"


def test_usable_candidate_allows_missing_coordinate_pair():
    from india_discovery.discovery import _is_usable_candidate

    base = {
        "name": "Matanga Hill",
        "feature_type": "natural_landmark",
        "verification_status": "provider_record",
        "locality_status": "provider_reported_match",
        "latitude": 15.0,
        "longitude": 76.0,
    }

    assert _is_usable_candidate(base)

    # Missing coordinates do not disqualify an otherwise eligible attraction.
    assert _is_usable_candidate({
        **base,
        "latitude": None,
        "longitude": None,
    })

    # Incomplete or invalid coordinate pairs remain ineligible.
    for changes in (
        {"name": "Gopura"},
        {"name": "Small Temple (no-named)"},
        {"feature_type": "mapped_building"},
        {"locality_status": "provider_reported_nearby"},
        {"latitude": None},
        {"longitude": None},
        {"latitude": 95.0, "longitude": 76.0},
        {"latitude": "invalid", "longitude": 76.0},
        {"verification_status": "official_page_heritage_reference"},
    ):
        assert not _is_usable_candidate({**base, **changes})


def test_park_is_usable_but_official_reference_without_coordinates_is_not():
    from india_discovery.discovery import _is_usable_candidate

    park = {
        "name": "Vijay Nagar Park",
        "feature_type": "mapped_park",
        "verification_status": "provider_record",
        "locality_status": "provider_reported_match",
        "latitude": 16.5063,
        "longitude": 75.3027,
    }

    official_reference = {
        "name": "Melgiri Kemp Lingeshwara Temple",
        "feature_type": None,
        "verification_status": "official_page_heritage_reference",
        "locality_status": "official_source_claimed",
        "latitude": None,
        "longitude": None,
    }

    assert _is_usable_candidate(park)
    assert not _is_usable_candidate(official_reference)


def test_castles_and_forts_are_classified_as_historic_features():
    from india_discovery.discovery import _classify_feature

    assert _classify_feature({"historic": "castle"}) == "historic_feature"
    assert _classify_feature({"historic": "fort"}) == "historic_feature"


def test_user_confirmed_ramteertha_temple_is_not_map_ready():
    from india_discovery.discovery import _is_usable_candidate

    ramteertha = {
        "name": "Ramteertha Temple",
        "feature_type": "user_confirmed_religious_site",
        "verification_status": "provider_record",
        "locality_status": "user_confirmed_match",
        "latitude": None,
        "longitude": None,
    }

    assert not _is_usable_candidate(ramteertha)


def test_nearby_place_is_not_usable_as_destination_attraction():
    from india_discovery.discovery import _is_usable_candidate

    nearby_masjid = {
        "name": "Kumbarahall Masjid",
        "feature_type": "other_mapped_feature",
        "verification_status": "provider_record",
        "locality_status": "provider_reported_nearby",
        "latitude": 16.5402923,
        "longitude": 75.3324449,
    }

    assert not _is_usable_candidate(nearby_masjid)


def test_religious_sites_are_classified_separately():
    from india_discovery.discovery import _classify_feature

    assert _classify_feature({
        "amenity": "place_of_worship",
        "religion": "hindu",
    }) == "mapped_religious_site"

    assert _classify_feature({
        "amenity": "place_of_worship",
        "religion": "muslim",
    }) == "mapped_religious_site"

    assert _classify_feature({
        "amenity": "place_of_worship",
        "religion": "christian",
    }) == "mapped_religious_site"


def test_religious_sites_are_not_automatically_usable():
    from india_discovery.discovery import (
        _classify_feature,
        _is_usable_candidate,
    )

    place = {
        "name": "Named Temple",
        "feature_type": _classify_feature({
            "amenity": "place_of_worship",
            "religion": "hindu",
        }),
        "verification_status": "provider_record",
        "locality_status": "provider_reported_match",
        "latitude": 16.5,
        "longitude": 75.2,
    }

    assert not _is_usable_candidate(place)



@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("destination", "state", "level", "district", "subdistrict_code"),
    [
        ("Jamkhandi", "Karnataka", "subdistrict", "Bagalkote", "5443"),
        ("Badami", "Karnataka", "subdistrict", "Bagalkote", "5446"),
        ("Purulia", "West Bengal", "district", "Purulia", None),
    ],
)
async def test_lgd_area_is_returned_in_csv_fallback(
    monkeypatch, destination, state, level, district, subdistrict_code
):
    import india_discovery.discovery as discovery

    monkeypatch.delenv("GEOAPIFY_API_KEY", raising=False)
    monkeypatch.delenv("GEOAPIFY_KEY", raising=False)

    monkeypatch.setattr(
        discovery,
        "resolve_administrative_area",
        lambda destination, state=None: {
            "status": "matched",
            "level": level,
            "name": destination,
            "state": state,
            "district": district,
            "subdistrict_code": subdistrict_code,
            "matches": [],
        },
    )

    async def no_official_records(destination, state):
        return [], {
            "provider": "incredible_india",
            "status": "empty",
            "candidates_received": 0,
            "message": "Mocked in unit test.",
        }

    monkeypatch.setattr(
        discovery, "discover_incredible_india_places", no_official_records
    )

    result = await discover_destination(destination, state)

    area = result["administrative_area"]
    assert area["status"] == "matched"
    assert area["level"] == level
    assert area["district"] == district
    assert area["subdistrict_code"] == subdistrict_code
    assert result["state"] == state
    assert any(
        item["provider"] == "india_lgd"
        for item in result["diagnostics"]
    )


@pytest.mark.asyncio
async def test_lgd_area_supplies_state_when_state_is_omitted(monkeypatch):
    import india_discovery.discovery as discovery

    monkeypatch.delenv("GEOAPIFY_API_KEY", raising=False)
    monkeypatch.delenv("GEOAPIFY_KEY", raising=False)

    monkeypatch.setattr(
        discovery,
        "resolve_administrative_area",
        lambda destination, state=None: {
            "status": "matched",
            "level": "subdistrict",
            "name": "Jamkhandi",
            "state": "Karnataka",
            "district": "Bagalkote",
            "subdistrict_code": "5443",
            "matches": [],
        },
    )

    async def no_official_records(destination, state):
        return [], {
            "provider": "incredible_india",
            "status": "empty",
            "candidates_received": 0,
            "message": "Mocked in unit test.",
        }

    monkeypatch.setattr(
        discovery, "discover_incredible_india_places", no_official_records
    )

    result = await discover_destination("Jamkhandi")

    assert result["state"] == "Karnataka"
    assert result["administrative_area"]["district"] == "Bagalkote"


def test_generic_and_destination_labels_are_rejected():
    from india_discovery.discovery import (
        _is_generic_feature_name,
        _is_usable_candidate,
    )

    base = {
        "feature_type": "historic_feature",
        "verification_status": "provider_record",
        "locality_status": "provider_reported_match",
        "locality": "Orchha",
        "latitude": 25.35,
        "longitude": 78.64,
    }

    for name in ("Site", "Unnamed site", "Point of Interest", "Orchha"):
        assert not _is_usable_candidate({**base, "name": name})

    assert _is_generic_feature_name("Site")
    assert not _is_generic_feature_name("Raiman Daua Ki Kothi")
    assert _is_usable_candidate({
        **base,
        "name": "Raiman Daua Ki Kothi",
    })


def test_named_nearby_heritage_place_keeps_its_locality():
    from india_discovery.discovery import _is_usable_nearby_candidate

    place = {
        "name": "Teen Dasi Mahal",
        "locality": "Dhimarpura",
        "feature_type": "historic_feature",
        "verification_status": "provider_record",
        "locality_status": "provider_reported_nearby",
        "latitude": 25.3541,
        "longitude": 78.6481,
        "raw_attributes": {"distance_m": 812},
    }

    assert _is_usable_nearby_candidate(place)
    assert place["locality"] == "Dhimarpura"

    distant_place = {
        **place,
        "locality": "Jhansi",
        "name": "School Park",
        "raw_attributes": {"distance_m": 9519},
    }
    assert not _is_usable_nearby_candidate(distant_place)

    assert not _is_usable_nearby_candidate({
        **place, "latitude": 999,
    })
    assert not _is_usable_nearby_candidate({
        **place, "longitude": 999,
    })
    assert not _is_usable_nearby_candidate({
        **place, "latitude": None,
    })


@pytest.mark.asyncio
async def test_missing_geoapify_key_still_returns_official_references(monkeypatch):
    import india_discovery.discovery as discovery

    monkeypatch.delenv("GEOAPIFY_API_KEY", raising=False)
    monkeypatch.delenv("GEOAPIFY_KEY", raising=False)

    official_place = {
        "name": "Patwardhan Palace (Ramatirtha Palace)",
        "locality": None,
        "locality_status": "not_verified",
        "feature_type": "historic_building",
        "latitude": None,
        "longitude": None,
        "verification_status": "official_destination_card_locality_unverified",
        "sources": [{
            "provider": "incredible_india",
            "url": "https://www.incredibleindia.gov.in/example",
        }],
        "evidence_notes": [
            "Listed on an official destination page.",
            "Exact locality is not independently verified.",
        ],
    }

    async def fake_official_discovery(destination, state):
        return [official_place], {
            "provider": "incredible_india",
            "status": "success",
            "candidates_received": 1,
            "message": None,
        }

    monkeypatch.setattr(
        discovery, "discover_incredible_india_places",
        fake_official_discovery,
    )

    result = await discovery.discover_destination(
        "Jamkhandi", "Karnataka"
    )

    assert len(result["places"]) == 1
    assert len(result["reference_places"]) == 1
    assert result["usable_places"] == []
    assert result["places"][0]["latitude"] is None
    assert result["places"][0]["longitude"] is None
    assert result["places"][0]["sources"][0]["provider"] == "incredible_india"

@pytest.mark.asyncio
async def test_csv_fallback_preserves_official_references(monkeypatch):
    import india_discovery.discovery as discovery

    official = {
        "name": "Patwardhan Palace",
        "locality": None,
        "locality_status": "not_verified",
        "feature_type": "historic_building",
        "latitude": None,
        "longitude": None,
        "verification_status": "official_destination_card_locality_unverified",
        "sources": [{"provider": "incredible_india"}],
        "evidence_notes": ["Official destination reference."],
    }

    csv_place = {
        "name": "Verified Park",
        "locality": "Jamkhandi",
        "locality_status": "csv_confirmed_match",
        "feature_type": "mapped_park",
        "latitude": None,
        "longitude": None,
        "verification_status": "csv_verified_record",
        "sources": [{"provider": "csv_catalog"}],
    }

    monkeypatch.setattr(
        discovery, "_load_csv_places",
        lambda destination, state: [csv_place],
    )

    async def fake_official(destination, state):
        return [official], {
            "provider": "incredible_india",
            "status": "success",
            "candidates_received": 1,
            "message": None,
        }

    monkeypatch.setattr(
        discovery, "discover_incredible_india_places", fake_official
    )

    result = await discovery._csv_fallback_result(
        "Jamkhandi", "Karnataka", [], []
    )

    assert len(result["places"]) == 2
    assert result["usable_places"] == [csv_place]
    assert result["reference_places"] == [official]
    assert any(
        item["provider"] == "incredible_india"
        for item in result["diagnostics"]
    )


@pytest.mark.asyncio
async def test_official_source_failure_does_not_break_geoapify(
    monkeypatch,
):
    import india_discovery.discovery as discovery

    monkeypatch.setattr(discovery, "_key", lambda: "test-key")
    monkeypatch.setattr(
        discovery,
        "resolve_administrative_area",
        lambda destination, state: None,
    )
    monkeypatch.setattr(
        discovery,
        "_load_csv_places",
        lambda destination, state: [],
    )

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params):
            if "/v1/geocode/search" in url:
                return FakeResponse({
                    "results": [{
                        "country": "India",
                        "state": "Karnataka",
                        "city": "Testville",
                        "lat": 16.0,
                        "lon": 75.0,
                        "formatted": "Testville, Karnataka, India",
                    }]
                })

            return FakeResponse({
                "features": [{
                    "id": "test-place",
                    "properties": {
                        "name": "Test Heritage Site",
                        "city": "Testville",
                        "state": "Karnataka",
                        "country": "India",
                        "lat": 16.01,
                        "lon": 75.01,
                        "categories": ["tourism.sights"],
                        "datasource": {"raw": {}},
                    },
                }]
            })

    monkeypatch.setattr(discovery.httpx, "AsyncClient", FakeClient)

    async def failing_official_source(destination, state):
        raise RuntimeError("Official source unavailable")

    monkeypatch.setattr(
        discovery,
        "discover_incredible_india_places",
        failing_official_source,
    )

    result = await discovery.discover_destination(
        "Testville", "Karnataka"
    )

    assert any(
        place["name"] == "Test Heritage Site"
        for place in result["places"]
    )
    assert any(
        item["provider"] == "incredible_india"
        and item["status"] == "error"
        for item in result["diagnostics"]
    )


@pytest.mark.asyncio
async def test_geoapify_diagnostic_excludes_official_candidates(monkeypatch):
    import india_discovery.discovery as discovery

    monkeypatch.setattr(discovery, "_key", lambda: "test-key")
    monkeypatch.setattr(
        discovery, "resolve_administrative_area",
        lambda destination, state: None,
    )
    monkeypatch.setattr(
        discovery, "_load_csv_places",
        lambda destination, state: [],
    )

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params):
            if "/v1/geocode/search" in url:
                return FakeResponse({
                    "results": [{
                        "country": "India",
                        "state": "Karnataka",
                        "city": "Testville",
                        "lat": 16.0,
                        "lon": 75.0,
                        "formatted": "Testville, Karnataka, India",
                    }]
                })

            return FakeResponse({
                "features": [{
                    "id": "geo-place",
                    "properties": {
                        "name": "Geoapify Heritage Site",
                        "city": "Testville",
                        "state": "Karnataka",
                        "country": "India",
                        "lat": 16.01,
                        "lon": 75.01,
                        "categories": ["tourism.sights"],
                        "datasource": {"raw": {}},
                    },
                }]
            })

    monkeypatch.setattr(discovery.httpx, "AsyncClient", FakeClient)

    official_place = {
        "name": "Official Heritage Reference",
        "locality": None,
        "locality_status": "not_verified",
        "feature_type": "historic_building",
        "latitude": None,
        "longitude": None,
        "verification_status": "official_destination_card_locality_unverified",
        "sources": [{"provider": "incredible_india"}],
        "evidence_notes": ["Official destination reference."],
    }

    async def fake_official(destination, state):
        return [official_place], {
            "provider": "incredible_india",
            "status": "success",
            "candidates_received": 1,
            "message": None,
        }

    monkeypatch.setattr(
        discovery, "discover_incredible_india_places", fake_official
    )

    result = await discovery.discover_destination(
        "Testville", "Karnataka"
    )

    geoapify_diagnostic = next(
        item for item in result["diagnostics"]
        if item["provider"] == "geoapify_places"
    )

    assert geoapify_diagnostic["candidates_received"] == 1
    assert any(
        place["name"] == "Official Heritage Reference"
        for place in result["places"]
    )


def test_deduplicate_same_name_and_locality_within_150_metres():
    records = [
        {
            "name": "East Sule Bazaar Arcade",
            "locality": "Hampi",
            "latitude": 15.3334373,
            "longitude": 76.469941,
            "sources": [],
        },
        {
            "name": "East Sule Bazaar Arcade",
            "locality": "Hampi",
            "latitude": 15.3341459,
            "longitude": 76.4702714,
            "sources": [],
        },
    ]
    assert len(_deduplicate(records)) == 1


def test_deduplicate_preserves_same_name_in_different_localities():
    records = [
        {
            "name": "Shiva Temple",
            "locality": "Hampi",
            "latitude": 15.333,
            "longitude": 76.469,
            "sources": [],
        },
        {
            "name": "Shiva Temple",
            "locality": "Anegundi",
            "latitude": 15.3331,
            "longitude": 76.4691,
            "sources": [],
        },
    ]
    assert len(_deduplicate(records)) == 2


def test_deduplicate_preserves_same_name_beyond_150_metres():
    records = [
        {
            "name": "East Sule Bazaar Arcade",
            "locality": "Hampi",
            "latitude": 15.333,
            "longitude": 76.469,
            "sources": [],
        },
        {
            "name": "East Sule Bazaar Arcade",
            "locality": "Hampi",
            "latitude": 15.336,
            "longitude": 76.469,
            "sources": [],
        },
    ]
    assert len(_deduplicate(records)) == 2
