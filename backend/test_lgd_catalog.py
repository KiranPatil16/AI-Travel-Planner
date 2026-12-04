from india_discovery.lgd_catalog import resolve_administrative_area


def test_resolves_jamkhandi_subdistrict():
    result = resolve_administrative_area("Jamkhandi", "Karnataka")

    assert result["status"] == "matched"
    assert result["level"] == "subdistrict"
    assert result["state"] == "Karnataka"
    assert result["district"] == "Bagalkote"
    assert result["district_code"] == "524"
    assert result["subdistrict_code"] == "5443"


def test_resolves_badami_subdistrict():
    result = resolve_administrative_area("Badami", "Karnataka")

    assert result["status"] == "matched"
    assert result["level"] == "subdistrict"
    assert result["district"] == "Bagalkote"
    assert result["subdistrict_code"] == "5446"


def test_resolves_purulia_district():
    result = resolve_administrative_area("Purulia", "West Bengal")

    assert result["status"] == "matched"
    assert result["level"] == "district"
    assert result["district_code"] == "321"


def test_resolves_karnataka_state():
    result = resolve_administrative_area("Karnataka")

    assert result["status"] == "matched"
    assert result["level"] == "state"
    assert result["state_code"] == "29"


def test_wrong_state_does_not_match():
    assert resolve_administrative_area("Jamkhandi", "Maharashtra") is None


def test_unknown_name_does_not_match():
    assert resolve_administrative_area("UnknownPlace123") is None
