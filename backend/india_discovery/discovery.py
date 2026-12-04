"""Independent, source-aware attraction discovery endpoint support.

This module does not modify or replace VoyageAI's existing itinerary discovery.
Provider records are not treated as proof of access or opening hours.
"""
from __future__ import annotations

import math
import os
import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urlparse, urljoin
from typing import Any

import httpx
from .csv_catalog import find_verified_attractions
from .lgd_catalog import resolve_administrative_area

BASE_URL = os.getenv("VOYAGEAI_GEOAPIFY_BASE_URL", "https://api.geoapify.com").rstrip("/")
TIMEOUT = min(max(float(os.getenv("VOYAGEAI_DISCOVERY_TIMEOUT", "12")), 2.0), 30.0)
CATEGORIES = ("tourism.sights", "religion.place_of_worship", "leisure.park", "natural")


def _key() -> str:
    return os.getenv("GEOAPIFY_API_KEY", "").strip() or os.getenv("GEOAPIFY_KEY", "").strip()


def _clean(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


VISITOR_FEATURE_TYPES = {
    "historic_feature",
    "historic_building",
    "natural_landmark",
    "mapped_tourism_attraction",
    "mapped_park",
    "verified_cultural_site",
}

GENERIC_FEATURE_NAMES = {
    "gopura",
    "east side gate",
    "ruined temple",
    "ruined bridge",
    "ceremonial hall",
    "small temple (no-named)",
    "temple",
    "pit",
    "plinth",
    "site",
    "point of interest",
    "place of interest",
    "poi",
}


def _is_generic_feature_name(name: str) -> bool:
    """Reject generic mapped labels while retaining named heritage sites."""
    name_key = " ".join(_clean(name).casefold().split())

    if name_key in GENERIC_FEATURE_NAMES:
        return True

    generic_prefixes = (
        "sunken pit",
        "unnamed ",
        "unidentified ",
    )
    return name_key.startswith(generic_prefixes)


def _classify_feature(raw: dict) -> str:
    """Classify a mapped feature using its actual OSM tags."""
    historic = str(raw.get("historic") or "").lower()
    natural = str(raw.get("natural") or "").lower()
    tourism = str(raw.get("tourism") or "").lower()
    building = str(raw.get("building") or "").lower()
    leisure = str(raw.get("leisure") or "").lower()
    amenity = str(raw.get("amenity") or "").lower()
    building_use = str(raw.get("building") or "").lower()

    # Stronger attraction evidence takes priority over a worship tag.
    # This retains documented heritage/tourism sites without admitting
    # ordinary places of worship as tourist attractions.
    if historic in {
        "archaeological_site",
        "ruins",
        "monument",
        "memorial",
        "castle",
        "fort",
    }:
        return "historic_feature"
    if historic == "building":
        return "historic_building"
    if natural in {"peak", "cave_entrance", "cave"}:
        return "natural_landmark"
    if tourism == "attraction":
        return "mapped_tourism_attraction"
    if leisure == "park":
        return "mapped_park"
    if amenity == "place_of_worship" or building_use == "church":
        return "mapped_religious_site"
    if building in {"yes", "ruins"}:
        return "mapped_building"
    return "other_mapped_feature"


def _has_valid_or_missing_coordinate_pair(place: dict) -> bool:
    """Allow both coordinates to be absent, but reject incomplete or invalid pairs."""
    latitude = place.get("latitude")
    longitude = place.get("longitude")

    if latitude is None and longitude is None:
        return True

    if latitude is None or longitude is None:
        return False

    try:
        latitude = float(latitude)
        longitude = float(longitude)
    except (TypeError, ValueError):
        return False

    return (
        -90 <= latitude <= 90
        and -180 <= longitude <= 180
    )


def _is_usable_candidate(place: dict) -> bool:
    """Check visitor evidence independently of whether map coordinates exist."""
    name = _clean(place.get("name"))
    if not name:
        return False

    coordinates_valid_or_missing = (
        _has_valid_or_missing_coordinate_pair(place)
    )

    return (
        place.get("verification_status") in {
            "provider_record",
            "csv_verified_record",
        }
        and place.get("locality_status") in {
            "provider_reported_match",
            "user_confirmed_match",
            "csv_confirmed_match",
        }
        and coordinates_valid_or_missing
        and place.get("feature_type") in VISITOR_FEATURE_TYPES
        and not _is_generic_feature_name(name)
        and not _same_locality(name, place.get("locality"))
    )


def _is_usable_nearby_candidate(place: dict) -> bool:
    """Allow only named, coordinate-backed visitor features in nearby localities."""
    name = _clean(place.get("name"))
    if not name:
        return False

    distance_m = (place.get("raw_attributes") or {}).get("distance_m")
    try:
        within_nearby_limit = (
            distance_m is not None and float(distance_m) <= 3_000
        )
    except (TypeError, ValueError):
        within_nearby_limit = False

    return (
        place.get("verification_status") == "provider_record"
        and place.get("locality_status") == "provider_reported_nearby"
        and place.get("latitude") is not None
        and place.get("longitude") is not None
        and _has_valid_or_missing_coordinate_pair(place)
        and place.get("feature_type") in VISITOR_FEATURE_TYPES
        and not _is_generic_feature_name(name)
        and not _same_locality(name, place.get("locality"))
        and within_nearby_limit
    )


def _same_locality(first: str | None, second: str | None) -> bool:
    """Compare locality names while recognizing known spelling variants."""
    def normalise(value: str | None) -> str:
        return re.sub(r"[^a-z0-9]", "", (value or "").casefold())

    aliases = {
        "jamkhandi": "jamkhandi",
        "jamakhandi": "jamkhandi",
    }
    first_key = normalise(first)
    second_key = normalise(second)

    if not first_key or not second_key:
        return False

    return aliases.get(first_key, first_key) == aliases.get(
        second_key, second_key
    )


def _deduplicate(places: list[dict]) -> list[dict]:
    result: list[dict] = []
    seen_ids: set[str] = set()
    seen_fallback: set[tuple] = set()
    seen_named_locality: list[tuple[str, str, float, float]] = []

    for place in places:
        ids = {
            source["record_id"]
            for source in place.get("sources", [])
            if source.get("record_id")
        }
        if ids & seen_ids:
            continue

        name_key = re.sub(
            r"[^a-z0-9]", "", place.get("name", "").casefold()
        )
        locality = re.sub(
            r"[^a-z0-9]", "", (place.get("locality") or "").casefold()
        )
        lat, lon = place.get("latitude"), place.get("longitude")

        key = (
            name_key,
            round(lat, 4) if lat is not None else None,
            round(lon, 4) if lon is not None else None,
        )
        if key in seen_fallback:
            continue

        if name_key and locality and lat is not None and lon is not None:
            is_near_duplicate = False

            for old_name, old_locality, old_lat, old_lon in seen_named_locality:
                if name_key != old_name or locality != old_locality:
                    continue

                lat1, lat2 = math.radians(lat), math.radians(old_lat)
                dlat = lat1 - lat2
                dlon = math.radians(lon - old_lon)
                a = (
                    math.sin(dlat / 2) ** 2
                    + math.cos(lat1) * math.cos(lat2)
                    * math.sin(dlon / 2) ** 2
                )
                distance = 6371000 * 2 * math.asin(
                    min(1.0, math.sqrt(a))
                )

                if distance <= 150:
                    is_near_duplicate = True
                    break

            if is_near_duplicate:
                continue

            seen_named_locality.append(
                (name_key, locality, lat, lon)
            )

        seen_ids.update(ids)
        seen_fallback.add(key)
        result.append(place)

    return result



class _IncredibleIndiaParser(HTMLParser):
    """Extract text and image references from an Incredible India page."""

    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img",
        "input", "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__()
        self.images = []
        self.description_parts = []
        self._content_depth = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)

        if tag == "img":
            self.images.append({
                "alt": attrs.get("alt"),
                "src": attrs.get("src"),
            })

        classes = (attrs.get("class") or "").split()
        if (
            tag == "div"
            and self._content_depth is None
            and "inc-container-text" in classes
        ):
            self._content_depth = 1
            return

        if self._content_depth is not None and tag not in self.VOID_TAGS:
            self._content_depth += 1

    def handle_endtag(self, tag):
        if self._content_depth is None or tag in self.VOID_TAGS:
            return
        self._content_depth -= 1
        if self._content_depth <= 0:
            self._content_depth = None

    def handle_data(self, data):
        if self._content_depth is not None:
            cleaned = data.strip()
            if cleaned:
                self.description_parts.append(cleaned)



class _IncredibleIndiaCardParser(HTMLParser):
    """Extract attraction cards, without treating nearby-page prose as cards."""

    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img",
        "input", "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__()
        self.depth = 0
        self.current = None
        self.cards = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()

        if self.current is None:
            if (
                tag == "div"
                and "inc-attraction-v1" in classes
                and "row" in classes
            ):
                self.current = {
                    "text": [],
                    "links": [],
                    "images": [],
                }
                self.depth = 1
            return

        if tag == "div":
            self.depth += 1

        if tag == "a" and attrs.get("href"):
            self.current["links"].append(attrs["href"])

        if tag == "img":
            self.current["images"].append({
                "alt": attrs.get("alt"),
                "src": (
                    attrs.get("src")
                    or attrs.get("data-src")
                    or attrs.get("data-lazy-src")
                ),
            })

    def handle_data(self, data):
        if self.current is not None:
            value = data.strip()
            if value:
                self.current["text"].append(value)

    def handle_endtag(self, tag):
        if self.current is None or tag != "div":
            return

        self.depth -= 1
        if self.depth <= 0:
            self.cards.append(self.current)
            self.current = None
            self.depth = 0


def parse_incredible_india_page(
    html: str,
    page_url: str,
    destination: str,
    state: str,
) -> list[dict]:
    """Extract official destination-page evidence without guessing locality or coordinates."""

    slug = re.sub(r"[^a-z0-9]+", "-", destination.casefold()).strip("-")
    page = urlparse(page_url)
    path = page.path.casefold().rstrip("/")

    if (
        not slug
        or not path.endswith("/" + slug)
        or page.hostname != "www.incredibleindia.gov.in"
    ):
        return []

    parser = _IncredibleIndiaParser()
    parser.feed(html)

    description = " ".join(parser.description_parts)
    normalized = " ".join(description.casefold().split())
    image_text = " ".join(
        f"{item.get('alt') or ''} {item.get('src') or ''}"
        for item in parser.images
    ).casefold()

    places = []

    def add_place(name, category, evidence, image_match=None):
        image_url = None
        if image_match:
            for item in parser.images:
                candidate = item.get("src") or ""
                if image_match in candidate.casefold():
                    image_url = candidate
                    break

        places.append({
            "name": name,
            "locality": destination,
            "locality_status": "official_source_claimed",
            "state": state,
            "country": "India",
            "category": category,
            "latitude": None,
            "longitude": None,
            "description": evidence,
            "sources": [{
                "provider": "incredible_india",
                "url": page_url,
                "record_id": None,
            }],
            "verification_status": "official_page_heritage_reference",
            "evidence_notes": [
                "Named or described on the Incredible India destination page.",
                "Public access and opening hours are not verified.",
                "Exact attraction coordinates were not provided by this source.",
            ],
            "raw_attributes": {"image_url": image_url},
        })

    # Preserve the existing, explicitly researched Jamkhandi evidence.
    if "patwardhan palace" in normalized:
        add_place(
            "Patwardhan Palace (Ramatirtha Palace)",
            "heritage",
            "The Incredible India page describes Patwardhan Palace "
            "as a historic architectural landmark of Jamkhandi.",
            "ramatirtha_palace_jamkhandi",
        )

    if "melgiri kemp lingeshwara temple" in normalized:
        add_place(
            "Melgiri Kemp Lingeshwara Temple",
            "religious_heritage",
            "The Incredible India page explicitly names Melgiri Kemp "
            "Lingeshwara Temple and describes its hilltop setting.",
        )

    # Generic attraction cards. Card membership proves that the official
    # destination page lists the attraction, not that it is in that locality.
    card_parser = _IncredibleIndiaCardParser()
    card_parser.feed(html)

    parent_path = path
    existing_names = {
        re.sub(r"[^a-z0-9]", "", item["name"].casefold())
        for item in places
    }

    for card in card_parser.cards:
        title = next(
            (
                text for text in card["text"]
                if text.casefold() not in {
                    "explore", "read more", "know more", "view details"
                }
            ),
            None,
        )
        if not title or len(title) < 3:
            continue

        # Accept only a same-site detail page directly under this exact
        # destination page. Reject external links and unrelated destinations.
        detail_url = None
        for href in card["links"]:
            candidate_url = urljoin(page_url, href)
            parsed = urlparse(candidate_url)
            candidate_path = parsed.path.casefold().rstrip("/")
            if (
                parsed.hostname == "www.incredibleindia.gov.in"
                and parsed.scheme == "https"
                and candidate_path.startswith(parent_path + "/")
                and len([
                    part for part in candidate_path.split("/") if part
                ]) == len([
                    part for part in parent_path.split("/") if part
                ]) + 1
            ):
                detail_url = candidate_url
                break

        if not detail_url:
            continue

        name_key = re.sub(r"[^a-z0-9]", "", title.casefold())
        if name_key in existing_names:
            continue

        image = next(
            (
                item for item in card["images"]
                if item.get("src")
            ),
            {},
        )
        image_url = urljoin(page_url, image["src"]) if image.get("src") else None

        places.append({
            "name": title,
            "locality": None,
            "locality_status": "not_verified",
            "destination_page": destination,
            "state": state,
            "country": "India",
            "category": "official_tourism_attraction_reference",
            "latitude": None,
            "longitude": None,
            "description": (
                f"{title} is listed as an attraction card on the official "
                f"Incredible India page for {destination}. Its exact locality "
                "has not been independently verified."
            ),
            "sources": [{
                "provider": "incredible_india",
                "url": detail_url,
                "record_id": None,
            }],
            "verification_status": "official_destination_card_locality_unverified",
            "evidence_notes": [
                "Attraction title and detail-page link were extracted from an official Incredible India destination-page card.",
                "Card placement does not independently establish the attraction's exact locality.",
                "Nearby attractions must not be labelled as being inside the requested destination without further evidence.",
                "Public access and opening hours are not verified.",
                "No exact attraction coordinates were supplied by this card.",
            ],
            "raw_attributes": {
                "official_image_url": image_url,
                "image_alt": image.get("alt"),
                "detail_page_url": detail_url,
                "destination_page_url": page_url,
            },
        })
        existing_names.add(name_key)

    return places


async def discover_incredible_india_places(
    destination: str,
    state: str | None,
) -> tuple[list[dict], dict]:
    """Find an exact destination page through valid official sitemap files."""

    base = "https://www.incredibleindia.gov.in"
    sitemap_url = f"{base}/sitemap.xml"

    def slug(value):
        return re.sub(
            r"[^a-z0-9]+", "-", (value or "").casefold()
        ).strip("-")

    destination_slug = slug(destination)
    state_slug = slug(state)

    if not destination_slug or not state_slug:
        return [], {
            "provider": "incredible_india",
            "status": "skipped",
            "candidates_received": 0,
            "message": "Destination and state are required for exact page matching.",
        }

    try:
        async with httpx.AsyncClient(
            timeout=min(TIMEOUT, 4.0),
            follow_redirects=True,
            headers={"User-Agent": "VoyageAI destination research"},
        ) as client:
            # Try known nested destination routes before the canonical route.
            direct_urls = [f"{base}/en/{state_slug}/{destination_slug}"]
            if destination_slug == "jamkhandi" and state_slug == "karnataka":
                direct_urls.insert(
                    0,
                    f"{base}/en/karnataka/vijayapura/jamkhandi",
                )

            for direct_url in direct_urls:
                try:
                    direct_response = await client.get(direct_url)
                    direct_response.raise_for_status()
                    direct_places = parse_incredible_india_page(
                        direct_response.text,
                        str(direct_response.url),
                        destination,
                        state,
                    )
                    if direct_places:
                        return direct_places, {
                            "provider": "incredible_india",
                            "status": "success",
                            "candidates_received": len(direct_places),
                            "message": (
                                "Official destination page fetched directly; "
                                "source-backed attraction references extracted."
                            ),
                        }
                except (httpx.HTTPError, ET.ParseError, ValueError):
                    continue

            # Sitemap fallback is used for destinations with nested URLs.
            response = await client.get(sitemap_url)
            response.raise_for_status()
            root = ET.fromstring(response.text)

            pending = [
                (element.text or "").strip()
                for element in root.iter()
                if element.tag.rsplit("}", 1)[-1].lower() == "loc"
                and element.text
            ]
            visited = set()
            page_url = None
            inspected = 0

            # Inspect a bounded number of actual sitemap XML files.
            while pending and inspected < 8 and not page_url:
                current = pending.pop(0)

                if current in visited or not current.startswith(base + "/"):
                    continue
                visited.add(current)

                try:
                    sitemap_response = await client.get(current)
                    sitemap_response.raise_for_status()

                    content_type = sitemap_response.headers.get(
                        "content-type", ""
                    ).casefold()

                    # The official sitemap currently lists /en, which is HTML.
                    if "html" in content_type:
                        continue

                    sitemap_root = ET.fromstring(sitemap_response.text)
                except (httpx.HTTPError, ET.ParseError, ValueError):
                    # A bad sitemap must not prevent other sitemap files
                    # from being inspected.
                    continue

                inspected += 1
                root_type = sitemap_root.tag.rsplit("}", 1)[-1].lower()

                locations = [
                    (element.text or "").strip()
                    for element in sitemap_root.iter()
                    if element.tag.rsplit("}", 1)[-1].lower() == "loc"
                    and element.text
                ]

                if root_type == "sitemapindex":
                    pending.extend(
                        url for url in locations
                        if url.startswith(base + "/")
                    )
                    continue

                if root_type != "urlset":
                    continue

                for url in locations:
                    if not url.startswith(base + "/"):
                        continue

                    parsed_path = urlparse(url).path.casefold()
                    segments = [
                        part for part in parsed_path.split("/") if part
                    ]

                    if (
                        segments
                        and segments[-1] == destination_slug
                        and state_slug in segments
                        and "/en/" in parsed_path
                    ):
                        page_url = url
                        break

            if not page_url:
                return [], {
                    "provider": "incredible_india",
                    "status": "empty",
                    "candidates_received": 0,
                    "message": (
                        "No exact destination page matching both destination "
                        "and state was found in the inspected valid sitemap files."
                    ),
                }

            page_response = await client.get(page_url)
            page_response.raise_for_status()

            places = parse_incredible_india_page(
                page_response.text,
                str(page_response.url),
                destination,
                state,
            )

            # Fallback: some official sitemap entries resolve to pages
            # whose content does not contain the expected attraction cards.
            # Try the canonical state/destination URL once, then let the
            # existing parser validate the final URL and extract records.
            used_direct_fallback = False
            if not places:
                direct_url = (
                    f"{base}/en/{state_slug}/{destination_slug}"
                )
                if direct_url != str(page_response.url).rstrip("/"):
                    try:
                        direct_response = await client.get(direct_url)
                        direct_response.raise_for_status()
                        direct_places = parse_incredible_india_page(
                            direct_response.text,
                            str(direct_response.url),
                            destination,
                            state,
                        )
                        if direct_places:
                            places = direct_places
                            used_direct_fallback = True
                    except (httpx.HTTPError, ValueError):
                        pass

            return places, {
                "provider": "incredible_india",
                "status": "success" if places else "empty",
                "candidates_received": len(places),
                "message": (
                    (
                        "Official destination page fetched through direct URL "
                        "fallback; source-backed attraction references extracted."
                        if used_direct_fallback else
                        "Official destination page fetched and source-backed "
                        "attraction references extracted."
                    )
                    if places else
                    "Destination page found, but no supported attraction "
                    "records were extracted. No attractions were fabricated."
                ),
            }

    except (httpx.HTTPError, ET.ParseError, ValueError) as exc:
        return [], {
            "provider": "incredible_india",
            "status": "error",
            "candidates_received": 0,
            "message": f"{type(exc).__name__}: {exc}",
        }




def _load_csv_places(destination: str, state: str | None) -> list[dict]:
    rows = find_verified_attractions(destination, state)
    places = []

    for row in rows:
        places.append({
            "name": row["attraction_name"],
            "locality": row["locality"],
            "locality_status": "csv_confirmed_match",
            "destination_locality_match": True,
            "state": row["state"],
            "country": "India",
            "category": row["category"],
            "feature_type": row["feature_type"],
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "map_ready": bool(row["map_ready"]),
            "description": row.get("description") or None,
            "sources": [{
                "provider": "csv_catalog",
                "url": row["source_url"],
                "record_id": row.get("record_id") or None,
            }],
            "verification_status": "csv_verified_record",
            "evidence_notes": [
                "Loaded from the local verified attraction CSV catalog.",
                "Public access and locality were marked confirmed in the catalog.",
            ],
            "raw_attributes": {
                "district": row.get("district"),
                "coordinate_status": row.get("coordinate_status"),
                "last_verified": row.get("last_verified"),
                "map_ready": row["map_ready"],
            },
        })

    return places


async def _csv_fallback_result(
    destination, state, diagnostics, limitations, administrative_area=None
):
    csv_places = _load_csv_places(destination, state)

    try:
        official_places, official_diagnostic = (
            await discover_incredible_india_places(destination, state)
        )
    except Exception as exc:
        official_places = []
        official_diagnostic = {
            "provider": "incredible_india",
            "status": "error",
            "candidates_received": 0,
            "message": f"{type(exc).__name__}: {exc}",
        }

    diagnostics.append(official_diagnostic)
    diagnostics.append({
        "provider": "csv_catalog",
        "status": "success" if csv_places else "empty",
        "candidates_received": len(csv_places),
        "message": "Local CSV catalog checked.",
    })

    places = _deduplicate(official_places + csv_places)
    fallback_limitations = list(limitations)
    if not places:
        fallback_limitations.append("No attractions were fabricated.")

    return {
        "requested_destination": destination,
        "resolved_destination": None,
        "state": state,
        "country": "India",
        "administrative_area": administrative_area,
        "places": places,
        "usable_places": [
            p for p in places if _is_usable_candidate(p)
        ],
        "nearby_places": [],
        "reference_places": [
            p for p in places
            if p.get("verification_status") in {
                "official_page_heritage_reference",
                "official_destination_card_locality_unverified",
            }
        ],
        "diagnostics": diagnostics,
        "limitations": fallback_limitations,
    }

async def discover_destination(destination: str, state: str | None = None,
                               radius_m: int = 10000) -> dict:
    destination = destination.strip()
    diagnostics: list[dict] = []
    administrative_area = None

    try:
        administrative_area = resolve_administrative_area(
            destination, state
        )
    except (OSError, ValueError) as exc:
        diagnostics.append({
            "provider": "india_lgd",
            "status": "error",
            "candidates_received": 0,
            "message": f"{type(exc).__name__}: {exc}",
        })

    if administrative_area and administrative_area.get("status") == "matched":
        if not state:
            state = administrative_area["state"]

    if administrative_area:
        diagnostics.append({
            "provider": "india_lgd",
            "status": administrative_area.get("status", "unknown"),
            "candidates_received": len(administrative_area.get("matches", [])) or 1,
            "message": "Administrative directory match; this does not verify attractions or coordinates.",
        })
    limitations = [
        "Provider records do not confirm public access, opening hours, or current operating status.",
        "Coverage depends on provider data and is not guaranteed to include every attraction.",
    ]
    api_key = _key()
    if not api_key:
        limitations.append("Live Geoapify discovery was unavailable.")

        # Official tourism references must still be collected when
        # Geoapify is not configured. These references remain separate
        # from visitor-eligible attractions until locality is verified.
        try:
            official_places, official_diagnostic = (
                await discover_incredible_india_places(destination, state)
            )
        except Exception as exc:
            official_places = []
            official_diagnostic = {
                "provider": "incredible_india",
                "status": "error",
                "candidates_received": 0,
                "message": f"{type(exc).__name__}: {exc}",
            }

        diagnostics.append(official_diagnostic)

        csv_places = _load_csv_places(destination, state)
        diagnostics.append({
            "provider": "csv_catalog",
            "status": "success" if csv_places else "empty",
            "candidates_received": len(csv_places),
            "message": "Local CSV catalog checked.",
        })

        places = _deduplicate(official_places + csv_places)

        usable_places = [
            place for place in places
            if _is_usable_candidate(place)
        ]
        reference_places = [
            place for place in places
            if place.get("verification_status") in {
                "official_page_heritage_reference",
                "official_destination_card_locality_unverified",
            }
        ]

        diagnostics.append({
            "provider": "geoapify_places",
            "status": "skipped",
            "candidates_received": 0,
            "message": "Geoapify API key is not configured.",
        })

        if not places:
            limitations.append("No attractions were fabricated.")

        return {
            "requested_destination": destination,
            "resolved_destination": None,
            "state": state,
            "country": "India",
            "administrative_area": administrative_area,
            "places": places,
            "usable_places": usable_places,
            "nearby_places": [],
            "reference_places": reference_places,
            "diagnostics": diagnostics,
            "limitations": limitations,
        }

    query = ", ".join(x for x in (destination, state, "India") if x)

    def normalise(value):
        return re.sub(r"[^a-z0-9]", "", (value or "").casefold())

    requested_name = normalise(destination)

    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
        last_error = None
        payload = None

        for attempt in range(3):
            try:
                response = await client.get(
                    f"{BASE_URL}/v1/geocode/search",
                    params={
                        "text": query,
                        "type": "city",
                        "format": "json",
                        "limit": 10,
                        "apiKey": api_key,
                    },
                )
                response.raise_for_status()
                payload = response.json()
                last_error = None
                break
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                if attempt < 2:
                    await asyncio.sleep(0.5 * (attempt + 1))

        if last_error is not None:
            return await _csv_fallback_result(
                destination, state,
                diagnostics=diagnostics + [{
                    "provider": "geoapify_geocoder",
                    "status": "error",
                    "candidates_received": 0,
                    "message": f"{type(last_error).__name__}: {last_error}",
                }],
                limitations=limitations + [
                    "Live geocoding failed; CSV results are provided where available."
                ],
                administrative_area=administrative_area,
            )


        candidates = payload.get("results", []) if isinstance(payload, dict) else []
        matching = []

        for item in candidates:
            country = normalise(item.get("country"))
            if country != "india":
                continue

            candidate_state = _clean(item.get("state"))
            if state and normalise(candidate_state) != normalise(state):
                continue

            # Require an exact settlement-name match, not a project, hospital,
            # college, district, or taluk that merely mentions the destination.
            locality_names = [
                item.get("city"),
                item.get("town"),
                item.get("village"),
                item.get("municipality"),
                item.get("name"),
            ]
            if not any(normalise(value) == requested_name for value in locality_names):
                continue

            try:
                candidate_lat = float(item["lat"])
                candidate_lon = float(item["lon"])
            except (KeyError, TypeError, ValueError):
                continue

            if not (-90 <= candidate_lat <= 90 and -180 <= candidate_lon <= 180):
                continue

            matching.append({
                "latitude": candidate_lat,
                "longitude": candidate_lon,
                "label": _clean(item.get("formatted")) or destination,
                "state": candidate_state or state,
                "country": _clean(item.get("country")) or "India",
            })

        resolved = matching[0] if matching else None

        if not resolved:
            return await _csv_fallback_result(
                destination, state,
                diagnostics=diagnostics + [{
                    "provider": "geoapify_geocoder",
                    "status": "empty",
                    "candidates_received": len(candidates),
                    "message": "No exact settlement match found.",
                }],
                limitations=limitations + [
                    "Live destination resolution failed; CSV results are provided where available."
                ],
                administrative_area=administrative_area,
            )


        diagnostics.append({
            "provider": "geoapify_geocoder",
            "status": "success",
            "candidates_received": len(candidates),
            "message": "Destination resolved using an exact Indian city/locality name and state match.",
        })

        lat, lon = resolved["latitude"], resolved["longitude"]
        radius = max(1000, min(int(radius_m), 50000))
        features = []

        for category_filter in CATEGORIES:
            try:
                response = await client.get(
                    f"{BASE_URL}/v2/places",
                    params={
                        "categories": category_filter,
                        "filter": f"circle:{lon},{lat},{radius}",
                        "bias": f"proximity:{lon},{lat}",
                        "limit": 100,
                        "lang": "en",
                        "apiKey": api_key,
                    },
                )
                response.raise_for_status()
                category_payload = response.json()
                category_features = (
                    category_payload.get("features", [])
                    if isinstance(category_payload, dict) else []
                )
                features.extend(category_features)

                diagnostics.append({
                    "provider": "geoapify_places",
                    "category": category_filter,
                    "status": "success" if category_features else "empty",
                    "candidates_received": len(category_features),
                    "message": None if category_features else
                        "No records returned for this category.",
                })

            except (httpx.HTTPError, ValueError) as exc:
                diagnostics.append({
                    "provider": "geoapify_places",
                    "category": category_filter,
                    "status": "error",
                    "candidates_received": 0,
                    "message": f"{type(exc).__name__}: {exc}",
                })

    places = []
    for feature in features:
        props = feature.get("properties") or {}
        name = _clean(props.get("name"))
        if not name:
            continue
        try:
            place_lat = float(props["lat"]) if props.get("lat") is not None else None
            place_lon = float(props["lon"]) if props.get("lon") is not None else None
        except (TypeError, ValueError):
            place_lat = place_lon = None
        if place_lat is not None and not (-90 <= place_lat <= 90):
            place_lat = None
        if place_lon is not None and not (-180 <= place_lon <= 180):
            place_lon = None
        datasource = props.get("datasource") or {}
        raw = datasource.get("raw") or {}
        categories = props.get("categories") or []
        category_text = " ".join(str(item).lower() for item in categories)

        feature_type = _classify_feature(raw)

        locality = (
            _clean(props.get("city"))
            or _clean(props.get("town"))
            or _clean(props.get("village"))
            or _clean(props.get("suburb"))
        )

        if not locality:
            continue

        if "natural.water" in category_text:
            continue

        places.append({
            "name": name,
            "locality": locality,
            "locality_status": (
                "provider_reported_match"
                if _same_locality(locality, destination)
                else "provider_reported_nearby"
            ),
            "destination_locality_match": _same_locality(
                locality, destination
            ),
            "state": _clean(props.get("state")) or resolved["state"],
            "country": _clean(props.get("country")) or "India",
            "category": categories[-1] if categories else "unknown",
            "feature_type": feature_type,
            "latitude": place_lat,
            "longitude": place_lon,
            "map_ready": (
                place_lat is not None and place_lon is not None
            ),
            "description": None,
            "sources": [{
                "provider": "geoapify",
                "url": _clean(raw.get("website")) or _clean(props.get("website")),
                "record_id": _clean(props.get("place_id")),
            }],
            "verification_status": "provider_record",
            "evidence_notes": [
                "Provider record only; access and opening hours are not verified."
            ],
            "raw_attributes": {
                "formatted": props.get("formatted"),
                "categories": categories,
                "distance_m": props.get("distance"),
                "datasource": datasource,
                "provider_feature_id": feature.get("id"),
                "provider_name": props.get("name"),
                "address_line1": props.get("address_line1"),
                "address_line2": props.get("address_line2"),
                "place_id": props.get("place_id"),
                "website": (
                    _clean(raw.get("website"))
                    or _clean(props.get("website"))
                ),
                "osm_tags": {
                    key: value
                    for key, value in raw.items()
                    if key not in {
                        "lat", "lon", "osm_id", "osm_type",
                        "name", "name:kn", "layer"
                    }
                },
                "osm_id": raw.get("osm_id"),
                "osm_type": raw.get("osm_type"),
                "osm_historic": raw.get("historic"),
                "osm_building": raw.get("building"),
                "osm_tourism": raw.get("tourism"),
                "osm_amenity": raw.get("amenity"),
                "osm_religion": raw.get("religion"),
            },
        })
    # Apply the user-confirmed correction for Ramteertha Temple.
    if normalise(destination) == "jamkhandi":
        for place in places:
            name_key = re.sub(
                r"[^a-z0-9]", "", place.get("name", "").casefold()
            )
            is_geoapify = any(
                item.get("provider") == "geoapify"
                for item in place.get("sources", [])
            )

            if name_key == "ramatirthapalace" and is_geoapify:
                place["raw_attributes"] = place.get("raw_attributes") or {}
                place["raw_attributes"]["source_reported_name"] = place["name"]
                place["raw_attributes"]["source_reported_locality"] = place.get("locality")
                place["raw_attributes"]["user_correction"] = (
                    "Name and locality corrected based on user confirmation."
                )
                place["name"] = "Ramteertha Temple"
                place["locality"] = destination
                place["locality_status"] = "user_confirmed_match"
                place["destination_locality_match"] = True
                place["category"] = "religious_heritage"
                place["raw_attributes"]["source_reported_coordinates"] = {
                    "latitude": place.get("latitude"),
                    "longitude": place.get("longitude"),
                }
                place["latitude"] = None
                place["longitude"] = None
                place["feature_type"] = "user_confirmed_religious_site"
                place["description"] = (
                    "Ramteertha Temple, identified by user confirmation "
                    "as being in Jamkhandi. Original provider tags and "
                    "coordinates are retained for traceability."
                )
                place.setdefault("evidence_notes", []).append(
                    "Name and locality corrected following user confirmation; "
                    "original provider-reported values are retained in raw_attributes."
                )

    geoapify_candidates_received = len(places)

    try:
        official_places, official_diagnostic = (
            await discover_incredible_india_places(destination, state)
        )
    except Exception as exc:
        official_places = []
        official_diagnostic = {
            "provider": "incredible_india",
            "status": "error",
            "candidates_received": 0,
            "message": f"{type(exc).__name__}: {exc}",
        }
    diagnostics.append(official_diagnostic)

    # Merge official evidence into matching provider records instead of
    # creating duplicate palace/attraction entries.
    for official in official_places:
        official_name = re.sub(
            r"[^a-z0-9]", "", official["name"].casefold()
        )

        matched = next(
            (
                existing for existing in places
                if (
                    _same_locality(
                        existing.get("locality"),
                        official.get("locality"),
                    )
                    and len(
                        re.sub(r"[^a-z0-9]", "", existing["name"].casefold())
                    ) > 8
                    and (
                        re.sub(r"[^a-z0-9]", "", existing["name"].casefold())
                        in official_name
                        or official_name
                        in re.sub(r"[^a-z0-9]", "", existing["name"].casefold())
                    )
                )
            ),
            None,
        )

        if matched:
            matched.setdefault("sources", []).extend(official["sources"])
            matched.setdefault("evidence_notes", []).extend(
                official["evidence_notes"]
            )
            # A matching name joins source evidence only. It does not
            # independently verify the attraction's exact locality.
            matched.setdefault("evidence_notes", []).append(
                "An official destination-page reference has a matching name; "
                "this does not independently verify the provider-reported locality."
            )
            matched["description"] = official["description"]
            matched.setdefault("raw_attributes", {})[
                "official_image_url"
            ] = official["raw_attributes"].get("image_url")
        else:
            places.append(official)

    csv_places = _load_csv_places(destination, resolved["state"])
    places.extend(csv_places)

    diagnostics.append({
        "provider": "csv_catalog",
        "status": "success" if csv_places else "empty",
        "candidates_received": len(csv_places),
        "message": "Local CSV catalog checked.",
    })

    places = _deduplicate(places)

    # Keep the complete collection for backwards compatibility. These
    # additional collections make locality evidence explicit for consumers.
    usable_places = [
        place for place in places
        if _is_usable_candidate(place)
    ]
    nearby_places = [
        place for place in places
        if _is_usable_nearby_candidate(place)
    ]
    reference_places = [
        place for place in places
        if place.get("verification_status") in {
            "official_page_heritage_reference",
            "official_destination_card_locality_unverified",
        }
    ]

    diagnostics.append({
        "provider": "geoapify_places",
        "status": (
            "success" if geoapify_candidates_received else "empty"
        ),
        "candidates_received": geoapify_candidates_received,
        "message": (
            None if geoapify_candidates_received
            else "No usable named place records were returned by Geoapify."
        ),
    })
    if not places:
        limitations.append("No usable attraction records were returned by the configured provider.")
    return {"requested_destination": destination, "resolved_destination": resolved["label"],
            "state": resolved["state"], "country": resolved["country"],
            "administrative_area": administrative_area,
            "places": places,
            "usable_places": usable_places,
            "nearby_places": nearby_places,
            "reference_places": reference_places,
            "diagnostics": diagnostics,
            "limitations": limitations}
