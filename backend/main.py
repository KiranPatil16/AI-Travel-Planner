
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

from datetime import date, datetime, timedelta, timezone
from typing import List, Optional
import json
import math
import os
import re
import sqlite3
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import time
import asyncio

import httpx

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from auth import (
    LoginRequest,
    RegisterRequest,
    create_access_token,
    get_current_user,
    initialize_auth_database,
    login_account,
    register_account,
    require_jwt_secret,
)


# ============================================================
# 1. FASTAPI APPLICATION
# ============================================================

APP_VERSION = "2.7.3"

app = FastAPI(
    title="VoyageAI - AI Travel Planner",
    description=(
        "Generate personalized travel itineraries using "
        "curated destinations, interest-based recommendations, and illustrative budget estimates."
    ),
    version=APP_VERSION,
)

# Configure frontend origins through VOYAGEAI_CORS_ORIGINS.
# Defaults are for local development only.
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "VOYAGEAI_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://172.31.99.64:5173,http://172.31.99.64:5174,http://172.31.99.64:5175",
    ).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)




# ------------------------------------------------------------
# REQUEST BODY SIZE LIMIT
# ------------------------------------------------------------

MAX_REQUEST_BODY_BYTES = 1 * 1024 * 1024  # 1 MB


class RequestBodyLimitMiddleware:
    """Reject oversized request bodies while receiving them."""

    def __init__(self, app, max_bytes=MAX_REQUEST_BODY_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"content-length":
                try:
                    content_length = int(value)
                except ValueError:
                    await self._reject(
                        scope, receive, send, 400,
                        "Invalid Content-Length header.",
                    )
                    return
                break

        if content_length is not None:
            if content_length < 0:
                await self._reject(
                    scope, receive, send, 400,
                    "Invalid Content-Length header.",
                )
                return

            if content_length > self.max_bytes:
                await self._reject(
                    scope, receive, send, 413,
                    "Request body exceeds the 1 MB limit.",
                )
                return

        received = 0
        rejected = False

        async def limited_receive():
            nonlocal received, rejected
            message = await receive()

            if message["type"] == "http.request":
                received += len(message.get("body", b""))

                if received > self.max_bytes:
                    rejected = True
                    raise RequestBodyTooLarge()

            return message

        try:
            await self.app(scope, limited_receive, send)
        except RequestBodyTooLarge:
            if not rejected:
                raise

            # The response may already have started if an endpoint
            # streamed a response before consuming the entire body.
            # In that unusual case, the connection cannot be replaced
            # with a new HTTP response.
            await self._reject(
                scope, receive, send, 413,
                "Request body exceeds the 1 MB limit.",
            )


    async def _reject(self, scope, receive, send, status, detail):
        import json

        body = json.dumps({"detail": detail}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({
            "type": "http.response.body",
            "body": body,
        })


class RequestBodyTooLarge(Exception):
    pass


app.add_middleware(RequestBodyLimitMiddleware)


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(request, exc):
    errors = []
    for error in exc.errors():
        location = error.get("loc", [])
        field_name = ".".join(
            str(part) for part in location if part != "body"
        )
        errors.append({
            "field": field_name or "request",
            "message": error.get("msg", "Please check this value."),
        })
    return JSONResponse(
        status_code=422,
        content={
            "detail": "Please check your trip details and try again.",
            "errors": errors,
        },
    )


# ============================================================
# 2. REQUEST VALIDATION
# ============================================================

class TripRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    destination: str = Field(..., min_length=2, max_length=100)
    start_date: date
    days: int = Field(..., ge=1, le=14)
    budget: float = Field(..., gt=0, le=100_000_000, allow_inf_nan=False)
    travelers: int = Field(default=1, ge=1, le=100)
    interests: List[str] = Field(default_factory=list, max_length=15)

    @field_validator("destination")
    @classmethod
    def validate_destination(cls, value):
        value = value.strip()
        if len(value) < 2:
            raise ValueError("Destination must contain at least 2 characters.")
        return value

    @field_validator("start_date")
    @classmethod
    def validate_start_date(cls, value):
        if value < date.today():
            raise ValueError(
                "Start date cannot be in the past. Choose today or a future date."
            )
        return value

    @field_validator("days", "travelers")
    @classmethod
    def validate_integer_fields(cls, value):
        if isinstance(value, bool):
            raise ValueError("Enter a valid whole number.")
        return value

    @field_validator("budget")
    @classmethod
    def validate_budget(cls, value):
        if not math.isfinite(value) or value <= 0:
            raise ValueError("Budget must be greater than zero.")
        return round(value, 2)

    @field_validator("interests")
    @classmethod
    def clean_interests(cls, values):
        for value in values:
            if not isinstance(value, str):
                raise ValueError("Each interest must be text.")
            if len(value) > 60:
                raise ValueError("Each interest must be 60 characters or fewer.")

        cleaned = []
        seen = set()
        for value in values:
            if not isinstance(value, str):
                continue
            interest = value.strip()
            if not interest:
                continue
            key = normalize_text(interest)
            if key not in seen:
                cleaned.append(interest)
                seen.add(key)
        if len(cleaned) > 15:
            raise ValueError("Choose no more than 15 interests.")
        return cleaned


# ============================================================
# 3. CURATED DESTINATION DATABASE
#
# Each activity contains:
# title and category.
#
# Activities are grouped by general region to make daily
# itineraries more geographically consistent.
# ============================================================

DESTINATIONS = {
    "goa": {
        "name": "Goa",
        "regions": {
            "North Goa": [
                ("Fort Aguada", "History"),
                ("Baga Beach", "Beaches"),
                ("Calangute Beach", "Beaches"),
                ("Anjuna Flea Market", "Shopping"),
                ("Chapora Fort", "History"),
                ("Vagator Beach", "Beaches"),
                ("Candolim Beach", "Beaches"),
            ],
            "Panaji and Old Goa": [
                ("Fontainhas Latin Quarter", "Culture"),
                ("Basilica of Bom Jesus", "History"),
                ("Se Cathedral", "History"),
                ("Dona Paula Viewpoint", "Nature"),
                ("Miramar Beach", "Beaches"),
                ("Panaji Market", "Shopping"),
                ("Goan Cuisine and Bakeries in Fontainhas", "Food"),
                ("Mandovi Riverfront", "Nature"),
            ],
            "South Goa": [
                ("Palolem Beach", "Beaches"),
                ("Colva Beach", "Beaches"),
                ("Agonda Beach", "Beaches"),
                ("Cabo de Rama Fort", "History"),
                ("Benaulim Beach", "Beaches"),
                ("Butterfly Beach Area", "Nature"),
                ("Margao Market", "Shopping"),
            ],
            "Goa Nature": [
                ("Dudhsagar Falls Area", "Nature"),
                ("Spice Plantation Tour", "Nature"),
                ("Goa Wildlife Sanctuary Area", "Nature"),
            ],
        },
    },

    "bengaluru": {
        "name": "Bengaluru",
        "regions": {
            "Central Bengaluru": [
                ("Cubbon Park", "Nature"),
                ("Vidhana Soudha Viewpoint", "History"),
                ("Visvesvaraya Museum", "Culture"),
                ("Church Street", "Shopping"),
                ("Commercial Street", "Shopping"),
                ("Local South Indian Restaurant", "Food"),
            ],
            "Palace and Gardens": [
                ("Bengaluru Palace", "History"),
                ("Lalbagh Botanical Garden", "Nature"),
                ("ISKCON Temple", "Culture"),
                ("National Gallery of Modern Art", "Culture"),
            ],
            "East Bengaluru": [
                ("HAL Heritage Centre Area", "History"),
                ("Indiranagar Cafes", "Food"),
                ("Local Food Market", "Food"),
                ("Local Shopping District", "Shopping"),
            ],
            "Outskirts": [
                ("Nandi Hills", "Nature"),
                ("Bannerghatta Nature Area", "Nature"),
                ("Local Handicraft Market", "Shopping"),
                ("Traditional Karnataka Restaurant", "Food"),
            ],
        },
    },

    "mysuru": {
        "name": "Mysuru",
        "regions": {
            "City Centre": [
                ("Mysuru Palace", "History"),
                ("Devaraja Market", "Shopping"),
                ("St. Philomena's Church", "History"),
                ("Local Mysuru Restaurant", "Food"),
            ],
            "Gardens and Hills": [
                ("Chamundi Hills", "Nature"),
                ("Brindavan Gardens", "Nature"),
                ("Karanji Lake", "Nature"),
                ("Mysuru Zoo", "Nature"),
            ],
            "Culture and Crafts": [
                ("Jaganmohan Palace Art Gallery", "Culture"),
                ("Rail Museum", "History"),
                ("Sandalwood Shopping Area", "Shopping"),
                ("Traditional Mysuru Food Stop", "Food"),
            ],
        },
    },

    "jaipur": {
        "name": "Jaipur",
        "regions": {
            "Old City": [
                ("Hawa Mahal", "History"),
                ("City Palace", "History"),
                ("Jantar Mantar", "History"),
                ("Johari Bazaar", "Shopping"),
                ("Traditional Rajasthani Restaurant", "Food"),
                ("Govind Dev Ji Temple", "Culture"),
                ("Bapu Bazaar", "Shopping"),
                ("Tripolia Bazaar", "Shopping"),
                ("Jaipur Wax Museum", "Culture"),
                ("Maharaja Sawai Man Singh II Museum", "Culture"),
            ],
            "Forts and Hills": [
                ("Amber Fort", "History"),
                ("Jaigarh Fort", "History"),
                ("Nahargarh Fort", "History"),
                ("Jal Mahal Viewpoint", "Nature"),
                ("Galtaji Temple", "Culture"),
                ("Kanak Vrindavan Garden", "Nature"),
                ("Gaitore Ki Chhatriyan", "History"),
                ("Nahargarh Biological Park", "Nature"),
                ("Panna Meena ka Kund", "History"),
            ],
            "Gardens and Museums": [
                ("Albert Hall Museum", "Culture"),
                ("Sisodia Rani Garden", "Nature"),
                ("Birla Mandir", "Culture"),
                ("Local Handicraft Market", "Shopping"),
                ("Central Park Jaipur", "Nature"),
                ("Jawahar Circle Garden", "Nature"),
                ("Anokhi Museum of Hand Printing", "Culture"),
                ("Patrika Gate", "Culture"),
                ("Ram Niwas Garden", "Nature"),
                ("Jaipur Sculpture Park", "Culture"),
                ("Maharaniyon Ki Chhatriyan", "History"),
            ],
        },
    },

    "delhi": {
        "name": "Delhi",
        "regions": {
            "Old Delhi": [
                ("Red Fort", "History"),
                ("Jama Masjid", "History"),
                ("Chandni Chowk", "Shopping"),
                ("Old Delhi Food Walk", "Food"),
                ("Raj Ghat", "History"),
            ],
            "Central Delhi": [
                ("India Gate", "History"),
                ("Rashtrapati Bhavan Exterior", "History"),
                ("National Museum", "Culture"),
                ("Connaught Place", "Shopping"),
                ("Local Delhi Restaurant", "Food"),
            ],
            "South Delhi": [
                ("Qutub Minar", "History"),
                ("Humayun's Tomb", "History"),
                ("Lotus Temple", "Culture"),
                ("Lodhi Garden", "Nature"),
                ("Hauz Khas Area", "Culture"),
            ],
        },
    },

    "mumbai": {
        "name": "Mumbai",
        "regions": {
            "South Mumbai": [
                ("Gateway of India", "History"),
                ("Chhatrapati Shivaji Maharaj Terminus", "History"),
                ("Marine Drive", "Nature"),
                ("Colaba Causeway", "Shopping"),
                ("Local Mumbai Restaurant", "Food"),
            ],
            "Museums and Culture": [
                (
                    "Chhatrapati Shivaji Maharaj Vastu Sangrahalaya",
                    "Culture",
                ),
                ("Kala Ghoda Art District", "Culture"),
                ("Crawford Market", "Shopping"),
                ("Girgaon Chowpatty", "Beaches"),
            ],
            "Western Mumbai": [
                ("Bandra Bandstand", "Nature"),
                ("Juhu Beach", "Beaches"),
                ("Bandra Street Art Area", "Culture"),
                ("Mumbai Street Food Stop", "Food"),
            ],
        },
    },

    "agra": {
        "name": "Agra",
        "regions": {
            "Taj Mahal Area": [
                ("Taj Mahal", "History"),
                ("Mehtab Bagh", "Nature"),
                ("Local Mughlai Restaurant", "Food"),
                ("Marble Handicraft Market", "Shopping"),
            ],
            "Agra Fort Area": [
                ("Agra Fort", "History"),
                ("Jama Masjid Agra", "History"),
                ("Kinari Bazaar", "Shopping"),
                ("Traditional Agra Food Stop", "Food"),
            ],
            "Other Attractions": [
                ("Akbar's Tomb", "History"),
                ("Itimad-ud-Daulah's Tomb", "History"),
                ("Sadar Bazaar", "Shopping"),
                ("Local Cultural Experience", "Culture"),
            ],
        },
    },

    "hyderabad": {
        "name": "Hyderabad",
        "regions": {
            "Old Hyderabad": [
                ("Charminar", "History"),
                ("Laad Bazaar", "Shopping"),
                ("Mecca Masjid", "History"),
                ("Hyderabadi Biryani Restaurant", "Food"),
                ("Chowmahalla Palace", "History"),
            ],
            "Hussain Sagar Area": [
                ("Hussain Sagar Lake", "Nature"),
                ("Birla Mandir", "Culture"),
                ("Lumbini Park", "Nature"),
                ("Necklace Road", "Nature"),
            ],
            "Museums and Forts": [
                ("Golconda Fort", "History"),
                ("Salar Jung Museum", "Culture"),
                ("Qutb Shahi Tombs", "History"),
                ("Shilparamam", "Culture"),
            ],
        },
    },

    "chennai": {
        "name": "Chennai",
        "regions": {
            "Coastal Chennai": [
                ("Marina Beach", "Beaches"),
                ("Santhome Basilica", "History"),
                ("Elliot's Beach", "Beaches"),
                ("Local South Indian Restaurant", "Food"),
            ],
            "Heritage Chennai": [
                ("Fort St. George", "History"),
                ("Government Museum Chennai", "Culture"),
                ("Kapaleeshwarar Temple", "Culture"),
                ("Mylapore Market", "Shopping"),
            ],
            "Arts and Nature": [
                ("DakshinaChitra", "Culture"),
                ("Guindy National Park Area", "Nature"),
                ("Kalakshetra Foundation", "Culture"),
                ("Traditional Tamil Food Stop", "Food"),
            ],
        },
    },

    "kochi": {
        "name": "Kochi",
        "regions": {
            "Fort Kochi": [
                ("Chinese Fishing Nets", "Culture"),
                ("Fort Kochi Beach", "Beaches"),
                ("St. Francis Church", "History"),
                ("Princess Street", "Shopping"),
                ("Kerala Seafood Restaurant", "Food"),
            ],
            "Mattancherry": [
                ("Mattancherry Palace", "History"),
                ("Paradesi Synagogue Area", "History"),
                ("Jew Town", "Shopping"),
                ("Local Spice Market", "Shopping"),
            ],
            "Kochi Nature and Culture": [
                ("Marine Drive", "Nature"),
                ("Kerala Folklore Museum", "Culture"),
                ("Kerala Cultural Performance", "Culture"),
                ("Traditional Kerala Food Stop", "Food"),
            ],
        },
    },

    "varanasi": {
        "name": "Varanasi",
        "regions": {
            "Ghats and Old City": [
                ("Dashashwamedh Ghat", "Culture"),
                ("Assi Ghat", "Culture"),
                ("Old City Walking Tour", "Culture"),
                ("Banarasi Street Food Stop", "Food"),
                ("Local Silk Market", "Shopping"),
            ],
            "Temples and Heritage": [
                ("Kashi Vishwanath Temple Area", "Culture"),
                ("Sankat Mochan Temple", "Culture"),
                ("Bharat Mata Temple", "History"),
                ("Ramnagar Fort", "History"),
            ],
            "Sarnath Area": [
                ("Sarnath Archaeological Site", "History"),
                ("Sarnath Museum", "Culture"),
                ("Dhamek Stupa", "History"),
                ("Local Vegetarian Restaurant", "Food"),
            ],
        },
    },
}


# ============================================================
# 4. DESTINATION ALIASES
# ============================================================

ALIASES = {
    "bangalore": "bengaluru",
    "mysore": "mysuru",
    "cochin": "kochi",
    "banaras": "varanasi",
    "kashi": "varanasi",
    "new delhi": "delhi",
}


# ============================================================
# 5. SCHEDULING SETTINGS
# ============================================================

TIME_SLOTS = [
    "09:00 AM",
    "11:30 AM",
    "02:00 PM",
    "04:30 PM",
]

CATEGORY_ALIASES = {
    "beach": "beaches",
    "beaches": "beaches",
    "food": "food",
    "food and dining": "food",
    "nature": "nature",
    "adventure": "nature",
    "history": "history",
    "historical places": "history",
    "culture": "culture",
    "shopping": "shopping",
    "temples": "culture",
    "relaxation": "nature",
    "sightseeing": "history",
}


# ============================================================
# 6. DESTINATION LOOKUP
# ============================================================

def normalize_text(value: str) -> str:
    return " ".join(value.lower().strip().split())

def normalize_attraction_name(value: str) -> str:
    """Normalize attraction names for conservative duplicate detection."""
    import re
    import unicodedata

    normalized = unicodedata.normalize("NFKD", str(value or ""))
    normalized = "".join(
        char for char in normalized
        if not unicodedata.combining(char)
    )
    normalized = normalized.casefold()

    # Treat punctuation and repeated whitespace consistently.
    normalized = re.sub(r"[^\w\s]", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()

    # Remove only common descriptive prefixes, not meaningful place names.
    prefixes = (
        "the ",
        "shri ",
        "sri ",
    )
    for prefix in prefixes:
        if normalized.startswith(prefix):
            normalized = normalized[len(prefix):].strip()
            break

    return normalized


def same_attraction_identity(first, second, title_key_func=None):
    """Match duplicate attractions without merging verified different localities."""
    title_key = title_key_func or normalize_attraction_name

    if title_key(first.get("title", "")) != title_key(second.get("title", "")):
        return False

    def trusted_locality(activity):
        status = activity.get("locality_status")
        if status not in {
            "destination_locality_verified",
            "nearby_locality_verified",
        }:
            return ""

        locality = activity.get("provider_locality")
        if not locality and status == "destination_locality_verified":
            locality = activity.get("region")

        return normalize_text(str(locality or ""))

    first_locality = trusted_locality(first)
    second_locality = trusted_locality(second)

    # Different locality identities are distinct only when both are verified.
    if first_locality and second_locality:
        return first_locality == second_locality

    # Retain conservative legacy merging when locality evidence is incomplete.
    return True


def is_plausible_attraction_title(title: str) -> bool:
    """Reject obvious article titles and schemes, preserving named places."""
    import re

    title = " ".join(str(title or "").split()).strip()
    if not title:
        return False

    key = normalize_attraction_name(title)

    rejected_exact = {
        "hindu temple architecture",
        "indian temple architecture",
        "heritage city development and augmentation yojana",
        "temple tank",
        "stepwell",
        "historic temple",
        "ancient temple",
        "heritage site",
    }
    if key in rejected_exact:
        return False

    rejected_patterns = (
        r"^(list of|history of|architecture of|tourism in)\b",
        r"^(places to visit|things to do|travel guide|tourist attractions)\b",
        r"^(explore|discover)\s+.+\b(the ancient city|travel guide|tourism)\b",
        r"\b(development and augmentation yojana|government scheme|development scheme)\b",
    )
    if any(re.search(pattern, key) for pattern in rejected_patterns):
        return False

    if (
        re.search(r"\b(karnataka tourism|tourism department)\b", key)
        and len(key.split()) >= 5
    ):
        return False

    return True


def get_destination_key(destination: str) -> Optional[str]:
    """Match a curated destination from either a city or city/state/country."""
    normalized = normalize_text(destination)
    canonical_name = ALIASES.get(normalized, normalized)
    if canonical_name in DESTINATIONS:
        return canonical_name

    # Common user input includes qualifiers, e.g. "Bengaluru, Karnataka, India".
    # Match the first component only when it is an exact known destination/alias.
    city_part = normalize_text(normalized.split(",", 1)[0])
    canonical_city = ALIASES.get(city_part, city_part)
    if canonical_city in DESTINATIONS:
        return canonical_city

    return None


def find_destination(destination: str) -> Optional[dict]:
    key = get_destination_key(destination)

    if key is None:
        return None

    return DESTINATIONS[key]


# ============================================================
# 7. INTEREST NORMALIZATION
# ============================================================

def normalize_interest(interest: str) -> str:
    normalized = normalize_text(interest)

    return CATEGORY_ALIASES.get(normalized, normalized)


def activity_matches_interests(
    activity_category: str,
    interests: List[str],
) -> bool:
    if not interests:
        return True

    category = normalize_interest(activity_category)

    normalized_interests = [
        normalize_interest(interest)
        for interest in interests
    ]

    return category in normalized_interests


def is_activity_eligible_for_interests(
    activity: dict,
    interests: List[str],
) -> bool:
    """Apply shared verification and interest rules to scheduling decisions."""
    status = str(activity.get("verification_status") or "").casefold()
    heritage_status = str(activity.get("heritage_relevance") or "").casefold()
    if (
        any(marker in status for marker in ("needs_review", "needs review"))
        or "needs_review" in heritage_status
        or "needs review" in heritage_status
    ):
        return False
    if not is_plausible_attraction_title(activity.get("title", "")):
        return False

    preferred_categories = list(dict.fromkeys(
        normalize_interest(interest) for interest in (interests or [])
    ))
    category = normalize_interest(activity.get("category", ""))

    # When interests are explicitly selected, do not schedule unrelated categories.
    if preferred_categories and category not in preferred_categories:
        return False

    heritage_focused = (
        bool(preferred_categories)
        and set(preferred_categories).issubset({"history", "culture"})
    )
    if heritage_focused:
        if category not in {"history", "culture"}:
            return False

        relevance = str(activity.get("heritage_relevance") or "").casefold()
        if (
            relevance == "heritage_or_cultural_map_category"
            or status.startswith("mapped_place_")
        ):
            return False

    return True


# ============================================================
# 8. FLATTEN THE DESTINATION DATABASE
# ============================================================

def curated_source_metadata(title: str, region: str, destination_name: str) -> dict:
    """Return only source links that support the named Goa attraction; never imply access verification."""
    if normalize_text(destination_name) != "goa":
        return {}

    key = normalize_text(title)
    government_of_goa_miramar = "https://www.goa.gov.in/places/miramar-beach/"
    incredible_india_goa = "https://www.incredibleindia.gov.in/en/goa/goa/exploring-the-beauty-of-the-pristine-coastline"
    government_tourism_directory = "https://tourism.gov.in/sites/default/files/2020-04/03%20goa.pdf"

    records = {
        "baga beach": {
            "source_url": "https://www.goa.gov.in/places/baga-beach/",
            "source_name": "Government of Goa",
            "verification_status": "government_source_supports_place_identity_and_general_description_access_not_verified",
        },
        "calangute beach": {
            "source_url": "https://www.goa.gov.in/places/calangute-beach/",
            "source_name": "Government of Goa",
            "verification_status": "government_source_supports_place_identity_and_general_description_access_not_verified",
        },
        "candolim beach": {
            "source_url": "https://www.goa.gov.in/places/candolim-beach/",
            "source_name": "Government of Goa",
            "verification_status": "government_source_supports_place_identity_and_general_description_current_access_not_verified",
        },
        "basilica of bom jesus": {
            "source_url": "https://www.goa.gov.in/places/basilica-church-for-churches/",
            "source_name": "Government of Goa",
            "verification_status": "government_source_supports_place_identity_and_historical_description_current_access_not_verified",
        },
        "se cathedral": {
            "source_url": "https://www.goa.gov.in/places/se-cathedral-churche/",
            "source_name": "Government of Goa",
            "verification_status": "government_source_supports_place_identity_and_historical_description_current_access_not_verified",
        },
        "goan cuisine and bakeries in fontainhas": {
            "source_url": "https://www.incredibleindia.gov.in/en/goa",
            "source_name": "Incredible India, Ministry of Tourism",
            "verification_status": "official_tourism_source_supports_fontainhas_taverns_bakeries_and_local_cuisine_area_experience_exact_businesses_and_coordinates_not_verified",
        },
        "chapora fort": {
            "source_url": "https://www.incredibleindia.gov.in/en/goa/goa",
            "source_name": "Incredible India, Ministry of Tourism",
            "verification_status": "official_tourism_source_supports_place_identity_and_historical_description_current_access_not_verified",
        },
        "vagator beach": {
            "source_url": "https://www.goa.gov.in/places/vagator-beach/",
            "source_name": "Government of Goa",
            "verification_status": "government_source_supports_place_identity_and_general_description_current_access_not_verified",
        },
        "anjuna flea market": {
            "opening_days": ["Wednesday"],
            "schedule_note": "Weekly flea market; scheduled only on Wednesdays.",
            "source_url": "https://www.incredibleindia.gov.in/en/goa/goa/anjuna-beach",
            "source_name": "Incredible India, Ministry of Tourism",
            "verification_status": "official_tourism_source_supports_market_identity_and_reports_wednesday_operation_schedule_must_be_checked_against_trip_date",
        },
        "cabo de rama fort": {
            "source_url": government_tourism_directory,
            "source_name": "Ministry of Tourism, Government of India — Goa tourism directory",
            "verification_status": "government_tourism_directory_supports_place_identity_current_access_and_opening_hours_not_verified",
        },
        "fontainhas latin quarter": {
            "source_url": "https://www.incredibleindia.gov.in/en/goa/goa",
            "source_name": "Incredible India, Ministry of Tourism",
            "verification_status": "official_tourism_source_supports_fontainhas_area_identity_exact_walk_route_and_access_not_verified",
        },
        "margao market": {
            "source_url": "https://goatourism.gov.in/wp-content/uploads/2018/12/Goa-Tourist-Directory-2019.pdf",
            "source_name": "Goa Tourism Department — Tourist Directory",
            "verification_status": "official_tourism_directory_lists_market_places_in_goa_specific_market_details_and_current_hours_not_verified",
        },
        "panaji market": {
            "source_url": "https://goatourism.gov.in/wp-content/uploads/2018/12/Goa-Tourist-Directory-2019.pdf",
            "source_name": "Goa Tourism Department — Tourist Directory",
            "verification_status": "official_tourism_directory_lists_market_places_in_goa_specific_market_details_and_current_hours_not_verified",
        },
        "miramar beach": {
            "source_url": government_of_goa_miramar,
            "source_name": "Government of Goa",
            "verification_status": "government_source_supports_place_identity_access_not_verified",
        },
        "mandovi riverfront": {
            "source_url": "https://imaginepanaji.com/IPSCDL2022/index",
            "source_name": "Imagine Panaji Smart City Development Limited",
            "verification_status": "official_smart_city_page_lists_mandovi_promenade_exact_stop_coordinates_and_access_not_verified",
        },
        "dona paula viewpoint": {
            "source_url": incredible_india_goa,
            "source_name": "Incredible India, Ministry of Tourism",
            "verification_status": "official_tourism_source_supports_dona_paula_area_exact_viewpoint_and_access_not_verified",
        },
        "butterfly beach area": {
            "source_url": incredible_india_goa,
            "source_name": "Incredible India, Ministry of Tourism",
            "verification_status": "official_tourism_source_supports_beach_identity_access_route_requires_local_confirmation",
        },
        "agonda beach": {
            "source_url": government_tourism_directory,
            "source_name": "Ministry of Tourism, Government of India — Goa tourism directory",
            "verification_status": "government_tourism_directory_supports_place_identity_current_access_not_verified",
        },
        "colva beach": {
            "source_url": government_tourism_directory,
            "source_name": "Ministry of Tourism, Government of India — Goa tourism directory",
            "verification_status": "government_tourism_directory_supports_place_identity_current_access_not_verified",
        },
        "benaulim beach": {
            "source_url": government_tourism_directory,
            "source_name": "Ministry of Tourism, Government of India — Goa tourism directory",
            "verification_status": "government_tourism_directory_supports_goa_coastal_attractions_not_specific_access_details",
        },
        "palolem beach": {
            "source_url": "https://www.goa.gov.in/places/palolem-beach/",
            "source_name": "Government of Goa",
            "verification_status": "government_source_supports_place_identity_access_not_verified",
            # Official Gazette demarcates a specific Palolem Beach activity/access
            # point beside the existing lifeguard tower, between Tony Cottage and
            # Draupadi Shack. These are NOT claimed to be the beach centroid.
            "latitude": 15.010833,
            "longitude": 74.021389,
            "coordinate_source_name": "Government of Goa, Official Gazette",
            "coordinate_source_url": "https://goatourism.gov.in/wp-content/uploads/2022/02/Demarcation-II.pdf",
            "coordinate_result": "Palolem Beach — demarcated point beside lifeguard tower, between Tony Cottage and Draupadi Shack",
            "coordinate_status": "official_gazette_demarcated_beach_access_point_not_beach_centroid",
            "location_precision": "specific_demarcated_beach_access_point",
        },
    }
    return dict(records.get(key, {}))


def flatten_destination(destination_data: dict) -> list:
    """Flatten curated or live places without losing live coordinates or sources."""
    # Live providers already return complete place records. Do not reconstruct
    # these from regions: doing so previously replaced coordinates with a town name.
    for key in ("place_activities", "osm_activities"):
        live_activities = destination_data.get(key)
        if isinstance(live_activities, list):
            return [dict(item) for item in live_activities if item.get("title")]

    activities = []
    destination_name = destination_data.get("name", "")
    for region, region_activities in destination_data.get("regions", {}).items():
        for title, category in region_activities:
            source_metadata = curated_source_metadata(title, region, destination_name)
            activities.append({
                "title": title,
                "location": region,
                "category": category,
                "region": region,
                "source_url": source_metadata.get("source_url"),
                "source_name": source_metadata.get(
                    "source_name", "VoyageAI curated destination database"
                ),
                "verification_status": source_metadata.get(
                    "verification_status", "curated_record_external_source_not_attached_access_not_verified"
                ),
                "latitude": source_metadata.get("latitude"),
                "longitude": source_metadata.get("longitude"),
                "coordinate_source_name": source_metadata.get("coordinate_source_name"),
                "coordinate_source_url": source_metadata.get("coordinate_source_url"),
                "coordinate_result": source_metadata.get("coordinate_result"),
                "coordinate_status": source_metadata.get("coordinate_status"),
                "location_precision": source_metadata.get("location_precision"),
                "heritage_relevance": "curated",
            })
    return activities


def haversine_distance_km(
    latitude_a: float,
    longitude_a: float,
    latitude_b: float,
    longitude_b: float,
) -> float:
    """Return approximate straight-line distance between coordinates in km."""
    values = (latitude_a, longitude_a, latitude_b, longitude_b)
    if not all(math.isfinite(value) for value in values):
        raise ValueError("Coordinates must be finite numbers")
    if not (-90 <= latitude_a <= 90 and -90 <= latitude_b <= 90):
        raise ValueError("Latitude must be between -90 and 90")
    if not (-180 <= longitude_a <= 180 and -180 <= longitude_b <= 180):
        raise ValueError("Longitude must be between -180 and 180")

    earth_radius_km = 6371.0088
    lat_a, lat_b = math.radians(latitude_a), math.radians(latitude_b)
    delta_lat = math.radians(latitude_b - latitude_a)
    delta_lon = math.radians(longitude_b - longitude_a)

    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat_a) * math.cos(lat_b)
        * math.sin(delta_lon / 2) ** 2
    )
    central_angle = 2 * math.asin(math.sqrt(min(1.0, haversine)))
    return earth_radius_km * central_angle


def get_road_route(
    origin_latitude,
    origin_longitude,
    destination_latitude,
    destination_longitude,
) -> dict:
    """Return an OSRM driving route and navigation links, with safe fallbacks."""
    coordinates = (
        origin_latitude,
        origin_longitude,
        destination_latitude,
        destination_longitude,
    )

    result = {
        "status": "unavailable",
        "distance_km": None,
        # Raw OSRM estimate is retained separately from a conservative
        # planning estimate. OSRM does not account for live traffic or stop time.
        "duration_minutes": None,
        "planning_buffer_minutes": None,
        "planning_duration_minutes": None,
        "distance_based_minimum_minutes": None,
        "planning_note": (
            "Driving time is an OSRM road-network estimate without live traffic. "
            "The planning estimate applies a conservative distance-based minimum "
            "of 20 km/h, then adds a buffer; this is not a live or verified travel time. "
            "Allow extra time for parking, local congestion, road conditions, and access."
        ),
        "transport_mode": "driving",
        "source": "OSRM / OpenStreetMap",
        "traffic_included": False,
        "google_maps_url": None,
        "walking_maps_url": None,
    }

    try:
        values = tuple(float(value) for value in coordinates)
        if not all(math.isfinite(value) for value in values):
            return result

        origin_lat, origin_lon, destination_lat, destination_lon = values

        if not (
            -90 <= origin_lat <= 90
            and -90 <= destination_lat <= 90
            and -180 <= origin_lon <= 180
            and -180 <= destination_lon <= 180
        ):
            return result

        result["google_maps_url"] = (
            "https://www.google.com/maps/dir/?api=1"
            f"&origin={origin_lat},{origin_lon}"
            f"&destination={destination_lat},{destination_lon}"
            "&travelmode=driving"
        )
        result["walking_maps_url"] = (
            "https://www.google.com/maps/dir/?api=1"
            f"&origin={origin_lat},{origin_lon}"
            f"&destination={destination_lat},{destination_lon}"
            "&travelmode=walking"
        )

        url = (
            "https://router.project-osrm.org/route/v1/driving/"
            f"{origin_lon},{origin_lat};{destination_lon},{destination_lat}"
        )

        retryable_statuses = {408, 429, 500, 502, 503, 504}
        payload = None
        last_error = None
        with httpx.Client(
            timeout=min(OSM_REQUEST_TIMEOUT, 8.0),
            headers={"User-Agent": OSM_USER_AGENT},
            follow_redirects=True,
        ) as client:
            for attempt in range(3):
                try:
                    response = client.get(
                        url,
                        params={"overview": "false", "steps": "false"},
                    )
                    response.raise_for_status()
                    payload = response.json()
                    last_error = None
                    break
                except httpx.HTTPStatusError as exc:
                    last_error = exc
                    if exc.response.status_code not in retryable_statuses or attempt == 2:
                        raise
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_error = exc
                    if attempt == 2:
                        raise
                if attempt < 2:
                    # Bounded backoff for transient network/service errors only.
                    time.sleep(0.15 * (attempt + 1))

        if last_error is not None or not isinstance(payload, dict):
            return result

        routes = payload.get("routes", [])
        if payload.get("code") != "Ok" or not routes:
            return result

        route = routes[0]
        distance_meters = float(route["distance"])
        duration_seconds = float(route["duration"])

        if (
            not math.isfinite(distance_meters)
            or not math.isfinite(duration_seconds)
            or distance_meters < 0
            or duration_seconds < 0
        ):
            return result

        raw_duration_minutes = max(1, round(duration_seconds / 60))
        distance_km = distance_meters / 1000
        # Preserve the raw OSRM estimate for transparency, but do not let an
        # unusually optimistic provider duration make the planning estimate
        # implausibly short. A 20 km/h floor is a conservative heuristic for
        # short urban driving legs, not a claim about actual traffic conditions.
        distance_based_minimum_minutes = max(1, math.ceil(distance_km / 20 * 60))
        planning_base_minutes = max(raw_duration_minutes, distance_based_minimum_minutes)
        planning_buffer_minutes = max(5, math.ceil(planning_base_minutes * 0.25))
        planning_duration_minutes = planning_base_minutes + planning_buffer_minutes

        result.update({
            "status": "estimated",
            "distance_km": round(distance_km, 2),
            "duration_minutes": raw_duration_minutes,
            "distance_based_minimum_minutes": distance_based_minimum_minutes,
            "planning_buffer_minutes": planning_buffer_minutes,
            "planning_duration_minutes": planning_duration_minutes,
        })
        return result

    except (
        httpx.HTTPError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
    ):
        return result


def build_daily_routes(activities: list) -> list:
    """Build road-route estimates between consecutive activities with coordinates."""
    daily_routes = []

    for origin, destination in zip(activities, activities[1:]):
        origin_title = str(origin.get("title") or "").strip()
        destination_title = str(destination.get("title") or "").strip()

        if not origin_title or not destination_title:
            continue

        if origin_title.casefold() == destination_title.casefold():
            continue

        origin_latitude = origin.get("latitude")
        if origin_latitude is None:
            origin_latitude = origin.get("lat")

        origin_longitude = origin.get("longitude")
        if origin_longitude is None:
            origin_longitude = origin.get("lon")

        destination_latitude = destination.get("latitude")
        if destination_latitude is None:
            destination_latitude = destination.get("lat")

        destination_longitude = destination.get("longitude")
        if destination_longitude is None:
            destination_longitude = destination.get("lon")

        try:
            coordinates = tuple(float(value) for value in (
                origin_latitude,
                origin_longitude,
                destination_latitude,
                destination_longitude,
            ))
            if not all(math.isfinite(value) for value in coordinates):
                continue

            origin_latitude, origin_longitude, destination_latitude, destination_longitude = coordinates

            if not (
                -90 <= origin_latitude <= 90
                and -90 <= destination_latitude <= 90
                and -180 <= origin_longitude <= 180
                and -180 <= destination_longitude <= 180
            ):
                continue
        except (TypeError, ValueError, OverflowError):
            continue

        route = get_road_route(
            origin_latitude,
            origin_longitude,
            destination_latitude,
            destination_longitude,
        )

        # A mapped point for Butterfly Beach may be the beach itself, not a
        # motorable access point. Do not present OSRM's snapped-road route as
        # proof that a vehicle can reach the shore. Keep the route entry so the
        # user sees why travel time needs local confirmation, but suppress
        # potentially misleading driving distances/times and navigation links.
        butterfly_leg = any(
            "butterfly beach" in title.casefold()
            for title in (origin_title, destination_title)
        )
        if butterfly_leg:
            route.update({
                "status": "access_route_unverified",
                "distance_km": None,
                "duration_minutes": None,
                "distance_based_minimum_minutes": None,
                "planning_buffer_minutes": None,
                "planning_duration_minutes": None,
                "planning_note": (
                    "Do not treat this as a direct driving route. Butterfly Beach "
                    "has no direct road access to the shore and is commonly reached "
                    "by boat or a forest trek. The coordinates may identify the cove, "
                    "not a vehicle-access point. Confirm the departure point, route, "
                    "conditions, and return arrangements locally before travelling."
                ),
                "transport_mode": "boat_or_trek_access_requires_local_confirmation",
                "google_maps_url": None,
                "walking_maps_url": None,
            })

        # Make long inter-stop transfers explicit instead of presenting them as
        # ordinary nearby itinerary hops. Do not silently discard a legitimate
        # route, but give the planner a clear cue to review the day grouping.
        if (
            route.get("status") == "estimated"
            and isinstance(route.get("distance_km"), (int, float))
            and route["distance_km"] >= 30
        ):
            route["long_leg_warning"] = True
            route["planning_note"] = (
                str(route.get("planning_note") or "").rstrip()
                + " Long inter-stop transfer (30 km or more): review whether these "
                "stops belong on the same day. Consider grouping attractions by "
                "locality; this estimate excludes live traffic and access delays."
            ).strip()
        else:
            route["long_leg_warning"] = False

        daily_routes.append({
            "from_attraction": origin_title,
            "to_attraction": destination_title,
            **route,
        })

    return daily_routes


# ============================================================
# 9. REGIONAL AND INTEREST-BALANCED ACTIVITY SELECTION
# ============================================================

ACTIVITIES_PER_DAY = len(TIME_SLOTS)
# Pre-selection locality guard: straight-line distance above this threshold is
# a strong signal that a known-coordinate stop may create a long road transfer.
# It is a selection heuristic, not a substitute for the OSRM road-route result.
MAX_SELECTION_HOP_KM = 20.0


def determine_effective_trip_days(
    requested_days: int,
    all_activities: list,
    interests: List[str],
) -> int:
    """Preserve the user's requested duration without fabricating activities.

    Discovery quality should not silently change the duration a user requested.
    When verified, eligible attractions are insufficient, the remaining days
    stay in the itinerary with an explicit notice instead of shortening the trip
    or repeating attractions merely to make the schedule look full.
    The unused parameters are retained for compatibility with existing callers.
    """
    return max(0, int(requested_days or 0))


def is_itinerary_activity_eligible(
    activity: dict,
    interests: List[str],
    activity_date: date = None,
) -> bool:
    """Apply the complete set of rules used to schedule an itinerary stop."""
    status = str(activity.get("verification_status") or "").casefold()

    blocked_statuses = {
        "government_source_found_access_not_verified",
        "article_found_coordinates_and_public_access_not_verified",
        "coordinates_near_destination_article_found_public_access_not_verified",
        "search_result_found_locality_and_access_not_verified",
    }

    if status in blocked_statuses:
        return False

    if activity.get("is_generic_worship_listing") is True:
        return False

    if activity.get("itinerary_locality_verified") is False:
        return False

    if not is_activity_eligible_for_interests(activity, interests or []):
        return False

    # Anjuna Flea Market operates on Wednesdays only.
    if (
        activity_date is not None
        and normalize_text(activity.get("title", ""))
        == normalize_text("Anjuna Flea Market")
        and activity_date.weekday() != 2
    ):
        return False

    return True



def _activity_is_used(
    activity: dict,
    used_titles: set,
    used_activities: list = None,
) -> bool:
    """Check whether an activity was used, respecting verified locality identity."""
    if used_activities is None:
        return activity.get("title") in used_titles

    return any(
        same_attraction_identity(activity, previous)
        for previous in used_activities
    )


def choose_daily_region(
    all_activities: list,
    regions: List[str],
    preferred_region: str,
    used_titles: set,
    interests: List[str] = None,
    activity_date: date = None,
    used_activities: list = None,
) -> str:
    """
    Keep each day in one region whenever possible.

    Prefer the planned region if it has enough unused activities.
    Otherwise, choose another region with enough unused activities.
    Reuse attractions only after all unused attractions are exhausted.
    """
    def is_eligible(activity: dict) -> bool:
        return is_itinerary_activity_eligible(
            activity, interests or [], activity_date
        )

    unused_by_region = {
        region: [
            activity
            for activity in all_activities
            if activity.get("region") == region
            and not _activity_is_used(
                activity, used_titles, used_activities
            )
            and is_eligible(activity)
        ]
        for region in regions
    }

    # Respect the planned regional block while it has unused attractions.
    # A shorter day is preferable to unnecessary cross-region travel.
    if unused_by_region.get(preferred_region, []):
        return preferred_region

    # Find another region that can fill the day using unused attractions.
    regions_with_enough = [
        region for region in regions
        if sum(
            estimate_activity_visit_duration(activity)
            for activity in unused_by_region[region]
        ) >= MAX_DAILY_VISIT_MINUTES
    ]

    if regions_with_enough:
        # Choose the region with the most unused choices. Stable region order
        # resolves ties, making the result predictable.
        return max(
            regions_with_enough,
            key=lambda region: len(unused_by_region[region]),
        )

    # No single region has enough unused attractions. Choose the region
    # with the most unused attractions; the selector can fill the remainder
    # from other regions and the itinerary will accurately say "Multiple regions".
    regions_with_unused = [
        region for region in regions if unused_by_region[region]
    ]
    if regions_with_unused:
        return max(
            regions_with_unused,
            key=lambda region: len(unused_by_region[region]),
        )

    # All attractions have been used at least once; repeats are now allowed.
    return preferred_region




def build_region_schedule(
    all_activities: list,
    regions: List[str],
    days: int,
    interests: List[str] = None,
) -> List[str]:
    """Preserve curated schedules and distribute verified places across regions."""
    if days <= 0 or not regions:
        return []

    counts = {
        region: sum(
            1 for activity in all_activities
            if activity.get("region") == region
            and is_itinerary_activity_eligible(
                activity, interests or []
            )
        )
        for region in regions
    }
    available = [region for region in regions if counts[region] > 0]

    if not available:
        # No verified stops means no planned region; don't manufacture a full schedule.
        return []

    # Preserve the established regional grouping for curated destinations.
    if any(region in ("North Goa", "Panaji and Old Goa", "South Goa", "Goa Nature")
           for region in regions):
        capacities = {
            region: max(
            1,
            math.ceil(
                sum(
                    estimate_activity_visit_duration(activity)
                    for activity in all_activities
                    if activity.get("region") == region
                    and is_itinerary_activity_eligible(activity, interests or [])
                ) / MAX_DAILY_VISIT_MINUTES
            ),
        )
            for region in available
        }
        if days <= 2:
            selected = [available[0]]
        else:
            # For a three-day Goa trip, keep all three major curated
            # clusters represented when source-backed eligible places exist.
            # Previously `days - 1` selected only two regions, which could
            # omit South Goa (including Palolem and Agonda) entirely.
            desired_region_count = (
                days if days <= 3 else
                days - 1 if days <= 4 else
                math.ceil(days / 2)
            )
            ranked = sorted(
                available,
                key=lambda region: (-counts[region], regions.index(region)),
            )
            selected = ranked[:min(len(available), desired_region_count)]
            selected.sort(key=regions.index)

        # Keep the established Goa itinerary order expected by the planner:
        # short trips cover the major regions, while extra days deepen the
        # North Goa itinerary first, then Panaji/Old Goa and South Goa. For
        # longer trips, the Goa Nature cluster follows the three main regions.
        is_goa_schedule = all(
            region in regions
            for region in ("North Goa", "Panaji and Old Goa", "South Goa")
        )
        if is_goa_schedule:
            main_regions = [
                region for region in
                ("North Goa", "Panaji and Old Goa", "South Goa", "Goa Nature")
                if region in selected
            ]
            allocation = {region: 1 for region in selected}
            remaining = days - len(selected)
            priority_order = main_regions
            # Distribute extra days in regional order after assigning
            # each selected region its first day.
            for extra_index in range(remaining):
                chosen = priority_order[extra_index % len(priority_order)]
                allocation[chosen] += 1
        else:
            allocation = {region: 1 for region in selected}
            remaining = days - len(selected)
            while remaining > 0:
                eligible = [
                    region for region in selected
                    if allocation[region] < capacities.get(region, 1)
                ] or selected
                chosen = max(
                    eligible,
                    key=lambda region: (
                        counts[region] / (allocation[region] + 1),
                        -regions.index(region),
                    ),
                )
                allocation[chosen] += 1
                remaining -= 1

        return [
            region
            for region in selected
            for _ in range(allocation[region])
        ][:days]

    # For non-curated destinations, include as many verified regions as days.
    ranked = sorted(
        available,
        key=lambda region: (-counts[region], regions.index(region)),
    )
    selected = ranked[:min(days, len(ranked))]
    selected.sort(key=regions.index)

    allocation = {region: 1 for region in selected}
    remaining = days - len(selected)
    while remaining > 0:
        chosen = max(
            selected,
            key=lambda region: (
                counts[region] / (allocation[region] + 1),
                -regions.index(region),
            ),
        )
        allocation[chosen] += 1
        remaining -= 1

    return [
        region
        for region in selected
        for _ in range(allocation[region])
    ][:days]

MAX_DAILY_VISIT_MINUTES = 420

def estimate_activity_visit_duration(activity: dict) -> int:
    """Return a conservative planning estimate, never an official visit duration."""
    title = normalize_text(activity.get("title", ""))
    category = normalize_interest(activity.get("category", ""))

    if any(word in title for word in (
        "museum", "fort", "palace", "archaeological", "heritage complex"
    )):
        return 120
    if any(word in title for word in (
        "beach", "wildlife sanctuary", "national park", "trek", "waterfall"
    )):
        return 120
    if any(word in title for word in (
        "temple", "mandir", "church", "mosque", "dargah", "monument",
        "memorial", "statue", "basadi", "shrine"
    )):
        return 60
    if category == "nature":
        return 90
    if category == "shopping":
        return 90
    if category == "food":
        return 60
    if category == "history":
        return 90
    return 60


def format_schedule_time(total_minutes: int) -> str:
    hour, minute = divmod(total_minutes, 60)
    suffix = "AM" if hour < 12 else "PM"
    display_hour = hour % 12 or 12
    return f"{display_hour:02d}:{minute:02d} {suffix}"


def build_day_schedule(activities: list, routes: list) -> list:
    """Build a chronological estimated schedule within a 09:00-20:00 day.

    Travel is included only when a valid route estimate exists. Meal and rest
    blocks are planning suggestions, not restaurant bookings or guarantees.
    Activities that cannot fit receive an unconfirmed time instead of a
    fabricated clock time.
    """
    if not activities:
        return []

    schedule = []
    cursor = 9 * 60
    day_end = 20 * 60
    lunch_added = False
    rest_added = False
    dinner_added = False
    timing_overflow = False

    def add_block(block_type, title, duration, status="planning_estimate",
                  activity_index=None):
        nonlocal cursor
        start = cursor
        end = cursor + duration
        if end > day_end:
            return False

        block = {
            "type": block_type,
            "title": title,
            "start_time": format_schedule_time(start),
            "end_time": format_schedule_time(end),
            "duration_minutes": duration,
            "status": status,
        }
        if activity_index is not None:
            block["activity_index"] = activity_index
        schedule.append(block)
        cursor = end
        return True

    def add_breaks(next_duration=0):
        nonlocal lunch_added, rest_added, dinner_added

        # Insert breaks before the next block would cross the relevant window.
        if (
            not lunch_added
            and cursor >= 12 * 60
            and (cursor >= 13 * 60 or cursor + next_duration > 13 * 60)
        ):
            lunch_added = add_block("meal", "Lunch break", 60)

        if (
            not rest_added
            and cursor >= 15 * 60 + 30
            and (cursor >= 16 * 60 or cursor + next_duration > 16 * 60)
        ):
            rest_added = add_block("rest", "Rest break", 30)

        if (
            not dinner_added
            and cursor >= 18 * 60
            and (cursor >= 19 * 60 or cursor + next_duration >= 19 * 60)
        ):
            dinner_added = add_block("meal", "Dinner break", 60)

    def add_unconfirmed_activity(activity, index, status):
        activity["time"] = "Time to be confirmed"
        activity["schedule_status"] = status
        schedule.append({
            "type": "attraction",
            "title": activity["title"],
            "start_time": None,
            "end_time": None,
            "duration_minutes": activity.get("visit_duration_minutes"),
            "status": status,
            "activity_index": index,
        })

    for index, activity in enumerate(activities):
        if activity.get("schedule_status") in (
            "access_dependent_provisional",
            "provisional_after_access_sensitive_stop",
        ):
            activity["time"] = "Flexible — confirm access locally"
            activity["schedule_status"] = "access_dependent_provisional"
            schedule.append({
                "type": "attraction",
                "title": activity["title"],
                "start_time": None,
                "end_time": None,
                "duration_minutes": activity.get("visit_duration_minutes"),
                "status": "access_dependent_provisional",
                "activity_index": index,
            })
            timing_overflow = True
            continue

        duration = int(activity.get("visit_duration_minutes") or 60)
        travel_minutes = 0
        travel_title = None

        if index > 0:
            previous = activities[index - 1]
            route = next((
                item for item in routes
                if item.get("from_attraction") == previous.get("title")
                and item.get("to_attraction") == activity.get("title")
            ), None)

            route_duration = (
                route.get("planning_duration_minutes")
                if isinstance(route, dict) else None
            )
            if (
                isinstance(route_duration, (int, float))
                and math.isfinite(route_duration)
                and route_duration > 0
                and route.get("status") == "estimated"
            ):
                travel_minutes = int(math.ceil(route_duration))
                travel_title = (
                    f"Travel: {previous['title']} to {activity['title']}"
                )

        add_breaks(travel_minutes + duration)

        if timing_overflow or cursor + travel_minutes + duration > day_end:
            timing_overflow = True
            add_unconfirmed_activity(
                activity, index, "time_to_be_confirmed_day_limit"
            )
            continue

        if travel_minutes:
            if not add_block(
                "travel",
                travel_title,
                travel_minutes,
                "route_estimate_no_live_traffic",
            ):
                timing_overflow = True
                add_unconfirmed_activity(
                    activity, index, "time_to_be_confirmed_day_limit"
                )
                continue

            add_breaks(duration)

        if cursor + duration > day_end:
            timing_overflow = True
            add_unconfirmed_activity(
                activity, index, "time_to_be_confirmed_day_limit"
            )
            continue

        start = cursor
        add_block(
            "attraction",
            activity["title"],
            duration,
            "planning_estimate",
            index,
        )
        activity["time"] = format_schedule_time(start)
        activity["schedule_status"] = "estimated"

    # Add meal/rest suggestions after the final normally timed activity.
    # Access-dependent and overflow days retain their flexible scheduling.
    if not timing_overflow:
        if not lunch_added and 12 * 60 <= cursor < 14 * 60:
            lunch_added = add_block("meal", "Lunch break", 60)

        if not rest_added and 15 * 60 + 30 <= cursor < 18 * 60:
            rest_added = add_block("rest", "Rest break", 30)

    return schedule


def calculate_daily_activity_target(
    all_activities: list,
    preferred_region: str,
    planned_regions: List[str],
    day_index: int,
    used_titles: set,
    interests: List[str] = None,
    activity_date: date = None,
    used_activities: list = None,
) -> int:
    """Allocate unique eligible stops across the remaining days of one region."""
    unused_count = sum(
        1 for activity in all_activities
        if not _activity_is_used(
            activity, used_titles, used_activities
        )
        and activity.get("region", preferred_region) == preferred_region
        and is_itinerary_activity_eligible(
            activity, interests or [], activity_date
        )
    )

    if unused_count == 0:
        return 0

    remaining_region_days = sum(
        1 for region in planned_regions[day_index:]
        if region == preferred_region
    )

    # A fallback region selected for this day gets this additional day slot.
    if (
        day_index < len(planned_regions)
        and planned_regions[day_index] != preferred_region
    ):
        remaining_region_days += 1

    remaining_region_days = max(1, remaining_region_days)

    return math.ceil(unused_count / remaining_region_days)


def select_daily_activities(
    all_activities: list,
    preferred_region: str,
    interests: List[str],
    used_titles: set,
    daily_category_counts: dict = None,
    overall_category_counts: dict = None,
    allow_repeats: bool = False,
    max_activities: int = None,
    previous_coordinates: tuple = None,
    activity_date: date = None,
    preferred_locality: str = None,
    used_activities: list = None,
) -> list:
    """Select a time-budgeted set of activities from one region, balancing interests.

    Never mix localities within a day or schedule attractions marked as needing
    identity/location review. Return fewer stops when evidence is insufficient;
    do not repeat or invent attractions to make a day look complete.
    """
    if daily_category_counts is None:
        daily_category_counts = {}

    if overall_category_counts is None:
        overall_category_counts = {}

    preferred_categories = list(dict.fromkeys(
        normalize_interest(interest) for interest in interests
    ))

    def is_eligible_activity(activity: dict) -> bool:
        return is_itinerary_activity_eligible(
            activity, interests, activity_date
        )

    # Preserve unique-attraction scheduling; do not fill gaps with unsupported
    # map listings or repeat attractions to make a day look complete.
    eligible_activities = [
        activity for activity in all_activities
        if is_eligible_activity(activity)
    ]

    def is_access_sensitive(activity: dict) -> bool:
        title = str(activity.get("title") or "").casefold()
        access_note = str(activity.get("access_note") or "").casefold()
        return (
            "butterfly beach" in title
            or any(marker in access_note for marker in (
                "no direct road access", "boat", "forest trek",
                "access route", "confirm access", "difficult access", "trek",
            ))
        )

    # Prefer practical, ordinary-access stops for the main daily itinerary.
    # Keep a boat/trek-dependent attraction for a day only when the region has
    # fewer than two other eligible stops; the caller can then label it as a
    # standalone, access-dependent outing instead of losing the entire region's
    # safer alternatives when the schedule is serialized.
    safe_by_region = {}
    for activity in eligible_activities:
        region = activity.get("region", preferred_region)
        if not is_access_sensitive(activity):
            safe_by_region[region] = safe_by_region.get(region, 0) + 1
    eligible_activities = [
        activity for activity in eligible_activities
        if not (
            is_access_sensitive(activity)
            and safe_by_region.get(activity.get("region", preferred_region), 0) >= 2
        )
    ]

    remaining = (
        list(eligible_activities)
        if allow_repeats
        else [
            activity for activity in eligible_activities
            if not _activity_is_used(
                activity, used_titles, used_activities
            )
        ]
    )

    # Never combine regions within a day. If the preferred region has no
    # eligible unused attractions, return fewer stops rather than adding
    # distant places from other localities.
    remaining = [
        activity for activity in remaining
        if activity.get("region", preferred_region) == preferred_region
    ]

    if (
        preferred_region == "Panaji and Old Goa"
        and preferred_locality in ("Panaji", "Old Goa")
    ):
        remaining = [
            activity for activity in remaining
            if goa_activity_locality(
                activity.get("title", ""),
                activity.get("region", preferred_region),
            ) == preferred_locality
        ]

    eligible_categories_across_trip = {
        normalize_interest(activity.get("category", ""))
        for activity in eligible_activities
    }
    has_trip_category_alternatives = len(eligible_categories_across_trip) > 1

    selected = []
    selected_visit_minutes = 0
    current_coordinates = previous_coordinates

    while remaining and (max_activities is None or len(selected) < max_activities):
        if has_trip_category_alternatives:
            # A day may contain at most two stops from one category when other
            # requested-interest categories exist elsewhere in the itinerary.
            # If the current region has no alternative category, return a
            # shorter day rather than scheduling four nearly identical stops.
            saturated_categories = {
                category for category, count in daily_category_counts.items()
                if count >= 2
            }
            remaining = [
                activity for activity in remaining
                if normalize_interest(activity.get("category", ""))
                not in saturated_categories
            ]
            if not remaining:
                break

        def activity_score(activity):
            category = normalize_interest(activity["category"])
            is_preferred = (
                not preferred_categories or category in preferred_categories
            )
            latitude = activity.get("latitude", activity.get("lat"))
            longitude = activity.get("longitude", activity.get("lon"))

            # Use proximity only as a tie-breaker after interest/category scores.
            # Missing or invalid coordinates receive a neutral distance score.
            distance_score = float("inf")
            if current_coordinates is not None:
                try:
                    latitude = float(latitude)
                    longitude = float(longitude)
                    if (
                        math.isfinite(latitude)
                        and math.isfinite(longitude)
                        and -90 <= latitude <= 90
                        and -180 <= longitude <= 180
                    ):
                        distance_score = haversine_distance_km(
                            current_coordinates[0],
                            current_coordinates[1],
                            latitude,
                            longitude,
                        )
                except (TypeError, ValueError, IndexError):
                    pass

            title_key = normalize_text(activity.get("title", ""))
            distinctive_markers = (
                "palace", "fort", "monument", "memorial", "museum",
                "heritage", "historic", "archaeological", "basadi",
                "vrindavana", "brindavan", "samadhi",
            )
            named_site_markers = (
                "temple", "mandir", "devasthana", "dargah",
                "shrine", "church", "mosque", "matha", "mutt",
            )
            is_distinctive_heritage = any(
                marker in title_key for marker in distinctive_markers
            )
            is_named_site = any(
                marker in title_key for marker in named_site_markers
            )
            is_generic_worship = activity.get("is_generic_worship_listing", False)

            # First honor selected interests and spread stops across categories.
            # Then prefer distinctive heritage over generic map listings when the
            # interest/category priorities are otherwise comparable.
            return (
                0 if is_preferred else 1,
                daily_category_counts.get(category, 0),
                overall_category_counts.get(category, 0),
                0 if is_distinctive_heritage else (
                    1 if not is_generic_worship else 2
                ),
                0 if is_named_site and not is_generic_worship else 1,
                0 if activity["region"] == preferred_region else 1,
                distance_score,
                activity["title"],
            )

        remaining.sort(key=activity_score)

        # Keep the actual stop selection geographically coherent, rather than
        # merely adding a warning after a long route has already been created.
        # Use straight-line distance only as a conservative pre-filter; the
        # serialized route still comes from OSRM and may be longer. Records with
        # missing coordinates remain eligible, but are never assigned invented
        # coordinates or presented as having a verified route.
        if current_coordinates is not None:
            def known_distance_km(activity):
                latitude = activity.get("latitude", activity.get("lat"))
                longitude = activity.get("longitude", activity.get("lon"))
                try:
                    latitude = float(latitude)
                    longitude = float(longitude)
                    if (
                        math.isfinite(latitude)
                        and math.isfinite(longitude)
                        and -90 <= latitude <= 90
                        and -180 <= longitude <= 180
                    ):
                        return haversine_distance_km(
                            current_coordinates[0],
                            current_coordinates[1],
                            latitude,
                            longitude,
                        )
                except (TypeError, ValueError, OverflowError):
                    pass
                return None

            nearby_known = []
            unknown_location = []
            for candidate in remaining:
                distance = known_distance_km(candidate)
                if distance is None:
                    unknown_location.append(candidate)
                elif distance <= MAX_SELECTION_HOP_KM:
                    nearby_known.append(candidate)

            if nearby_known:
                # Prefer known nearby stops; keep coordinate-missing records as
                # secondary candidates because their proximity is unverified.
                remaining = nearby_known + unknown_location
            elif unknown_location:
                # Do not knowingly add a distant mapped stop just to fill a day.
                # A coordinate-missing record may be retained, with no route claim.
                remaining = unknown_location
            else:
                # Every remaining mapped option is too far from the current stop.
                # Return a shorter, more realistic day instead of forcing a long hop.
                break
            remaining.sort(key=activity_score)

        # Keep the day within its visit-time budget. If the highest-ranked
        # candidate does not fit, try another eligible candidate before stopping.
        fitting_index = next(
            (
                index for index, candidate in enumerate(remaining)
                if selected_visit_minutes
                + estimate_activity_visit_duration(candidate)
                <= MAX_DAILY_VISIT_MINUTES
            ),
            None,
        )
        if fitting_index is None:
            break

        chosen = remaining.pop(fitting_index)
        selected.append(chosen)
        selected_visit_minutes += estimate_activity_visit_duration(chosen)

        # Continue from this attraction when coordinates are valid.
        # If coordinates are missing or invalid, preserve the last valid
        # location so subsequent selections can still use proximity.
        try:
            chosen_latitude = float(chosen.get("latitude", chosen.get("lat")))
            chosen_longitude = float(chosen.get("longitude", chosen.get("lon")))
            if (
                math.isfinite(chosen_latitude)
                and math.isfinite(chosen_longitude)
                and -90 <= chosen_latitude <= 90
                and -180 <= chosen_longitude <= 180
            ):
                current_coordinates = (chosen_latitude, chosen_longitude)
        except (TypeError, ValueError):
            pass

        category = normalize_interest(chosen["category"])
        daily_category_counts[category] = (
            daily_category_counts.get(category, 0) + 1
        )
        overall_category_counts[category] = (
            overall_category_counts.get(category, 0) + 1
        )

    return selected

def is_valid_destination_geocode(place: dict, destination: str) -> bool:
    """Reject known unrelated POIs when resolving a town or village."""
    if not isinstance(place, dict):
        return False

    try:
        lat = float(place["lat"])
        lon = float(place["lon"])
    except (KeyError, TypeError, ValueError):
        return False

    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return False

    unsuitable_types = {
        "industrial", "hospital", "college", "school", "university",
        "restaurant", "hotel", "pharmacy", "bank", "fuel",
    }
    result_type = str(place.get("type", "")).strip().lower()
    result_class = str(place.get("class", "")).strip().lower()

    return not (
        result_type in unsuitable_types
        or result_class in unsuitable_types
    )


def select_destination_geocode(results: list, destination: str) -> Optional[dict]:
    """Prefer settlement-level results; never select a known unrelated POI."""
    if not isinstance(results, list):
        return None

    valid = [
        place for place in results
        if is_valid_destination_geocode(place, destination)
    ]
    if not valid:
        return None

    settlement_types = {
        "city", "town", "village", "hamlet", "municipality",
        "administrative", "borough", "suburb",
    }

    def rank(place: dict) -> tuple:
        result_type = str(place.get("type", "")).strip().lower()
        result_class = str(place.get("class", "")).strip().lower()
        addresstype = str(place.get("addresstype", "")).strip().lower()
        is_settlement = (
            result_type in settlement_types
            or addresstype in settlement_types
            or (result_class == "place" and result_type in settlement_types)
        )
        return (not is_settlement,)

    return min(valid, key=rank)


# ============================================================
# OPENSTREETMAP PLACE LOOKUP
# ============================================================

OSM_USER_AGENT = os.getenv(
    "VOYAGEAI_OSM_USER_AGENT",
    "VoyageAITravelPlanner/2.6 (local development; configure a contact in deployment)",
)
NOMINATIM_URL = os.getenv(
    "VOYAGEAI_NOMINATIM_URL",
    "https://nominatim.openstreetmap.org/search",
)
# Set VOYAGEAI_OVERPASS_URL to choose a preferred provider. If it fails with a
# temporary/network error, the code can try the public fallback endpoints below.
OVERPASS_URL = os.getenv(
    "VOYAGEAI_OVERPASS_URL",
    "https://overpass.private.coffee/api/interpreter",
)
OVERPASS_FALLBACK_URLS = tuple(
    url.strip() for url in os.getenv(
        "VOYAGEAI_OVERPASS_FALLBACK_URLS",
        "https://overpass-api.de/api/interpreter,https://overpass.kumi.systems/api/interpreter",
    ).split(",") if url.strip() and url.strip() != OVERPASS_URL
)
# Keep each public map request bounded so provider outages don't stall previews.
# Operators can raise the timeout through VOYAGEAI_OSM_TIMEOUT when appropriate.
OSM_REQUEST_TIMEOUT = max(
    1.0, float(os.getenv("VOYAGEAI_OSM_TIMEOUT", "2"))
)
OSM_MAX_PLACES = 30
OSM_RETRY_ATTEMPTS = max(
    0, int(os.getenv("VOYAGEAI_OSM_RETRY_ATTEMPTS", "1"))
)
OSM_RETRY_BASE_DELAY = max(
    0.0, float(os.getenv("VOYAGEAI_OSM_RETRY_BASE_DELAY", "0.5"))
)
OSM_RADIUS_METERS = 12000

# Optional Geoapify provider. Keep the API key in the backend environment,
# never in frontend code or source control.
GEOAPIFY_API_KEY = os.getenv("GEOAPIFY_API_KEY", "").strip()
GEOAPIFY_PLACES_URL = "https://api.geoapify.com/v2/places"
GEOAPIFY_RADIUS_METERS = int(os.getenv("VOYAGEAI_GEOAPIFY_RADIUS_METERS", "12000"))
GEOAPIFY_MAX_PLACES = 50


def classify_geoapify_place(categories: list) -> str:
    """Map explicit Geoapify categories without promoting generic POIs to heritage."""
    joined = " ".join(str(item).lower() for item in categories)

    # Specific historic/heritage tags take precedence over broad tourism tags.
    if any(word in joined for word in (
        "historic", "heritage", "archaeological", "castle", "palace",
        "fort", "monument", "ruins", "ruines", "memorial", "museum",
        "tourism.sights.manor", "tourism.sights.monastery",
        "tourism.sights.archaeological_site",
    )):
        return "History"

    if any(word in joined for word in (
        "place_of_worship", "religion", "temple", "church", "mosque",
        "synagogue", "shrine", "dargah", "masjid",
    )):
        return "Culture"

    if any(word in joined for word in (
        "park", "natural", "beach", "mountain", "waterfall", "national_park",
        "tourism.attraction.viewpoint", "tourism.attraction.fountain",
    )):
        return "Nature"

    if any(word in joined for word in ("shop", "marketplace", "shopping")):
        return "Shopping"
    if any(word in joined for word in ("restaurant", "catering", "cafe", "food")):
        return "Food"

    # A generic tourism category alone does not establish whether a place is
    # history, culture, or nature. The attraction-name filters decide whether
    # an otherwise-unclassified named feature is suitable for discovery.
    return "Other"


@lru_cache(maxsize=128)
def _lookup_geoapify_destination_cached(normalized_destination: str, api_key: str) -> Optional[dict]:
    """Fetch named places dynamically from Geoapify for a geocoded destination."""
    headers = {"User-Agent": OSM_USER_AGENT}
    with httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0), headers=headers, follow_redirects=True) as client:
        # Use Geoapify's own geocoder so this provider does not depend on
        # Nominatim being reachable.
        geo_response = client.get(
            "https://api.geoapify.com/v1/geocode/search",
            params={
                "text": normalized_destination,
                "format": "json",
                "limit": 5,
                "filter": "countrycode:in",
                "apiKey": api_key,
            },
        )
        geo_response.raise_for_status()
        geo_payload = geo_response.json()
        geo_results = (
            geo_payload.get("results", [])
            if isinstance(geo_payload, dict)
            else []
        )
        if not isinstance(geo_results, list) or not geo_results:
            print(
                f"[VoyageAI Geoapify] No geocoding results for "
                f"{normalized_destination!r}"
            )
            return None

        # Convert Geoapify's schema to the fields used by the shared selector.
        normalized_results = []
        for item in geo_results:
            if not isinstance(item, dict):
                continue
            normalized_results.append({
                **item,
                "lat": item.get("lat"),
                "lon": item.get("lon"),
                "type": item.get("result_type", ""),
                "class": item.get("result_type", ""),
                "addresstype": item.get("result_type", ""),
                "name": item.get("name") or item.get("formatted"),
            })

        settlement_types = {
            "city", "town", "village", "hamlet", "municipality",
        }

        query_lower = normalized_destination.lower()
        expected_state = (
            "karnataka" if "karnataka" in query_lower else
            "goa" if "goa" in query_lower else None
        )

        def matching_settlement(items):
            candidates = [
                item for item in items
                if str(item.get("result_type", "")).strip().lower()
                    in settlement_types
                and str(item.get("country", "")).strip().lower() == "india"
                and (
                    expected_state is None
                    or str(item.get("state", "")).strip().lower()
                        == expected_state
                )
            ]

            # Prefer a result whose name/city matches the requested place.
            destination_tokens = {
                token for token in re.findall(r"[a-z0-9]+", query_lower)
                if token not in {
                    "india", "karnataka", "goa", "bagalkote",
                    "district", "state", "town", "village",
                }
            }

            def score(item):
                names = " ".join(str(item.get(key, "")) for key in (
                    "name", "city", "county", "state", "formatted"
                )).lower()
                name_tokens = set(re.findall(r"[a-z0-9]+", names))
                overlap = len(destination_tokens & name_tokens)
                exact_name = (
                    str(item.get("name", "")).strip().lower()
                    in {" ".join(sorted(destination_tokens)), query_lower}
                )
                return (overlap, exact_name)

            return max(candidates, key=score) if candidates else None

        attraction_markers = {
            "temple", "palace", "fort", "church", "mosque", "shrine",
            "museum", "monument", "waterfall", "lake", "dam", "cave",
            "sanctuary", "heritage", "hill", "beach",
        }

        query_first_part = normalized_destination.split(",", 1)[0]
        query_tokens = set(
            re.findall(r"[a-z0-9]+", query_first_part.lower())
        )
        is_named_attraction_query = bool(query_tokens & attraction_markers)

        # Do not resolve a named attraction to an unrelated settlement.
        place = (
            None if is_named_attraction_query
            else matching_settlement(normalized_results)
        )

        parts = [
            part.strip()
            for part in normalized_destination.split(",")
            if part.strip()
        ]
        retry_queries = []

        # Only use locality fallbacks for destination queries.
        if not is_named_attraction_query and len(parts) > 1:
            candidate = ", ".join(parts[1:])
            if candidate.lower() != query_lower:
                retry_queries.append(candidate)

        if (
            not is_named_attraction_query
            and ("jamkhandi" in query_lower or "jamakhandi" in query_lower)
        ):
            retry_queries.append("Jamakhandi, Bagalkote, Karnataka, India")

        seen_retry_queries = set()
        for retry_query in retry_queries:
            retry_key = retry_query.casefold()
            if retry_key in seen_retry_queries:
                continue
            seen_retry_queries.add(retry_key)

            retry_response = client.get(
                "https://api.geoapify.com/v1/geocode/search",
                params={
                    "text": retry_query,
                    "format": "json",
                    "limit": 5,
                    "filter": "countrycode:in",
                    "apiKey": api_key,
                },
            )
            retry_response.raise_for_status()
            retry_payload = retry_response.json()
            retry_items = (
                retry_payload.get("results", [])
                if isinstance(retry_payload, dict) else []
            )
            normalized_retry = [
                {
                    **item,
                    "type": item.get("result_type", ""),
                    "class": item.get("result_type", ""),
                    "addresstype": item.get("result_type", ""),
                    "name": item.get("name") or item.get("formatted"),
                }
                for item in retry_items if isinstance(item, dict)
            ]

            place = matching_settlement(normalized_retry)
            if place is not None:
                print(
                    f"[VoyageAI Geoapify] Resolved locality using "
                    f"{retry_query!r}"
                )
                break

        # States are valid travel regions, but must be handled explicitly:
        # Goa is returned by Geoapify as result_type="state".
        if place is None and expected_state == "goa":
            place = next(
                (
                    item for item in normalized_results
                    if str(item.get("result_type", "")).strip().lower()
                        == "state"
                    and str(item.get("name", "")).strip().lower() == "goa"
                    and str(item.get("country", "")).strip().lower() == "india"
                ),
                None,
            )

        if place is None:
            print(
                f"[VoyageAI Geoapify] No suitable destination for "
                f"{normalized_destination!r}"
            )
            return None

        latitude, longitude = float(place["lat"]), float(place["lon"])
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            return None

       
        # Search nearby first, expanding only when the initial search
        # returns few results. Larger radii can include nearby settlements.
        search_radii = [GEOAPIFY_RADIUS_METERS]
        if GEOAPIFY_RADIUS_METERS < 25000:
            search_radii.append(25000)
        if GEOAPIFY_RADIUS_METERS < 40000:
            search_radii.append(40000)

        # Search categories separately so broad tourism results do not
        # crowd out religious, historic, and memorial places.
        category_groups = [
            "building.historic,tourism.sights",
            "religion,building.place_of_worship",
            "tourism.attraction",
            "leisure.park,natural",
            "man_made",
        ]

        features = []
        seen_feature_ids = set()
        seen_feature_fallbacks = set()
        searched_radii = []
        searched_categories = []

        for radius in search_radii:
            for categories in category_groups:
                response = client.get(
                    GEOAPIFY_PLACES_URL,
                    params={
                        "categories": categories,
                        "filter": f"circle:{longitude},{latitude},{radius}",
                        "bias": f"proximity:{longitude},{latitude}",
                        "limit": GEOAPIFY_MAX_PLACES,
                        "apiKey": api_key,
                    },
                )
                response.raise_for_status()

                payload = response.json()
                batch = (
                    payload.get("features", [])
                    if isinstance(payload, dict)
                    else []
                )
                searched_categories.append(categories)

                for feature in batch:
                    props = (
                        feature.get("properties", {})
                        if isinstance(feature, dict) else {}
                    )
                    datasource = props.get("datasource", {})
                    raw_data = (
                        datasource.get("raw", {})
                        if isinstance(datasource, dict) else {}
                    )

                    feature_id = str(
                        props.get("place_id")
                        or (
                            f"{raw_data.get('osm_type', '')}:"
                            f"{raw_data.get('osm_id', '')}"
                            if raw_data.get("osm_id") is not None else ""
                        )
                    )

                    geometry = feature.get("geometry", {})
                    coords = geometry.get("coordinates", [])
                    lat = props.get("lat")
                    lon = props.get("lon")
                    if (lat is None or lon is None) and len(coords) >= 2:
                        lon, lat = coords[0], coords[1]

                    fallback_key = (
                        normalize_text(str(props.get("name") or "")),
                        str(lat),
                        str(lon),
                    )

                    if feature_id and feature_id in seen_feature_ids:
                        continue
                    if not feature_id and fallback_key in seen_feature_fallbacks:
                        continue

                    features.append(feature)
                    if feature_id:
                        seen_feature_ids.add(feature_id)
                    else:
                        seen_feature_fallbacks.add(fallback_key)

            searched_radii.append(radius)


        print(
            f"[VoyageAI Geoapify] Searched radii: {searched_radii}; "
            f"category queries: {len(searched_categories)}; "
            f"unique raw features: {len(features)}"
        )

    destination_name = str(place.get("name") or normalized_destination)
    activities, seen_titles = [], set()
    for feature in features:
        props = feature.get("properties", {}) if isinstance(feature, dict) else {}
        title = str(props.get("name") or "").strip()
        if not title:
            continue
        normalized_title = normalize_text(title)
        if normalized_title in seen_titles:
            continue
        seen_titles.add(normalized_title)
        lat, lon = props.get("lat"), props.get("lon")
        if lat is None or lon is None:
            coords = feature.get("geometry", {}).get("coordinates", [])
            if len(coords) >= 2:
                lon, lat = coords[0], coords[1]
        if lat is None or lon is None:
            continue
        provider_locality = str(
            props.get("village")
            or props.get("town")
            or props.get("city")
            or props.get("municipality")
            or props.get("suburb")
            or ""
        ).strip()

        # Geoapify locality fields are useful discovery signals, but are not
        # independent proof of an attraction's locality. Preserve the raw value
        # and use a distinct provider locality as a provisional itinerary region.
        # The attraction remains marked as mapped and unverified below.
        place_region = destination_name
        if provider_locality:
            provider_locality_key = normalize_text(provider_locality)
            destination_key = normalize_text(destination_name)
            if (
                provider_locality_key
                and provider_locality_key != destination_key
            ):
                place_region = provider_locality

        # Source-backed locality correction for Ramteertha Palace near Jamkhandi.
        # Keep this narrowly scoped; do not infer localities for other places.
        if (
            normalize_text(destination_name) in ("jamkhandi", "jamakhandi")
            and normalized_title in (
                "ramatirtha palace",
                "ramteertha palace",
                "ramathirtha palace",
                "patwardhan palace",
            )
        ):
            place_region = "Ramteertha"
        categories = props.get("categories", [])
        category = classify_geoapify_place(categories)
        category_text = " ".join(str(item).lower() for item in categories)
        title_text = title.casefold()

        # Exclude obvious commercial/service records unless the name
        # identifies a named heritage or natural attraction.
        non_attraction_categories = (
            "commercial", "service.", "office.", "shop.",
            "telecom", "building.commercial",
        )
        if (
            any(marker in category_text for marker in non_attraction_categories)
            and not any(marker in title_text for marker in (
                "palace", "fort", "temple", "mandir", "basadi",
                "monument", "memorial", "museum", "heritage",
                "historic", "vrindavana", "brindavan", "samadhi",
                "waterfall", "cave", "lake", "viewpoint",
            ))
        ):
            continue

        heritage_markers = (
            "heritage", "historic", "archaeological", "museum", "monument",
            "castle", "palace", "fort", "ruins", "religion",
            "place_of_worship", "temple", "church", "mosque",
            "synagogue", "shrine", "tourism.sights",
        )

        natural_title_markers = (
            "waterfall", "falls", "cave", "beach", "viewpoint",
            "hot spring", "natural spring", "lake", "peak",
        )
        named_natural_feature = any(
            marker in title_text for marker in natural_title_markers
        )

        named_heritage_markers = (
            "temple", "mandir", "devasthana", "devastana", "devalaya",
            "vrindavana", "brindavan", "samadhi", "matha", "math",
            "mutt", "dargah", "shrine", "church", "mosque", "masjid",
            "palace", "fort", "kote", "gad", "monument", "memorial", "museum",
            "heritage", "historic", "archaeological", "basadi",
            "jain", "gurdwara", "gurudwara", "rajwada", "wada",
        )
        named_heritage_candidate = any(
            marker in title_text for marker in named_heritage_markers
        )

        # Generic civic circles are not meaningful heritage attractions by
        # themselves. Keep them only if a distinctive heritage name is present.
        generic_landmark_markers = (
            "circle", "junction", "bus stop", "roundabout",
        )
        if (
            any(marker in title_text for marker in generic_landmark_markers)
            and not any(marker in title_text for marker in (
                "palace", "fort", "monument", "memorial", "museum",
                "heritage", "historic", "archaeological", "basadi",
                "vrindavana", "brindavan", "samadhi",
            ))
        ):
            continue

        # Ranking signal only; this does not independently verify heritage.
        distinctive_heritage_markers = (
            "palace", "fort", "kote", "gad", "rajwada", "wada",
            "monument", "memorial", "museum", "heritage", "historic",
            "archaeological", "basadi", "vrindavana", "brindavan", "samadhi",
        )
        distinctive_heritage = any(
            marker in title_text for marker in distinctive_heritage_markers
        )

        if named_natural_feature:
            category = "Nature"

        general_attraction_markers = (
            "tourism.attraction",
            "tourism.sights",
            "leisure.park",
            "natural",
        )

        has_relevant_category = any(
            marker in category_text
            for marker in heritage_markers + general_attraction_markers
        )

        if (
            not has_relevant_category
            and not named_natural_feature
            and not named_heritage_candidate
        ):
            continue

        if (
            category == "Other"
            and not named_natural_feature
            and not named_heritage_candidate
        ):
            continue

        # Reject obvious commercial/service listings unless the name itself
        # identifies a recognizable attraction type.
        non_attraction_markers = (
            "telecom", "mobile store", "vodafone", "airtel",
            "jio store", "retail", "supermarket", "bank", "atm",
            "pharmacy", "hospital", "clinic", "petrol pump",
        )
        if (
            any(marker in title_text for marker in non_attraction_markers)
            and not named_natural_feature
            and not named_heritage_candidate
        ):
            continue

        # Reject unclear map labels that do not identify an actual attraction.
        if normalize_text(title) == "parwati jatti 16 2":
            continue

        # Do not treat a broad worship category as evidence of distinctive
        # heritage. Retain named temples, mosques and other religious sites.
        generic_worship_categories = (
            "religion", "building.place_of_worship",
        )
        is_generic_worship_listing = (
            any(marker in category_text for marker in generic_worship_categories)
            and not distinctive_heritage
            and not any(
                marker in title_text
                for marker in (
                    "palace", "fort", "temple complex", "heritage",
                    "historic", "monument", "memorial", "museum",
                    "basadi", "vrindavana", "brindavan", "samadhi",
                )
            )
        )

        if named_heritage_candidate and category == "Culture":
            category = "History" if distinctive_heritage else "Culture"

        coordinate_text = f"{lat}, {lon}"
        activities.append({
            "title": title,
            "location": coordinate_text,
            "latitude": float(lat),
            "longitude": float(lon),
            "category": category,
            "region": place_region,
            "provider_locality": provider_locality or None,
            "itinerary_locality_verified": (
                not provider_locality
                or normalize_text(provider_locality)
                == normalize_text(destination_name)
            ),
            "source_name": "Geoapify Places (OpenStreetMap-based map data)",
            "verification_status": "mapped_place_found_locality_and_access_not_verified",
            "source_url": f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=18/{lat}/{lon}",
            "heritage_relevance": "heritage_or_cultural_map_category" if category in ("History", "Culture") else "general_mapped_place",
            "provider_categories": categories,
            "is_generic_worship_listing": is_generic_worship_listing,
        })

    if not activities:
        return None

    # Prefer distinctive heritage landmarks, but retain named local
    # religious sites when no distinctive heritage candidate is available.
    distinctive_markers = (
        "palace", "fort", "monument", "memorial", "museum",
        "heritage", "historic", "archaeological", "basadi",
        "vrindavana", "brindavan", "samadhi",
    )

    def is_distinctive_heritage(activity):
        title = normalize_text(activity.get("title", ""))
        return any(marker in title for marker in distinctive_markers)

    strong_candidates = [
        activity for activity in activities
        if is_distinctive_heritage(activity)
    ]

    if strong_candidates:
        # Put distinctive heritage first. Retain other mapped places,
        # but cap generic worship listings so they cannot dominate results.
        distinctive = [
            activity for activity in activities
            if is_distinctive_heritage(activity)
        ]
        other_places = [
            activity for activity in activities
            if not is_distinctive_heritage(activity)
            and not activity.get("is_generic_worship_listing", False)
        ]
        generic_worship = [
            activity for activity in activities
            if activity.get("is_generic_worship_listing", False)
            and not is_distinctive_heritage(activity)
        ]
        activities = distinctive + other_places + generic_worship[:2]

    # Apply the result limit only after heritage prioritization and deduplication.
    activities = activities[:GEOAPIFY_MAX_PLACES]

    regions = {}
    for activity in activities:
        regions.setdefault(activity["region"], []).append(
            (activity["title"], activity["category"])
        )

    return {
        "name": destination_name,
        "regions": regions,
        "place_activities": activities,
    }



@lru_cache(maxsize=256)
def lookup_geoapify_attraction_coordinates(
    attraction_name: str,
    locality: str,
    api_key: str,
) -> Optional[dict]:
    """Resolve a named attraction without substituting settlement coordinates."""
    if not api_key or not attraction_name.strip() or not locality.strip():
        return None

    try:
        with httpx.Client(
            timeout=httpx.Timeout(12.0, connect=4.0),
            headers={"User-Agent": OSM_USER_AGENT},
            follow_redirects=True,
        ) as client:
            response = client.get(
                "https://api.geoapify.com/v1/geocode/search",
                params={
                    "text": f"{attraction_name}, {locality}, Karnataka, India",
                    "format": "json",
                    "limit": 5,
                    "filter": "countrycode:in",
                    "apiKey": api_key,
                },
            )
            response.raise_for_status()
            payload = response.json()

        wanted = normalize_text(attraction_name)
        results = payload.get("results", []) if isinstance(payload, dict) else []
        candidates = []

        for item in results:
            if not isinstance(item, dict):
                continue

            name = normalize_text(item.get("name") or "")
            formatted = normalize_text(item.get("formatted") or "")
            result_type = str(item.get("result_type") or "").lower()
            country = str(item.get("country") or "").lower()
            state = str(item.get("state") or "").lower()

            if result_type in {
                "city", "town", "village", "hamlet", "municipality",
                "county", "state", "country",
            }:
                continue
            if country and country != "india":
                continue
            if state and state != "karnataka":
                continue

            exact = name == wanted
            wanted_tokens = set(wanted.split())
            name_tokens = set(name.split())
            overlap = len(wanted_tokens & name_tokens) / max(1, len(wanted_tokens))

            # Require an exact named-place result; don't accept a town or
            # an unrelated result merely because Geoapify returned coordinates.
            if not exact:
                continue

            try:
                lat, lon = float(item["lat"]), float(item["lon"])
            except (KeyError, TypeError, ValueError):
                continue

            if not (
                math.isfinite(lat) and math.isfinite(lon)
                and -90 <= lat <= 90 and -180 <= lon <= 180
            ):
                continue

            candidates.append((overlap, lat, lon, item))

        if not candidates:
            print(f"[VoyageAI Geoapify] No exact named-place match for {attraction_name!r}")
            return None

        _, lat, lon, item = candidates[0]
        print(f"[VoyageAI Geoapify] Exact name match: {item.get('formatted')!r}")
        return {
            "latitude": lat,
            "longitude": lon,
            "coordinate_source": "Geoapify geocoding",
            "coordinate_match": "exact_name",
            "coordinate_result": item.get("formatted"),
        }

    except (httpx.HTTPError, ValueError, TypeError) as exc:
        print(f"[VoyageAI Geoapify] Named-place lookup failed for {attraction_name!r}: {exc}")
        return None


def lookup_geoapify_destination(destination: str) -> Optional[dict]:
    """Return Geoapify results when configured; otherwise let OSM fallback run."""
    if not GEOAPIFY_API_KEY:
        return None
    normalized_destination = " ".join(destination.strip().split())
    if not normalized_destination:
        return None
    try:
        return _lookup_geoapify_destination_cached(normalized_destination, GEOAPIFY_API_KEY)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"[VoyageAI Geoapify] Lookup failed for {normalized_destination!r}: {exc}")
        return None



# ============================================================
# ONLINE RECORD DISCOVERY (WIKIPEDIA / MEDIAWIKI)
# ============================================================

WIKIPEDIA_API_URL = os.getenv(
    "VOYAGEAI_WIKIPEDIA_API_URL", "https://en.wikipedia.org/w/api.php"
)
WIKIPEDIA_TIMEOUT = max(1.0, float(os.getenv("VOYAGEAI_WIKIPEDIA_TIMEOUT", "4")))
WIKIPEDIA_MAX_RESULTS = int(os.getenv("VOYAGEAI_WIKIPEDIA_MAX_RESULTS", "12"))
# Stop repeated requests after Wikimedia explicitly blocks this process.
WIKIPEDIA_DISABLED_FOR_PROCESS = False



def classify_wikipedia_geosearch_locality(
    place: str,
    title: str,
    excerpt: str,
    distance_m=None,
) -> dict:
    """Classify whether a heritage attraction is in or near the destination."""
    import re

    text = excerpt
    first_sentence = excerpt.split(".", 1)[0]
    destination_pattern = (
        r"\b(?:in|within)\s+"
        r"(?:(?:the\s+)?(?:town|city|village)\s+of\s+)?"
        + re.escape(place.strip())
        + r"\b"
    )

    if re.search(destination_pattern, first_sentence, re.IGNORECASE):
        return {
            "locality": place,
            "status": "destination_locality_verified",
        }

    locality_pattern = (
        r"\b(?:located|situated)\s+(?:at|in)\s+"
        r"([A-Z][A-Za-zÀ-ÿ'’.-]*"
        r"(?:\s+[A-Z][A-Za-zÀ-ÿ'’.-]*){0,3})"
    )
    locality_match = re.search(locality_pattern, text)

    near_pattern = (
        r"\b([A-Z][A-Za-zÀ-ÿ'’.-]*"
        r"(?:\s+[A-Z][A-Za-zÀ-ÿ'’.-]*){0,3})"
        r"\s+near\s+" + re.escape(place.strip()) + r"\b"
    )
    near_match = re.search(near_pattern, text, re.IGNORECASE)

    locality = (
        locality_match.group(1).strip(" ,.")
        if locality_match
        else near_match.group(1).strip(" ,.") if near_match else None
    )

    try:
        close_enough = (
            distance_m is not None and float(distance_m) <= 10000
        )
    except (TypeError, ValueError):
        close_enough = False

    explicitly_near = bool(
        re.search(
            r"\bnear\s+" + re.escape(place.strip()) + r"\b",
            text,
            re.IGNORECASE,
        )
    )

    if locality and (close_enough or explicitly_near):
        return {
            "locality": locality,
            "status": "nearby_locality_verified",
        }

    return {
        "locality": None,
        "status": "nearby_geographic_match_needs_review",
    }


def get_wikipedia_geosearch_region(
    destination: str,
    locality_name: Optional[str],
    locality_status: str,
) -> str:
    """Group verified nearby attractions under their actual locality."""
    if locality_status == "nearby_locality_verified" and locality_name:
        return locality_name
    return destination


def merge_verified_activity_locality(existing: dict, candidate: dict) -> dict:
    """Upgrade a duplicate only when its candidate has verified nearby locality evidence."""
    if candidate.get("locality_status") != "nearby_locality_verified":
        return existing

    locality = str(candidate.get("provider_locality") or "").strip()
    region = str(candidate.get("region") or "").strip()
    location = str(candidate.get("location") or "").strip()

    if not locality or not region:
        return existing

    # A destination-verified record is authoritative. A nearby-verified
    # record is authoritative only when its specific locality is present.
    existing_status = existing.get("locality_status")
    existing_locality = str(existing.get("provider_locality") or "").strip()
    if existing_status == "destination_locality_verified":
        return existing
    if existing_status == "nearby_locality_verified" and existing_locality:
        return existing

    existing["region"] = region
    existing["provider_locality"] = locality
    existing["locality_status"] = "nearby_locality_verified"

    if location:
        existing["location"] = location

    if candidate.get("distance_from_destination_m") is not None:
        existing["distance_from_destination_m"] = (
            candidate["distance_from_destination_m"]
        )

    return existing


def lookup_wikipedia_destination(destination: str) -> Optional[dict]:
    global WIKIPEDIA_DISABLED_FOR_PROCESS
    if WIKIPEDIA_DISABLED_FOR_PROCESS:
        return None

    """Discover nearby heritage sites using coordinates, not loose text matches."""
    destination = " ".join((destination or "").split())
    if not destination:
        return None

    parts = [part.strip() for part in destination.split(",") if part.strip()]
    place = parts[0] if parts else destination

    headers = {
        "User-Agent": os.getenv(
            "VOYAGEAI_WIKIPEDIA_USER_AGENT",
            "VoyageAITravelPlanner/2.7 (heritage discovery)"
        ),
        "Accept": "application/json",
    }

    heritage_words = (
        "palace", "fort", "fortification", "temple", "monument",
        "heritage", "historic", "historical", "archaeological",
        "archaeology", "museum", "shrine", "church", "mosque",
        "dargah", "basadi", "monastery", "gurdwara", "tomb",
        "mausoleum", "ruins", "stepwell", "step well", "kalyani",
        "kund", "cave", "rock shelter", "sanctuary", "memorial",
        "observatory", "samadhi", "inscription", "ancient site",
        "heritage building", "archaeological remains"
    )
    excluded_words = (
        "list of", "category:", "disambiguation", "constituency",
        "election", "census", "district", "assembly", "politician",
        "people from", "royal family", "dynasty", "kingdom",
        "administrative division", "history of"
    )

    try:
        with httpx.Client(
            timeout=WIKIPEDIA_TIMEOUT,
            headers=headers,
            follow_redirects=True,
        ) as client:
            coordinates = None

            # Resolve the actual locality, not a nearby building or project.
            # Try the entered spelling and common spelling variants.
            import re

            locality_queries = [destination]
            if place.casefold().startswith("jamkhandi"):
                locality_queries.append(
                    re.sub(r"^jamkhandi", "Jamakhandi", place, flags=re.I)
                    + (", " + ", ".join(parts[1:]) if len(parts) > 1 else "")
                )

            seen_queries = set()
            for locality_query in locality_queries:
                if locality_query.casefold() in seen_queries:
                    continue
                seen_queries.add(locality_query.casefold())

                try:
                    response = client.get(
                        "https://nominatim.openstreetmap.org/search",
                        params={
                            "q": locality_query,
                            "format": "jsonv2",
                            "limit": 10,
                            "addressdetails": 1,
                        },
                    )
                    response.raise_for_status()
                    results = response.json()
                except (httpx.HTTPError, ValueError, TypeError):
                    continue

                place_norm = normalize_text(place)
                locality_name = normalize_text(locality_query.split(",")[0])
                candidates = []

                for item in results:
                    address = item.get("address", {})
                    name_norm = normalize_text(item.get("name", ""))

                    locality_values = {
                        normalize_text(address.get(key, ""))
                        for key in (
                            "village", "town", "city", "municipality",
                            "hamlet"
                        )
                        if address.get(key)
                    }

                    # Match the locality component, not the full address.
                    # Accept common spelling variants only for actual
                    # locality features, never for nearby infrastructure.
                    locality_match = (
                        locality_name in locality_values
                        or locality_name == name_norm
                    )

                    if not locality_match:
                        continue

                    item_type = str(item.get("type", "")).casefold()
                    item_class = str(item.get("class", "")).casefold()
                    address_type = str(item.get("addresstype", "")).casefold()

                    locality_feature = (
                        address_type in {
                            "town", "city", "village", "municipality", "hamlet"
                        }
                        or item_type in {
                            "town", "city", "village", "municipality", "hamlet"
                        }
                        or (
                            item_class == "place"
                            and item_type in {
                                "town", "city", "village", "municipality", "hamlet"
                            }
                        )
                    )

                    if locality_feature:
                        candidates.append(item)

                if candidates:
                    # Nominatim relevance order is preserved among valid
                    # locality features; unrelated infrastructure is excluded.
                    selected = candidates[0]
                    coordinates = (
                        float(selected["lat"]),
                        float(selected["lon"]),
                    )
                    print(
                        f"[VoyageAI Wikipedia] Resolved locality "
                        f"{locality_query!r} to {selected.get('display_name')!r}"
                    )
                    break

            # If geocoding is unavailable, try coordinates attached to the
            # town's own Wikipedia page. Do not guess coordinates.
            if coordinates is None:
                response = client.get(
                    WIKIPEDIA_API_URL,
                    params={
                        "action": "query",
                        "list": "search",
                        "srsearch": f'intitle:"{place}"',
                        "srnamespace": 0,
                        "srlimit": 8,
                        "format": "json",
                        "utf8": 1,
                    },
                )
                response.raise_for_status()
                search_items = response.json().get("query", {}).get("search", [])
                place_norm = normalize_text(place)

                pageid = next(
                    (
                        item["pageid"]
                        for item in search_items
                        if normalize_text(item.get("title", "")) == place_norm
                    ),
                    None,
                )

                if pageid:
                    response = client.get(
                        WIKIPEDIA_API_URL,
                        params={
                            "action": "query",
                            "pageids": pageid,
                            "prop": "coordinates",
                            "format": "json",
                            "utf8": 1,
                        },
                    )
                    response.raise_for_status()
                    pages = response.json().get("query", {}).get("pages", {})
                    page = next(iter(pages.values()), {})
                    coords = page.get("coordinates", [])
                    if coords:
                        coordinates = (
                            float(coords[0]["lat"]),
                            float(coords[0]["lon"]),
                        )

            if coordinates is None:
                print(
                    f"[VoyageAI Wikipedia] Could not resolve coordinates "
                    f"for {destination!r}; refusing unverified text matches."
                )
                return None

            lat, lon = coordinates

            # MediaWiki GeoSearch returns articles with coordinates near the
            # resolved town centre. Radius is capped at 10 km to limit drift.
            response = client.get(
                WIKIPEDIA_API_URL,
                params={
                    "action": "query",
                    "list": "geosearch",
                    "gscoord": f"{lat}|{lon}",
                    "gsradius": 10000,
                    "gsnamespace": 0,
                    "gslimit": 50,
                    "format": "json",
                    "utf8": 1,
                },
            )
            response.raise_for_status()
            nearby = response.json().get("query", {}).get("geosearch", [])

            if not nearby:
                return None

            pageids = "|".join(str(item["pageid"]) for item in nearby)
            response = client.get(
                WIKIPEDIA_API_URL,
                params={
                    "action": "query",
                    "pageids": pageids,
                    "prop": "extracts|info",
                    "exintro": 1,
                    "explaintext": 1,
                    "inprop": "url",
                    "exchars": 1200,
                    "format": "json",
                    "utf8": 1,
                },
            )
            response.raise_for_status()
            pages = response.json().get("query", {}).get("pages", {})

            activities = []
            seen = set()
            regions = {}

            for nearby_item in nearby:
                page = pages.get(str(nearby_item["pageid"]), {})
                title = " ".join(str(page.get("title", "")).split()).strip()
                title_norm = normalize_text(title)
                excerpt = " ".join(str(page.get("extract", "")).split())

                if not title or not excerpt:
                    continue

                # The destination's own encyclopedia article is not an
                # individual attraction.
                if normalize_text(title) == normalize_text(place):
                    continue

                if any(word in title_norm for word in excluded_words):
                    continue

                # Reject articles about ordinary settlements and geographic
                # areas. A nearby Wikipedia coordinate is not proof of a
                # heritage attraction.
                first_sentence = excerpt.split(".", 1)[0]
                first_norm = normalize_text(first_sentence)

                settlement_phrases = (
                    " is a village", " is a town", " is a city",
                    " is a hamlet", " is a suburb", " is a locality",
                    " is a census town", " is a settlement",
                    " is a taluk", " is a tehsil", " is a district",
                    " is a municipality", " is an administrative",
                )
                if any(phrase in first_norm for phrase in settlement_phrases):
                    continue

                evidence = title_norm + " " + normalize_text(excerpt)

                # A result must identify the article subject itself as a
                # heritage place, not merely mention a temple or fort nearby.
                attraction_terms = (
                    "palace", "fort", "temple", "monument", "heritage site",
                    "historic building", "historical building",
                    "historic site", "historical site",
                    "archaeological site", "archaeological remains",
                    "museum", "shrine", "church", "mosque", "dargah",
                    "basadi", "monastery", "gurdwara", "tomb", "mausoleum",
                    "ruins", "stepwell", "step well", "kalyani", "kund",
                    "cave temple", "rock shelter", "memorial", "observatory",
                    "samadhi", "historic gateway", "ancient monument",
                )
                title_identifies_attraction = any(
                    term in title_norm for term in attraction_terms
                )

                # If the title does not identify the attraction, require the
                # opening sentence to describe the subject as that attraction.
                first_sentence_identifies_attraction = any(
                    term in first_norm
                    and any(cue in first_norm for cue in (
                        " is a ", " is an ", " was a ", " was an ",
                        " is the ", " was the ",
                    ))
                    for term in attraction_terms
                )

                if not (
                    title_identifies_attraction
                    or first_sentence_identifies_attraction
                ):
                    continue

                if not any(word in evidence for word in heritage_words):
                    continue

                key = normalize_text(title)
                if key in seen:
                    continue
                seen.add(key)

                category = (
                    "History"
                    if any(word in evidence for word in (
                        "palace", "fort", "monument", "historic",
                        "archaeolog", "museum", "tomb", "mausoleum",
                        "ruins", "heritage"
                    ))
                    else "Culture"
                )

                site_lat = nearby_item.get("lat")
                site_lon = nearby_item.get("lon")
                location = destination
                if site_lat is not None and site_lon is not None:
                    location = (
                        f"Near {destination} "
                        f"({float(site_lat):.5f}, {float(site_lon):.5f})"
                    )

                locality_result = classify_wikipedia_geosearch_locality(
                    place=place,
                    title=title,
                    excerpt=excerpt,
                    distance_m=nearby_item.get("dist"),
                )
                locality_name = locality_result["locality"]
                locality_status = locality_result["status"]

                if locality_status == "destination_locality_verified":
                    heritage_classification = (
                        "destination_locality_verified_named_heritage_attraction"
                    )
                    display_location = destination
                elif locality_status == "nearby_locality_verified":
                    heritage_classification = (
                        "nearby_locality_verified_named_heritage_attraction"
                    )
                    display_location = f"{locality_name} (near {destination})"
                else:
                    heritage_classification = (
                        "nearby_geographic_match_needs_review"
                    )
                    display_location = f"Locality unverified near {destination}"

                activity_region = get_wikipedia_geosearch_region(
                    destination,
                    locality_name,
                    locality_status,
                )

                activity = {
                    "title": title,
                    "location": display_location,
                    "provider_locality": locality_name,
                    "locality_status": locality_status,
                    "distance_from_destination_m": nearby_item.get("dist"),
                    "category": category,
                    "region": activity_region,
                    "source_name": "Wikipedia GeoSearch",
                    "source_url": page.get(
                        "fullurl",
                        "https://en.wikipedia.org/wiki/"
                        + title.replace(" ", "_"),
                    ),
                    "source_excerpt": excerpt[:500],
                    "heritage_relevance": heritage_classification,
                    "verification_status": (
                        "geosearch_identity_and_locality_verified_access_unverified"
                        if locality_status != "nearby_geographic_match_needs_review"
                        else "geosearch_locality_needs_review_access_unverified"
                    ),
                    "access_note": (
                        f"Wikipedia identifies this named heritage attraction "
                        f"in {display_location}. Public access, opening hours, "
                        "and visitor entry have not been verified. Confirm "
                        "access locally before visiting."
                    ),
                    "entry_fee_status": "unknown_not_verified",
                    "estimated_entry_fee_per_person": 0,
                }
                activities.append(activity)
                regions.setdefault(activity_region, []).append((title, category))

            if not activities:
                return None

            return {
                "name": destination,
                "regions": regions,
                "place_activities": activities[:WIKIPEDIA_MAX_RESULTS],
            }

    except httpx.HTTPStatusError as exc:
        if exc.response is not None and exc.response.status_code == 403:
            WIKIPEDIA_DISABLED_FOR_PROCESS = True
            print(
                "[VoyageAI Wikipedia] HTTP 403 received; disabling "
                "Wikipedia requests until the backend restarts."
            )
        else:
            print(
                f"[VoyageAI Wikipedia] Geographic lookup failed for "
                f"{destination!r}: {exc}"
            )
        return None
    except (
        httpx.HTTPError, ValueError, KeyError, TypeError,
        json.JSONDecodeError
    ) as exc:
        print(
            f"[VoyageAI Wikipedia] Geographic lookup failed for "
            f"{destination!r}: {exc}"
        )
        return None

def lookup_wikipedia_heritage_search(destination: str) -> Optional[dict]:
    """Find source-linked heritage articles by title and text, without guessing coordinates."""
    global WIKIPEDIA_DISABLED_FOR_PROCESS

    if WIKIPEDIA_DISABLED_FOR_PROCESS:
        return None

    destination = " ".join((destination or "").split())
    if not destination:
        return None

    place = destination.split(",", 1)[0].strip()
    heritage_terms = (
        "palace", "fort", "temple", "basadi", "kalyani", "stepwell",
        "monument", "heritage", "historic", "archaeological", "museum",
        "shrine", "dargah", "church", "mosque", "gurdwara", "tomb",
        "mausoleum", "ruins", "inscription", "samadhi", "cave temple",
    )
    excluded_terms = (
        "list of", "disambiguation", "constituency", "election",
        "politician", "census", "district", "administrative division",
        "history of",
    )

    headers = {
        "User-Agent": os.getenv(
            "VOYAGEAI_WIKIPEDIA_USER_AGENT",
            "VoyageAITravelPlanner/2.7 (heritage discovery)",
        ),
        "Accept": "application/json",
    }

    activities = []
    seen = set()

    try:
        with httpx.Client(
            timeout=WIKIPEDIA_TIMEOUT,
            headers=headers,
            follow_redirects=True,
        ) as client:
            for term in heritage_terms:
                if len(activities) >= WIKIPEDIA_MAX_RESULTS:
                    break

                response = client.get(
                    WIKIPEDIA_API_URL,
                    params={
                        "action": "query",
                        "list": "search",
                        "srsearch": f'"{place}" {term}',
                        "srnamespace": 0,
                        "srlimit": 5,
                        "format": "json",
                        "utf8": 1,
                    },
                )
                response.raise_for_status()
                items = response.json().get("query", {}).get("search", [])
                if not isinstance(items, list):
                    continue

                for item in items:
                    title = " ".join(str(item.get("title", "")).split()).strip()
                    title_norm = normalize_text(title)
                    title_without_source = re.sub(
                        r"\s*[-–—]\s*wikipedia\s*$", "",
                        title, flags=re.IGNORECASE,
                    ).strip()
                    if normalize_text(title_without_source) == normalize_text(place):
                        continue
                    snippet = re.sub(
                        r"<[^>]+>", " ",
                        str(item.get("snippet", "")),
                    )
                    snippet = " ".join(snippet.split())
                    evidence = normalize_text(title + " " + snippet)

                    if not title or title_norm in seen:
                        continue
                    if not is_plausible_attraction_title(title):
                        continue
                    if any(word in title_norm for word in excluded_terms):
                        continue
                    if not any(word in title_norm for word in heritage_terms):
                        continue
                    if not any(word in evidence for word in heritage_terms):
                        continue

                    # A keyword-search match is not proof of locality.
                    # Require the destination in the title or an explicit
                    # location phrase in the article snippet.
                    place_key = normalize_text(place)
                    locality_in_title = bool(
                        place_key and place_key in title_norm
                    )
                    locality_in_snippet = bool(
                        place_key and re.search(
                            r"\\b(?:in|near|at|within|around|outside)\\s+"
                            + re.escape(place_key) + r"\\b",
                            normalize_text(snippet),
                        )
                    )
                    if not (locality_in_title or locality_in_snippet):
                        continue

                    seen.add(title_norm)
                    page_url = (
                        "https://en.wikipedia.org/wiki/"
                        + title.replace(" ", "_")
                    )
                    category = (
                        "History"
                        if any(word in evidence for word in (
                            "palace", "fort", "monument", "historic",
                            "archaeological", "museum", "tomb", "ruins",
                            "heritage", "inscription",
                        ))
                        else "Culture"
                    )
                    activities.append({
                        "title": title,
                        # Keep this candidate review-only. The search
                        # snippet suggests locality but does not independently
                        # verify the attraction's exact location.
                        "location": None,
                        "category": category,
                        "region": "Locality unverified",
                        "source_name": "Wikipedia keyword search",
                        "source_url": page_url,
                        "source_excerpt": snippet[:500],
                        "heritage_relevance": "heritage_keyword_match_needs_review",
                        "verification_status": (
                            "article_found_coordinates_and_public_access_"
                            "not_verified"
                        ),
                        "entry_fee_status": "unknown_not_verified",
                        "estimated_entry_fee_per_person": 0,
                    })

                    if len(activities) >= WIKIPEDIA_MAX_RESULTS:
                        break

    except httpx.HTTPStatusError as exc:
        if exc.response is not None and exc.response.status_code == 403:
            WIKIPEDIA_DISABLED_FOR_PROCESS = True
        print(
            f"[VoyageAI Wikipedia] Heritage keyword search failed for "
            f"{destination!r}: {exc}"
        )
        return None
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        print(
            f"[VoyageAI Wikipedia] Heritage keyword search failed for "
            f"{destination!r}: {exc}"
        )
        return None

    if not activities:
        return None

    return {
        "name": destination,
        "regions": {
            "Locality unverified": [
                (item["title"], item["category"])
                for item in activities
            ]
        },
        "place_activities": activities,
    }




def lookup_bing_heritage_search(destination: str) -> Optional[dict]:
    """Discover named heritage candidates from several web search queries."""
    from urllib.parse import urlparse, parse_qs
    from base64 import urlsafe_b64decode
    from html import unescape

    destination = " ".join((destination or "").split())
    if not destination:
        return None

    parts = [p.strip() for p in destination.split(",") if p.strip()]
    place = parts[0]
    state = next(
        (p for p in parts[1:] if p.casefold() in (
            "karnataka", "maharashtra", "goa", "kerala", "tamil nadu",
            "andhra pradesh", "telangana",
        )),
        parts[-1] if len(parts) > 1 else "",
    )

    # Search the requested destination first. Then search for nearby
    # settlements mentioned by source-backed results; never invent settlement
    # names or coordinates.
    search_targets = [(place, True)]
    queries = [
        f'"{place}" {state} heritage temple palace fort',
        f'"{place}" historical monuments archaeological sites',
        f'"{place}" old temples shrines local history',
        f'"{place}" {state} heritage conservation',
        f'"{place}" district gazetteer history monuments',
        f'"{place}" inscriptions ancient temples architecture',
        f'"{place}" village heritage historic buildings',
        f'"{place}" traditional sites local history',
        f'site:asi.nic.in "{place}"',
        f'site:gov.in "{place}" heritage temple',
        f'site:nic.in "{place}" historical temple',
        f'"{place}" {state} temple palace fort history',
    ]

    heritage_markers = (
        "palace", "temple", "fort", "heritage", "monument",
        "archaeological", "historic", "historical", "ruins",
        "shrine", "church", "mosque", "dargah", "tomb",
        "stepwell", "baoli", "mandir", "matha", "mutt",
        "ghat", "killa", "mahal", "basadi", "waterfall",
        "cave", "lake", "hot spring", "hill fort",
    )
    blocked_domains = (
        "youtube.com", "youtu.be", "facebook.com", "instagram.com",
        "tiktok.com", "pinterest.com", "reddit.com", "quora.com",
        "x.com", "twitter.com", "tripadvisor.com",
        "xvideos.com", "xhamster.com", "pornhub.com", "xnxx.com",
        "redtube.com", "youporn.com", "spankbang.com",
    )
    official_domains = (
        "incredibleindia.gov.in", "asi.nic.in", "tourism.gov.in",
    )

    def clean_html(value: str) -> str:
        value = re.sub(r"<[^>]+>", " ", value)
        return re.sub(r"\s+", " ", unescape(value)).strip()

    def canonical_url(href: str) -> Optional[str]:
        href = unescape(href.strip())
        if href.startswith("//"):
            href = "https:" + href

        parsed = urlparse(href)
        if parsed.hostname and parsed.hostname.lower().endswith("bing.com"):
            encoded = parse_qs(parsed.query).get("u", [""])[0]
            if not encoded.startswith("a1"):
                return None
            try:
                payload = encoded[2:]
                payload += "=" * (-len(payload) % 4)
                decoded = urlsafe_b64decode(payload).decode("utf-8")
                if decoded.startswith(("https://", "http://")):
                    href = decoded
            except (ValueError, UnicodeDecodeError):
                return None

        parsed = urlparse(href)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            return None
        if parsed.hostname.lower().endswith("bing.com"):
            return None
        return href

    # Nearby settlements must be named by actual search results.
    # Keep the existing strict locality filter; never infer coordinates.
    nearby_queries = [
        f'"{place}" nearby villages historic temples heritage {state}',
        f'"{place}" surrounding villages ancient temples monuments {state}',
        f'"{place}" taluk villages heritage palace temple {state}',
        f'"{place}" nearby historical places official tourism {state}',
    ]
    queries = list(dict.fromkeys(queries + nearby_queries))

    candidates = {}
    for query in queries:
        try:
            response = httpx.get(
                "https://www.bing.com/search",
                params={"q": query, "count": 10},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=8,
                follow_redirects=True,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            print(f"[VoyageAI Bing] Query failed for {place!r}: {exc}")
            continue

        blocks = re.findall(
            r'<li\b[^>]*class=["\\\'][^"\\\']*\bb_algo\b[^"\\\']*["\\\'][^>]*>.*?</li>',
            response.text,
            flags=re.IGNORECASE | re.DOTALL,
        )

        for block in blocks:
            heading = re.search(
                r"<h2\b[^>]*>\s*<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
                block,
                flags=re.IGNORECASE | re.DOTALL,
            )
            if not heading:
                continue

            title = clean_html(heading.group(2))
            title_key = normalize_text(title)
            if not title:
                continue

            snippet_match = re.search(
                r"<p\b[^>]*>(.*?)</p>",
                block,
                flags=re.IGNORECASE | re.DOTALL,
            )
            snippet = clean_html(snippet_match.group(1)) if snippet_match else ""
            context = normalize_text(f"{title} {snippet}")

            # Require a named heritage/natural feature, not just a general
            # tourism page mentioning the destination.
            if not any(marker in context for marker in heritage_markers):
                continue

            source_url = canonical_url(heading.group(1))
            if not source_url:
                continue

            hostname = (urlparse(source_url).hostname or "").lower()
            if hostname.startswith("www."):
                hostname = hostname[4:]

            if any(
                hostname == domain or hostname.endswith("." + domain)
                for domain in blocked_domains
            ):
                continue

            # Require the locality in the attraction title, or a clear
            # location phrase in the result context. A passing mention of
            # the town (for example, in a district overview) is insufficient.
            normalized_place = normalize_text(place)
            normalized_title = normalize_text(title)
            locality_in_title = bool(
                normalized_place
                and normalized_place in normalized_title
            )
            locality_in_location_phrase = bool(
                normalized_place
                and re.search(
                    r"\\b(?:in|near|at|within|around|outside)\\s+"
                    + re.escape(normalized_place)
                    + r"\\b",
                    context,
                )
            )
            locality_match = (
                locality_in_title or locality_in_location_phrase
            )

            is_official = (
                hostname.endswith((".gov.in", ".nic.in"))
                or any(
                    hostname == domain or hostname.endswith("." + domain)
                    for domain in official_domains
                )
            )

            title_lower = title.casefold()

            # Reject institutions and administrative pages that are not
            # themselves named heritage attractions.
            non_attraction_markers = (
                "university", "college", "school", "admissions",
                "academic calendar", "examination results",
                "department of", "government office",
            )
            if any(marker in title_lower for marker in non_attraction_markers):
                continue

            # Every candidate must explicitly match the requested locality.
            # An official domain alone does not prove that a result is local.
            if not locality_match:
                continue

            if is_official:
                source_name = f"Government or tourism source ({hostname})"
                verification_status = (
                    "government_or_tourism_search_result_found_access_not_verified"
                )
            else:
                source_name = f"Web search result ({hostname})"
                verification_status = (
                    "search_result_found_locality_and_access_not_verified"
                )

            # Do not treat general destination guides as individual attractions.
            generic_page_markers = (
                "hidden gem", "tourism:", "travel guide",
                "all you need to know", "things to do",
                "places to visit", "tourist attractions",
                "wikipedia", "heritage site",
                "architectural wonder", "travel blog",
                "history of",
            )
            if any(marker in title_lower for marker in generic_page_markers):
                continue

            if any(word in title_lower for word in (
                "waterfall", "falls", "cave", "lake", "hot spring",
            )):
                category = "Nature"
            elif any(word in title_lower for word in (
                "temple", "shrine", "church", "mosque", "dargah",
                "mandir", "matha", "mutt", "basadi",
            )):
                category = "Culture"
            else:
                category = "History"

            # Deduplicate identical URLs across all query variations.
            candidates.setdefault(source_url, {
                "title": title,
                "category": category,
                "region": place,
                "location": destination,
                "source_name": source_name,
                "source_url": source_url,
                "heritage_relevance": "heritage_candidate_discovered_by_web_search",
                "verification_status": verification_status,
                "entry_fee_status": "unknown_not_verified",
                "estimated_entry_fee_per_person": 0,
            })

            if len(candidates) >= 12:
                break

        if len(candidates) >= 12:
            break

    activities = list(candidates.values())
    if not activities:
        print(f"[VoyageAI Bing] No qualifying heritage results for {destination!r}")
        return None

    print(
        f"[VoyageAI Bing] Found {len(activities)} source-linked candidates "
        f"for {destination!r}"
    )
    regions = {}
    for activity in activities:
        regions.setdefault(activity["region"], []).append(
            (activity["title"], activity["category"])
        )

    return {
        "name": place,
        "regions": regions,
        "place_activities": activities,
    }


def lookup_official_local_records(destination: str) -> Optional[dict]:
    """Return a small, source-linked fallback for Jamkhandi when public APIs fail.

    These are records named by Government of India/Karnataka sources, not a
    claim that exact coordinates, access, opening hours, routes, or entry fees
    have been verified. Keep the dataset narrow and never invent coordinates.
    """
    destination_place = normalize_text(
        (destination or "").split(",", 1)[0]
    )
    jamkhandi_aliases = ("jamkhandi", "jamakhandi", "jambukhanagari")
    is_jamkhandi = destination_place in jamkhandi_aliases
    is_savalagi = destination_place == "savalagi"

    # Match the requested place, not a parent taluk mentioned later.
    if not (is_jamkhandi or is_savalagi):
        return None

    records = [
        {
            "title": "Ramteertha Palace (Patwardhan Palace)",
            "category": "History",
            "region": "Ramteertha",
            "location": "Ramteertha, Jamkhandi taluk, Karnataka, India",
            "source_name": "Karnataka Varthe (Government of Karnataka)",
            "source_url": "https://varthe.karnataka.gov.in/newsdetails/690e4087f0ba568fff59f7bb",
            "heritage_relevance": "named_historic_building_in_government_source",
            "verification_status": "government_source_found_access_not_verified",
            "entry_fee_status": "unknown_not_verified",
            "estimated_entry_fee_per_person": None,
            # Keep coordinates unset until the exact attraction location is
            # verified through a sufficiently reliable, direct source.
            "latitude": None,
            "longitude": None,
            "coordinate_status": "not_verified_no_coordinates_assigned",
        },
        {
            "title": "Jambukeswara Temple",
            "category": "Culture",
            "region": "Jamkhandi",
            "location": "Jamkhandi, Karnataka, India",
            "source_name": "Incredible India (Government of India tourism portal)",
            "source_url": "https://www.incredibleindia.gov.in/en/karnataka/vijayapura/jamkhandi",
            "heritage_relevance": "named_as_jamkhandi_heritage_on_government_tourism_page",
            "verification_status": "needs_review_attraction_identity_and_exact_location_not_verified",
            "location_precision": "town_level_only",
            "coordinate_status": "not_verified_no_coordinates_assigned",
            "entry_fee_status": "unknown_not_verified",
            "estimated_entry_fee_per_person": None,
        },
        {
            "title": "Melgiri Kemp Lingeshwara Temple",
            "category": "Culture",
            "region": "Jamkhandi",
            "location": "Jamkhandi, Karnataka, India",
            "source_name": "Incredible India (Government of India tourism portal)",
            "source_url": "https://www.incredibleindia.gov.in/en/karnataka/vijayapura/jamkhandi",
            "heritage_relevance": "named_as_jamkhandi_heritage_on_government_tourism_page",
            "verification_status": "needs_review_attraction_identity_and_exact_location_not_verified",
            "location_precision": "town_level_only",
            "coordinate_status": "not_verified_no_coordinates_assigned",
            "entry_fee_status": "unknown_not_verified",
            "estimated_entry_fee_per_person": None,
        },
        {
            "title": "Someshwara Temple, Savalagi",
            "category": "Culture",
            "region": "Savalagi, Jamkhandi taluk",
            "location": "Savalagi, Jamkhandi taluk, Karnataka, India",
            "source_name": "Karnataka Varthe (Government of Karnataka)",
            "source_url": "https://varthe.karnataka.gov.in/newsdetails/690e4087f0ba568fff59f7bb",
            "heritage_relevance": "named_temple_in_government_source_near_destination",
            "verification_status": "government_source_found_exact_location_and_access_check_needed",
            "entry_fee_status": "unknown_not_verified",
            "estimated_entry_fee_per_person": None,
        },
    ]
    # Enrich official records only when Geoapify identifies the exact
    # attraction name. Never substitute coordinates for another town or temple.
    if GEOAPIFY_API_KEY:
        for record in records:
            result = lookup_geoapify_attraction_coordinates(
                record["title"],
                record["region"] if record["region"] != "Jamkhandi"
                else "Jamkhandi",
                GEOAPIFY_API_KEY,
            )
            if (
                result
                and result.get("coordinate_match") == "exact_name"
                and record.get("latitude") is None
                and record.get("longitude") is None
            ):
                record["latitude"] = result["latitude"]
                record["longitude"] = result["longitude"]
                record["coordinate_source"] = result["coordinate_source"]
                record["coordinate_match"] = result["coordinate_match"]
                record["coordinate_result"] = result.get("coordinate_result")
                record["coordinate_status"] = (
                    "provider_exact_name_match_access_not_verified"
                )
                record["coordinate_source_url"] = (
                    "https://www.geoapify.com/"
                )

    # For Savalagi, include only records explicitly associated with Savalagi.
    if is_savalagi:
        records = [
            record for record in records
            if "savalagi" in normalize_text(
                f"{record.get('title', '')} "
                f"{record.get('region', '')} "
                f"{record.get('location', '')}"
            ).split()
        ]
        if not records:
            return None
    elif is_jamkhandi:
        # Keep the Jamkhandi-town fallback limited to its three named records.
        # Savalagi is a separate nearby village and is returned only when it
        # is the requested destination, never silently mixed into Jamkhandi.
        records = [
            record for record in records
            if "savalagi" not in normalize_text(
                f"{record.get('title', '')} "
                f"{record.get('region', '')} "
                f"{record.get('location', '')}"
            ).split()
        ]

    # Group records by region.
    regions = {}
    for record in records:
        region_name = record["region"]
        regions.setdefault(region_name, []).append((record["title"], record["category"]))

    return {
        "name": "Jamkhandi",
        "regions": regions,
        "place_activities": records,
    }


def classify_osm_place(tags: dict) -> str:
    """Map OpenStreetMap tags to VoyageAI's existing categories."""
    tourism = tags.get("tourism", "")
    historic = tags.get("historic", "")
    natural = tags.get("natural", "")
    leisure = tags.get("leisure", "")
    amenity = tags.get("amenity", "")

    if tourism in {"museum", "gallery", "artwork"}:
        return "Culture" if tourism != "museum" else "History"
    if historic:
        return "History"
    if natural in {"beach", "water", "wood", "peak", "cave"}:
        return "Nature"
    if leisure in {"park", "garden", "nature_reserve"}:
        return "Nature"
    if tags.get("shop"):
        return "Shopping"
    if amenity in {"restaurant", "cafe", "food_court", "fast_food"}:
        return "Food"
    if tourism in {"viewpoint", "attraction", "zoo", "theme_park"}:
        return "Nature" if tourism == "viewpoint" else "Culture"
    if amenity == "place_of_worship":
        return "Culture"
    return "Culture"


def _request_with_retries(
    client: httpx.Client,
    method: str,
    url: str,
    **kwargs,
) -> httpx.Response:
    """Retry temporary HTTP/network failures with short exponential backoff."""
    last_error = None
    retryable_statuses = {408, 429, 500, 502, 503, 504}

    for attempt in range(OSM_RETRY_ATTEMPTS):
        try:
            response = client.request(method, url, **kwargs)
            if response.status_code not in retryable_statuses:
                response.raise_for_status()
                return response
            last_error = httpx.HTTPStatusError(
                f"Temporary OSM service response: HTTP {response.status_code}",
                request=response.request,
                response=response,
            )
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            last_error = exc
        except httpx.HTTPStatusError as exc:
            # Do not retry ordinary client errors such as malformed requests.
            if exc.response.status_code not in retryable_statuses:
                raise
            last_error = exc

        if attempt < OSM_RETRY_ATTEMPTS - 1:
            time.sleep(OSM_RETRY_BASE_DELAY * (2 ** attempt))

    if last_error is not None:
        raise last_error
    raise httpx.HTTPError("OpenStreetMap request failed without a response.")


@lru_cache(maxsize=128)
def _lookup_osm_destination_cached(normalized_destination: str) -> Optional[dict]:
    """Cache successful lookups only; callers must not cache failures."""
    headers = {"User-Agent": OSM_USER_AGENT}
    with httpx.Client(
        timeout=OSM_REQUEST_TIMEOUT,
        headers=headers,
        follow_redirects=True,
    ) as client:
        try:
            geo_results = []
            destination_queries = [normalized_destination]

            # When a specific POI is supplied with its locality, try the
            # containing locality before falling back to broader geography.
            # Example: "Temple, Savalagi, Karnataka, India" ->
            # "Savalagi, Karnataka, India".
            parts = [
                part.strip()
                for part in normalized_destination.split(",")
                if part.strip()
            ]

            if len(parts) > 1:
                for index in range(1, len(parts) - 1):
                    destination_queries.append(
                        ", ".join(parts[index:])
                    )
            else:
                first_part = parts[0] if parts else ""
                if first_part:
                    destination_queries.append(
                        f"{first_part}, Karnataka, India"
                    )

            # Support the alternate spelling of Jamkhandi.
            if any("jamkhandi" in query.lower()
                   for query in destination_queries):
                destination_queries.append("Jamakhandi, Karnataka, India")

            place = None
            for destination_query in dict.fromkeys(destination_queries):
                geo_response = _request_with_retries(
                    client,
                    "GET",
                    NOMINATIM_URL,
                    params={
                        "q": destination_query,
                        "format": "jsonv2",
                        "limit": 5,
                        "addressdetails": 1,
                        "featureType": "settlement",
                        "countrycodes": "in",
                    },
                )
                candidate_results = geo_response.json()
                if isinstance(candidate_results, list):
                    geo_results.extend(candidate_results)

                place = select_destination_geocode(
                    geo_results, normalized_destination
                )
                if place is not None:
                    break

        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            print(
                f"[VoyageAI OSM] Nominatim request failed for "
                f"{normalized_destination!r}: {exc}"
            )
            raise

        if place is None:
            print(
                f"[VoyageAI OSM] No suitable destination geocode for "
                f"{normalized_destination!r}"
            )
            return None

        latitude = float(place["lat"])
        longitude = float(place["lon"])
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            return None

        radius = OSM_RADIUS_METERS
        query = f"""
        [out:json][timeout:8];
        (
          nwr(around:{radius},{latitude},{longitude})["name"]["tourism"];
          nwr(around:{radius},{latitude},{longitude})["historic"];
          nwr(around:{radius},{latitude},{longitude})["heritage"];
          nwr(around:{radius},{latitude},{longitude})["building"~"temple|church|mosque|monastery|shrine|palace|castle"];
          nwr(around:{radius},{latitude},{longitude})["amenity"="place_of_worship"];
          nwr(around:{radius},{latitude},{longitude})["leisure"~"park|garden|nature_reserve|water_park"];
          nwr(around:{radius},{latitude},{longitude})["natural"~"waterfall|beach|peak|cave|hot_spring|spring"];
          nwr(around:{radius},{latitude},{longitude})["waterway"~"waterfall"];
          nwr(around:{radius},{latitude},{longitude})["amenity"~"place_of_worship|museum|arts_centre|theatre"];
          nwr(around:{radius},{latitude},{longitude})["shop"~"mall|marketplace"];
          nwr(around:{radius},{latitude},{longitude})["man_made"~"tower|lighthouse"];
          nwr(around:{radius},{latitude},{longitude})["route"="hiking"];
        );
        out center tags {OSM_MAX_PLACES * 3};
        """
        places_response = None
        last_overpass_error = None
        # Try the configured endpoint first, then a small list of public mirrors.
        # Only fail over for temporary/network problems; do not mask a bad query
        # or other ordinary client-side 4xx response.
        for endpoint in (OVERPASS_URL, *OVERPASS_FALLBACK_URLS):
            try:
                places_response = _request_with_retries(
                    client,
                    "GET",
                    endpoint,
                    params={"data": query},
                )
                print(f"[VoyageAI OSM] Overpass lookup succeeded using {endpoint}")
                break
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                last_overpass_error = exc
                print(f"[VoyageAI OSM] Network failure at {endpoint!r}: {exc}")
            except httpx.HTTPStatusError as exc:
                last_overpass_error = exc
                if exc.response.status_code not in {408, 429, 500, 502, 503, 504}:
                    raise
                print(f"[VoyageAI OSM] Temporary HTTP {exc.response.status_code} at {endpoint!r}; trying another endpoint if available.")
            except (ValueError, KeyError, TypeError) as exc:
                last_overpass_error = exc
                raise
        if places_response is None:
            print(
                f"[VoyageAI OSM] All Overpass endpoints failed for "
                f"{normalized_destination!r}: {last_overpass_error}"
            )

            # Fallback for an explicitly named heritage site.
            # Do not turn a town name into a fabricated attraction.
            heritage_words = (
                "temple", "palace", "fort", "monument", "heritage",
                "church", "mosque", "shrine", "castle", "mosque",
                "museum", "stepwell", "cenotaph", "archaeological site",
            )
            requested_name = normalized_destination.split(",")[0].strip()
            requested_key = normalize_text(requested_name)

            if any(word in normalized_destination.lower() for word in heritage_words):
                try:
                    direct_response = _request_with_retries(
                        client,
                        "GET",
                        NOMINATIM_URL,
                        params={
                            "q": normalized_destination,
                            "format": "jsonv2",
                            "limit": 5,
                            "addressdetails": 1,
                            "countrycodes": "in",
                        },
                    )
                    direct_results = direct_response.json()
                    if isinstance(direct_results, list):
                        for result in direct_results:
                            if not isinstance(result, dict):
                                continue

                            result_name = str(result.get("name") or "").strip()
                            if not result_name:
                                continue

                            result_key = normalize_text(result_name)
                            if not (
                                requested_key in result_key
                                or result_key in requested_key
                            ):
                                continue

                            try:
                                result_lat = float(result["lat"])
                                result_lon = float(result["lon"])
                            except (KeyError, TypeError, ValueError):
                                continue

                            if not (
                                -90 <= result_lat <= 90
                                and -180 <= result_lon <= 180
                            ):
                                continue

                            osm_type = str(result.get("osm_type") or "").lower()
                            osm_id = result.get("osm_id")
                            source_url = (
                                f"https://www.openstreetmap.org/{osm_type}/{osm_id}"
                                if osm_type in {"node", "way", "relation"} and osm_id
                                else str(result.get("display_name") or "")
                            )

                            activity = {
                                "title": result_name,
                                "location": f"{result_lat}, {result_lon}",
                                "category": "History",
                                "region": normalized_destination,
                                "source_name": "OpenStreetMap / Nominatim",
                                "source_url": source_url,
                                "heritage_relevance": "direct_named_place_lookup",
                                "provider_tags": {},
                            }
                            print(
                                f"[VoyageAI OSM] Direct named-place fallback found "
                                f"{result_name!r}"
                            )
                            return {
                                "name": result_name,
                                "regions": {
                                    normalized_destination: [
                                        (result_name, "History")
                                    ]
                                },
                                "osm_activities": [activity],
                            }
                except (
                    httpx.HTTPError,
                    ValueError,
                    KeyError,
                    TypeError,
                    json.JSONDecodeError,
                ) as exc:
                    print(f"[VoyageAI OSM] Direct named-place fallback failed: {exc}")

            # No verified named place found; let other providers continue.
            return None

        payload = places_response.json()
        elements = payload.get("elements", []) if isinstance(payload, dict) else []

    destination_name = str(place.get("name") or normalized_destination)

    def heritage_priority(element):
        tags = element.get("tags", {})
        if not isinstance(tags, dict):
            return 0

        score = 0

        # Strongest evidence: explicit historic or heritage tagging.
        if tags.get("historic"):
            score += 100
        if tags.get("heritage"):
            score += 100
        if tags.get("heritage:operator"):
            score += 40

        # Named religious and cultural buildings.
        if tags.get("amenity") == "place_of_worship":
            score += 60
        if tags.get("building") in {
            "temple", "church", "mosque", "monastery",
            "shrine", "palace", "castle"
        }:
            score += 70

        # Mapped visitor attractions and cultural places.
        if tags.get("tourism") in {
            "attraction", "museum", "gallery", "artwork"
        }:
            score += 40

        # Natural and recreational places remain eligible.
        if tags.get("natural") in {
            "waterfall", "beach", "peak", "cave",
            "hot_spring", "spring"
        }:
            score += 25
        if tags.get("leisure") in {
            "park", "garden", "nature_reserve", "water_park"
        }:
            score += 15

        return score

    # Prioritize heritage evidence before applying the final result limit.
    elements = sorted(elements, key=heritage_priority, reverse=True)

    activities = []
    seen_titles = set()

    for element in elements:
        if not isinstance(element, dict):
            continue
        tags = element.get("tags", {})
        if not isinstance(tags, dict):
            continue
        title = str(tags.get("name", "")).strip()
        if not title:
            continue
        normalized_title = normalize_text(title)
        if normalized_title in seen_titles:
            continue
        seen_titles.add(normalized_title)

        if "lat" in element and "lon" in element:
            place_lat, place_lon = element["lat"], element["lon"]
        else:
            center = element.get("center", {})
            place_lat = center.get("lat", latitude)
            place_lon = center.get("lon", longitude)

        category = classify_osm_place(tags)
        osm_type = str(element.get("type", "node"))
        osm_id = element.get("id")
        source_url = f"https://www.openstreetmap.org/{osm_type}/{osm_id}" if osm_id else f"https://www.openstreetmap.org/?mlat={place_lat}&mlon={place_lon}#map=18/{place_lat}/{place_lon}"
        heritage_tagged = bool(tags.get("historic") or tags.get("heritage") or tags.get("heritage:operator"))
        heritage_related = bool(
            heritage_tagged
            or tags.get("amenity") == "place_of_worship"
            or tags.get("tourism") in {"museum", "artwork", "attraction", "gallery"}
            or tags.get("building") in {"temple", "church", "mosque", "monastery", "shrine", "palace", "castle"}
            or tags.get("historic")
        )
        # Keep named places returned by the targeted Overpass query.
        # The query already selects relevant attractions and amenities.
        # A heritage-only filter incorrectly excludes beaches, viewpoints,
        # markets, parks, and other useful itinerary stops.
        activities.append({
            "title": title,
            "location": f"{place_lat}, {place_lon}",
            "category": category,
            "region": destination_name,
            "source_name": "OpenStreetMap",
            "source_url": source_url,
            "heritage_relevance": "explicit_heritage_tag" if heritage_tagged else ("historic_or_cultural_map_feature" if category in ("History", "Culture") else "general_mapped_place"),
            "provider_tags": tags,
        })
        if len(activities) >= OSM_MAX_PLACES:
            break

    if not activities:
        return None

    return {
        "name": destination_name,
        "regions": {
            destination_name: [
                (activity["title"], activity["category"])
                for activity in activities
            ]
        },
        "osm_activities": activities,
    }


def lookup_osm_destination(destination: str) -> Optional[dict]:
    """Retrieve mapped attractions, falling back gracefully on service errors.

    Successful results are cached in memory. Failed lookups are not cached, so a
    later request can recover when a public map service becomes available again.
    """
    normalized_destination = " ".join(destination.strip().split())
    if not normalized_destination:
        return None
    try:
        return _lookup_osm_destination_cached(normalized_destination)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        # Keep the API usable during public service outages; log a concise reason
        # for local debugging without exposing the exception to API clients.
        print(f"[VoyageAI OSM] Lookup failed for {normalized_destination!r}: {exc}")
        return None


# ============================================================
# 10. GENERIC DESTINATION FALLBACK
# ============================================================

def build_demo_destination(destination: str) -> dict:
    """Return an empty result instead of inventing attractions for an unknown place."""
    return {
        "name": destination,
        "regions": {},
        "place_activities": [],
        "osm_activities": [],
    }


# ============================================================
# 11. ESTIMATED COSTS (IN INDIAN RUPEES)
# ============================================================

# These are illustrative planning estimates per traveler, not live prices.
# Update these values as you add verified destination-specific pricing.
DEFAULT_FOOD_COST_PER_PERSON_PER_DAY = 600
DEFAULT_LOCAL_TRANSPORT_PER_PERSON_PER_DAY = 500

CATEGORY_ENTRY_ESTIMATES = {
    "history": 250,
    "culture": 200,
    "nature": 100,
    "beaches": 50,
    "shopping": 0,
    "food": 0,
}

TITLE_ENTRY_ESTIMATES = {
    "mysuru palace": 100,
    "mysore palace": 100,
    "mysuru zoo": 150,
    "brindavan gardens": 50,
    "amber fort": 200,
    "hawa mahal": 100,
    "city palace": 300,
    "jantar mantar": 200,
    "taj mahal": 550,
    "agra fort": 550,
    "red fort": 150,
    "qutub minar": 250,
    "humayun's tomb": 300,
    "gateway of india": 0,
    "visvesvaraya museum": 100,
}


def estimate_activity_entry_fee(title: str, category: str) -> int:
    """Return a conservative illustrative entry/activity estimate per person."""
    normalized_title = normalize_text(title)
    if normalized_title in TITLE_ENTRY_ESTIMATES:
        return TITLE_ENTRY_ESTIMATES[normalized_title]
    # Do not invent a ticket price when no destination-specific estimate exists.
    return 0


def build_daily_cost_breakdown(activities: list, travelers: int) -> dict:
    """Build an easy-to-understand daily estimate for all travelers."""
    entry_fees_per_person = sum(
        (activity.get("estimated_entry_fee_per_person") or 0)
        for activity in activities
    )
    # Food and local transport are day-level estimates, not attraction-level
    # costs. Include them for every generated itinerary day, even when no verified
    # activities were discovered. These are illustrative estimates, not quotes.
    food_per_person = DEFAULT_FOOD_COST_PER_PERSON_PER_DAY
    transport_per_person = DEFAULT_LOCAL_TRANSPORT_PER_PERSON_PER_DAY
    total_per_person = entry_fees_per_person + food_per_person + transport_per_person
    return {
        "currency": "INR",
        "attraction_and_activity_cost_per_person": entry_fees_per_person,
        "food_cost_per_person": food_per_person,
        "local_transport_cost_per_person": transport_per_person,
        "estimated_total_per_person": total_per_person,
        "estimated_total_for_travelers": total_per_person * travelers,
        "note": "Food and local transport are illustrative estimates. Unknown attraction fees are excluded rather than treated as free; verify prices before travel. Excludes accommodation, intercity travel, shopping, and optional extras.",
    }


# ============================================================
# 12. GENERATE THE ITINERARY
# ============================================================


def goa_activity_locality(title: str, fallback_region: str = "") -> str:
    """Return a verified display locality for known curated Goa stops.

    Keep the broader itinerary region unchanged for scheduling. This helper is
    only for the individual activity card, so the Panaji/Old Goa day can show
    more accurate locality labels without affecting day selection or routing.
    Unknown and live-discovered titles retain their existing region label.
    """
    title_key = normalize_text(title)
    panaji_titles = {
        "fontainhas latin quarter",
        "goan cuisine and bakeries in fontainhas",
        "dona paula viewpoint",
        "miramar beach",
        "panaji market",
        "mandovi riverfront",
    }
    old_goa_titles = {
        "basilica of bom jesus",
        "se cathedral",
    }
    if title_key in panaji_titles:
        return "Panaji"
    if title_key in old_goa_titles:
        return "Old Goa"
    return fallback_region or "Goa"


def choose_goa_daily_locality(
    all_activities: list,
    used_titles: set,
    interests: List[str],
    activity_date: date = None,
) -> Optional[str]:
    """Choose one locality for a Panaji/Old Goa itinerary day."""
    localities = ("Panaji", "Old Goa")
    counts = {locality: 0 for locality in localities}
    used_localities = set()

    for activity in all_activities:
        if activity.get("region") != "Panaji and Old Goa":
            continue

        title = activity.get("title", "")
        locality = goa_activity_locality(title)

        if locality not in counts:
            continue

        if title in used_titles:
            used_localities.add(locality)
            continue

        if is_itinerary_activity_eligible(
            activity, interests, activity_date
        ):
            counts[locality] += 1

    available = [
        locality for locality in localities
        if counts[locality] > 0 and locality not in used_localities
    ]

    # Give the next unused locality its own day when possible.
    if available:
        return max(available, key=lambda locality: counts[locality])

    # If both localities have already had a day, continue with the one
    # that still has the most eligible unused attractions.
    remaining = [
        locality for locality in localities if counts[locality] > 0
    ]
    if remaining:
        return max(remaining, key=lambda locality: counts[locality])

    return None


def order_goa_panaji_old_goa_stops(activities: list) -> list:
    """Group known Panaji and Old Goa stops to avoid cross-city backtracking.

    This only reorders recognized curated Goa attractions. If any stop has an
    unknown locality, retain the selector's original order rather than guessing.
    """
    panaji_titles = {
        "goan cuisine and bakeries in fontainhas",
        "fontainhas latin quarter",
        "dona paula viewpoint",
        "miramar beach",
        "panaji market",
        "mandovi riverfront",
    }
    old_goa_titles = {
        "basilica of bom jesus",
        "se cathedral",
    }

    if len(activities) < 2:
        return activities

    locality_by_title = {}
    for activity in activities:
        title_key = normalize_text(activity.get("title", ""))
        if title_key in panaji_titles:
            locality_by_title[title_key] = "Panaji"
        elif title_key in old_goa_titles:
            locality_by_title[title_key] = "Old Goa"
        else:
            # Avoid guessing the locality of a newly added or live-discovered stop.
            return activities

    group_order = []
    for activity in activities:
        locality = locality_by_title[normalize_text(activity.get("title", ""))]
        if locality not in group_order:
            group_order.append(locality)

    rank = {locality: index for index, locality in enumerate(group_order)}
    return sorted(
        activities,
        key=lambda activity: rank[
            locality_by_title[normalize_text(activity.get("title", ""))]
        ],
    )


def lookup_india_discovery_destination(destination: str) -> dict:
    """Run asynchronous India Discovery from the synchronous itinerary flow."""
    from india_discovery.discovery import discover_destination

    async def run_discovery():
        return await asyncio.wait_for(
            discover_destination(destination),
            timeout=25,
        )

    return asyncio.run(run_discovery())


def convert_india_discovery_places(discovery_result: dict) -> list:
    """Convert only eligible, locality-matched India Discovery records."""
    feature_categories = {
        "historic_feature": "History",
        "historic_building": "History",
        "natural_landmark": "Nature",
        "mapped_park": "Nature",
        "verified_cultural_site": "Culture",
        "mapped_tourism_attraction": "Culture",
    }

    converted = []

    candidates = [
        (place, False)
        for place in (discovery_result.get("usable_places") or [])
    ] + [
        (place, True)
        for place in (discovery_result.get("nearby_places") or [])
    ]

    for place, is_nearby in candidates:
        if not isinstance(place, dict):
            continue

        title = str(place.get("name") or "").strip()
        locality = str(place.get("locality") or "").strip()
        feature_type = str(place.get("feature_type") or "").strip()
        verification = str(place.get("verification_status") or "").strip()
        locality_status = str(place.get("locality_status") or "").strip()

        category = feature_categories.get(feature_type)

        if not title or not locality or not category:
            continue

        allowed_locality_statuses = {
            "provider_reported_match",
            "user_confirmed_match",
            "csv_confirmed_match",
        }
        if is_nearby:
            allowed_locality_statuses = {"provider_reported_nearby"}

        if locality_status not in allowed_locality_statuses:
            continue

        nearby_distance = (place.get("raw_attributes") or {}).get("distance_m")
        try:
            nearby_distance_valid = (
                nearby_distance is not None
                and 0 <= float(nearby_distance) <= 3000
            )
        except (TypeError, ValueError):
            nearby_distance_valid = False

        nearby_coordinates_valid = False
        if is_nearby:
            try:
                nearby_latitude = float(place.get("latitude"))
                nearby_longitude = float(place.get("longitude"))
                nearby_coordinates_valid = (
                    -90 <= nearby_latitude <= 90
                    and -180 <= nearby_longitude <= 180
                )
            except (TypeError, ValueError):
                nearby_coordinates_valid = False

        is_verified_catalog_record = (
            verification == "csv_verified_record"
        )
        is_eligible_provider_record = (
            verification == "provider_record"
            and feature_type in {
                "historic_feature",
                "historic_building",
                "natural_landmark",
                "mapped_park",
                "verified_cultural_site",
                "mapped_tourism_attraction",
            }
            and (
                (
                    not is_nearby
                    and locality_status == "provider_reported_match"
                )
                or (
                    is_nearby
                    and locality_status == "provider_reported_nearby"
                    and nearby_distance_valid
                    and nearby_coordinates_valid
                )
            )
            and not place.get("is_generic_worship_listing", False)
            and is_plausible_attraction_title(title)
        )

        if not (
            is_verified_catalog_record
            or is_eligible_provider_record
        ):
            continue

        raw_sources = place.get("sources")
        sources = [
            source for source in raw_sources
            if isinstance(source, dict)
        ] if isinstance(raw_sources, list) else []

        source_url = next(
            (
                str(source.get("url")).strip()
                for source in sources
                if str(source.get("url") or "").strip().startswith("https://")
            ),
            None,
        )

        provider_names = list(dict.fromkeys(
            str(source.get("provider")).strip()
            for source in sources
            if str(source.get("provider") or "").strip()
        ))

        source_name = (
            ", ".join(provider_names)
            if provider_names
            else "VoyageAI verified India attraction catalog"
        )

        if is_eligible_provider_record and not provider_names:
            continue

        latitude = place.get("latitude")
        longitude = place.get("longitude")
        map_ready = (
            bool(place.get("map_ready"))
            and latitude is not None
            and longitude is not None
        )

        converted.append({
            "title": title,
            "location": locality,
            "region": locality,
            "category": category,
            "latitude": latitude if map_ready else None,
            "longitude": longitude if map_ready else None,
            "map_ready": map_ready,
            "source_name": source_name,
            "source_url": source_url,
            "verification_status": verification,
            "locality_status": locality_status,
            "feature_type": feature_type,
            "heritage_relevance": (
                "provider_mapped_attraction_identity_access_unverified"
                if is_eligible_provider_record
                else (
                    "source_verified_heritage_feature"
                    if feature_type in {"historic_feature", "historic_building"}
                    else "source_verified_attraction"
                )
            ),
            "sources": sources,
            "evidence_notes": place.get("evidence_notes") or [],
            "description": place.get("description"),
            "coordinate_source_name": place.get("coordinate_source_name"),
            "coordinate_source_url": place.get("coordinate_source_url"),
            "coordinate_result": place.get("coordinate_result"),
            "coordinate_status": place.get("coordinate_status"),
            "location_precision": place.get("location_precision"),
        })

    return converted


def generate_trip_preview(request: TripRequest) -> dict:
    destination_key = get_destination_key(request.destination)
    destination_data = find_destination(request.destination)

    # Preserve the authoritative curated regional order before live discovery
    # rebuilds destination_data with provider locality names.
    curated_region_order = (
        list(destination_data.get("regions", {}).keys())
        if destination_data is not None
        else []
    )

    is_curated = destination_data is not None
    is_geoapify = False
    is_osm = False
    is_wikipedia = False
    is_official_local = False
    is_india_discovery = False

    if request.destination.strip():
        destination_name = request.destination.strip()

        # Run independent providers concurrently, but collect them in a fixed
        # order so the existing merge and itinerary behavior stays deterministic.
        provider_functions = [
            ("geoapify", lookup_geoapify_destination),
            ("openstreetmap", lookup_osm_destination),
            ("bing_heritage_search", lookup_bing_heritage_search),
        ]

        # Wikimedia has returned HTTP 403 in this environment.
        # Skip both Wikipedia providers after a confirmed block.
        if not WIKIPEDIA_DISABLED_FOR_PROCESS:
            provider_functions.extend([
                ("wikipedia", lookup_wikipedia_destination),
                ("wikipedia_heritage_search", lookup_wikipedia_heritage_search),
            ])

        provider_functions.append(
            ("official_local", lookup_official_local_records)
        )

        with ThreadPoolExecutor(
            max_workers=len(provider_functions),
            thread_name_prefix="voyageai-discovery",
        ) as executor:
            futures = [
                (name, executor.submit(function, destination_name))
                for name, function in provider_functions
            ]
            provider_results = []
            for name, future in futures:
                try:
                    provider_results.append((name, future.result()))
                except Exception as exc:
                    print(f"[VoyageAI] Discovery provider {name!r} failed: {exc}")
                    provider_results.append((name, None))

        discovered_activities = []
        seen_titles = set()
        seen_coordinates = set()
        contributing_sources = set()

        def discovery_title_key(title: str) -> str:
            """Canonicalize only verified spelling/name variants."""
            key = normalize_attraction_name(title)
            palace_aliases = {
                "ramatirtha palace": "ramteertha palace",
                "ramteertha palace": "ramteertha palace",
                "ramteertha palace patwardhan palace": "ramteertha palace",
                "patwardhan palace": "ramteertha palace",
            }
            return palace_aliases.get(key, key)

        def get_coordinate_key(activity: dict):
            """Return rounded coordinates from fields or a coordinate location string."""
            import re

            latitude = activity.get("latitude", activity.get("lat"))
            longitude = activity.get("longitude", activity.get("lon"))

            # Geoapify records may store coordinates in "location".
            location = activity.get("location")
            if (
                (latitude is None or longitude is None)
                and isinstance(location, str)
            ):
                # Coordinates may appear alone or inside text such as
                # "Near Mysuru (12.30389, 76.65444)".
                match = re.search(
                    r"(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)",
                    location,
                )
                if match:
                    latitude, longitude = match.groups()

            if latitude is None or longitude is None:
                return None

            try:
                latitude = float(latitude)
                longitude = float(longitude)

                if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                    return None

                return (round(latitude, 5), round(longitude, 5))
            except (TypeError, ValueError):
                return None

            # Add only evidence-qualified India Discovery records.
        try:
            india_result = lookup_india_discovery_destination(
                request.destination
            )
            india_activities = convert_india_discovery_places(india_result)
    
            if india_activities:
                provider_results.append((
                    "india_discovery",
                    {
                        "name": destination_name,
                        "place_activities": india_activities,
                    },
                ))
        except Exception as exc:
            print(
                f"India discovery unavailable for "
                f"{request.destination}: {exc}"
            )

        for source_name, source_data in provider_results:
            if not source_data:
                continue

            added_from_source = False

            for activity in flatten_destination(source_data):
                # Do not leak Savalagi-specific attractions into Jamakhandi.
                requested_place = normalize_text(
                    destination_name.split(",", 1)[0]
                )
                locality_text = normalize_text(
                    f"{activity.get('title', '')} "
                    f"{activity.get('region', '')} "
                    f"{activity.get('location', '')} "
                    f"{activity.get('provider_locality', '')}"
                )
                locality_words = set(locality_text.split())

                if requested_place in {
                    "jamkhandi", "jamakhandi", "jambukhanagari"
                }:
                    # Permit only the specifically sourced nearby Savalagi
                    # temple record from the official-local provider. Other
                    # Savalagi records remain excluded unless separately verified.
                    is_sourced_savalagi_heritage = (
                        source_name == "official_local"
                        and activity.get("title") == "Someshwara Temple, Savalagi"
                        and "savalagi" in locality_words
                    )
                    if "savalagi" in locality_words and not is_sourced_savalagi_heritage:
                        continue

                elif requested_place == "savalagi":
                    # Ramteertha/Patwardhan Palace is not a Savalagi attraction.
                    title_text = normalize_text(activity.get("title", ""))
                    if (
                        "ramatirtha" in locality_words
                        or "ramteertha" in locality_words
                        or "patwardhan" in locality_words
                        or "ramatirtha" in title_text
                        or "ramteertha" in title_text
                        or "patwardhan" in title_text
                    ):
                        continue

                title = str(activity.get("title", "")).strip()
                if not is_plausible_attraction_title(title):
                    continue

                title_key = discovery_title_key(title)
                if not title_key:
                    continue

                coordinate_key = get_coordinate_key(activity)

                # Convert coordinates embedded in provider location text into
                # explicit fields consumed by the API response.
                if coordinate_key is not None:
                    if (
                        activity.get("latitude", activity.get("lat")) is None
                        or activity.get("longitude", activity.get("lon")) is None
                    ):
                        activity["latitude"] = coordinate_key[0]
                        activity["longitude"] = coordinate_key[1]

                # Merge coordinates from a later provider when a duplicate
                # attraction was first discovered without coordinates.
                matching_existing = next(
                    (
                        existing
                        for existing in discovered_activities
                        if same_attraction_identity(
                            activity, existing, discovery_title_key
                        )
                    ),
                    None,
                )

                if matching_existing is not None:
                    # Count providers that corroborate the same attraction.
                    contributing_sources.add(source_name)

                    for existing in discovered_activities:
                        if existing is not matching_existing:
                            continue

                        # Preserve verified local heritage naming when an
                        # official-local record matches a provider alias.
                        if (
                            source_name == "official_local"
                            and title_key == "ramteertha palace"
                        ):
                            provider_source = {
                                "source_name": existing.get("source_name"),
                                "source_url": existing.get("source_url"),
                            }
                            existing["title"] = activity.get("title", existing.get("title"))
                            existing["region"] = activity.get("region", existing.get("region"))
                            existing["location"] = activity.get("location", existing.get("location"))
                            existing["source_name"] = activity.get("source_name")
                            existing["source_url"] = activity.get("source_url")
                            for field in (
                                "heritage_relevance",
                                "verification_status",
                                "entry_fee_status",
                                "estimated_entry_fee_per_person",
                            ):
                                if activity.get(field) is not None:
                                    existing[field] = activity[field]
                            if (
                                provider_source["source_url"]
                                and provider_source["source_url"] != existing["source_url"]
                            ):
                                refs = existing.setdefault("additional_sources", [])
                                if provider_source not in refs:
                                    refs.append(provider_source)

                        # Prefer explicitly verified locality evidence from a
                        # later provider over an earlier broad destination region.
                        merge_verified_activity_locality(existing, activity)

                        # Keep valid map coordinates when a duplicate has them.
                        if (
                            get_coordinate_key(existing) is None
                            and coordinate_key is not None
                        ):
                            existing["latitude"] = coordinate_key[0]
                            existing["longitude"] = coordinate_key[1]

                        for field in (
                            "source_url",
                            "source_name",
                            "provider_locality",
                            "heritage_relevance",
                            "provider_categories",
                            "verification_status",
                        ):
                            if not existing.get(field) and activity.get(field):
                                existing[field] = activity[field]

                        # Keep all source references instead of losing later
                        # corroborating evidence when the title is duplicated.
                        source_refs = existing.setdefault("additional_sources", [])
                        candidate_ref = {
                            "source_name": activity.get("source_name") or source_name,
                            "source_url": activity.get("source_url"),
                        }
                        if (
                            candidate_ref["source_url"]
                            and candidate_ref["source_url"] != existing.get("source_url")
                            and candidate_ref not in source_refs
                        ):
                            source_refs.append(candidate_ref)
                        break

                    continue

                # Skip a matching coordinate only when the title is also
                # sufficiently similar. Different attractions can share an
                # approximate map location, so coordinates alone are not enough.
                if coordinate_key and coordinate_key in seen_coordinates:
                    existing_titles_at_location = {
                        discovery_title_key(existing.get("title", ""))
                        for existing in discovered_activities
                        if get_coordinate_key(existing) == coordinate_key
                    }

                    if title_key in existing_titles_at_location:
                        continue

                seen_titles.add(title_key)

                if coordinate_key:
                    seen_coordinates.add(coordinate_key)

                discovered_activities.append(activity)
                added_from_source = True

            if added_from_source:
                contributing_sources.add(source_name)
        is_geoapify = "geoapify" in contributing_sources
        is_osm = "openstreetmap" in contributing_sources
        is_wikipedia = "wikipedia" in contributing_sources
        is_official_local = "official_local" in contributing_sources
        is_india_discovery = "india_discovery" in contributing_sources

        # Merge live discoveries with curated places without duplicating titles.
        if is_curated:
            curated_activities = flatten_destination(destination_data)
            for curated_activity in curated_activities:
                curated_key = discovery_title_key(
                    curated_activity.get("title", "")
                )
                if not curated_key:
                    continue

                matching_existing = next(
                    (
                        existing
                        for existing in discovered_activities
                        if same_attraction_identity(
                            curated_activity, existing, discovery_title_key
                        )
                    ),
                    None,
                )

                if matching_existing is None:
                    discovered_activities.append(curated_activity)
                    continue

                # Enrich the same attraction without overwriting valid live coords.
                for existing in discovered_activities:
                    if existing is not matching_existing:
                        continue
                    try:
                        existing_lat = float(existing.get("latitude", existing.get("lat")))
                        existing_lon = float(existing.get("longitude", existing.get("lon")))
                        has_valid_coordinates = (
                            math.isfinite(existing_lat)
                            and math.isfinite(existing_lon)
                            and -90 <= existing_lat <= 90
                            and -180 <= existing_lon <= 180
                        )
                    except (TypeError, ValueError, OverflowError):
                        has_valid_coordinates = False

                    if not has_valid_coordinates:
                        for field in (
                            "latitude", "longitude", "coordinate_source_name",
                            "coordinate_source_url", "coordinate_result",
                            "coordinate_status", "location_precision",
                        ):
                            if curated_activity.get(field) is not None:
                                existing[field] = curated_activity[field]

                    for field in (
                        "source_url", "source_name", "verification_status",
                        "coordinate_source_name", "coordinate_source_url",
                        "coordinate_result", "coordinate_status", "location_precision",
                    ):
                        if not existing.get(field) and curated_activity.get(field):
                            existing[field] = curated_activity[field]
                    break

        if discovered_activities:
            # Recover a verified nearby locality when an earlier provider
            # merge retained the display location but lost provider_locality.
            # The destination suffix must match exactly after normalization.
            for activity in discovered_activities:
                if activity.get("locality_status") != "nearby_locality_verified":
                    continue

                location = str(activity.get("location") or "").strip()
                marker = " (near "
                if marker not in location or not location.endswith(")"):
                    continue

                locality_from_location, destination_suffix = location.rsplit(
                    marker, 1
                )
                locality_from_location = locality_from_location.strip()
                destination_suffix = destination_suffix[:-1].strip()

                if (
                    not locality_from_location
                    or normalize_text(destination_suffix)
                    != normalize_text(destination_name)
                ):
                    continue

                locality = str(
                    activity.get("provider_locality") or locality_from_location
                ).strip()

                if not locality:
                    continue

                activity["provider_locality"] = locality
                activity["region"] = locality

            merged_regions = {}
            for activity in discovered_activities:
                region = activity.get("region") or destination_name
                activity["region"] = region
                merged_regions.setdefault(region, []).append(
                    (activity.get("title", ""), activity.get("category", "Culture"))
                )

            destination_data = {
                "name": destination_name,
                "regions": merged_regions,
                "place_activities": discovered_activities,
            }
        elif not is_curated:
            destination_data = build_demo_destination(destination_name)
            print(
                f"[VoyageAI] No verified places discovered for "
                f"{destination_name!r}; returning no attraction recommendations."
            )


    destination_name = request.destination.strip()
    all_activities = flatten_destination(destination_data)

    # Offline fallback coordinates for verified Goa attractions.
    # Coordinates are approximate map locations, not live route data.
    if normalize_text(destination_name) == "goa":
        goa_coordinates = {
            "baga beach": (15.55544, 73.75157),
            "chapora fort": (15.60312, 73.74190),
            "calangute beach": (15.5460363, 73.7586276),
            "candolim beach": (15.51788, 73.76290),
            "vagator beach": (15.59770, 73.73360),
            "anjuna flea market": (15.57639, 73.74354),
            "colva beach": (15.27565, 73.91373),
            "fort aguada": (15.49232, 73.77371),
            "dona paula viewpoint": (15.455128, 73.796663),
            "basilica of bom jesus": (15.50065, 73.911456),
            "miramar beach": (15.47668, 73.80674),
            "mandovi riverfront": (15.4833, 73.8056),
            "mandovi riverfront": (15.4833, 73.8056),
            "butterfly beach area": (15.01947, 74.00164),
            "agonda beach": (15.04258, 73.98524),
            "cabo de rama fort": (15.08568, 73.91437),
            "benaulim beach": (15.25325, 73.92002),
            "fontainhas latin quarter": (15.496000, 73.831000),
"se cathedral": (15.5037722, 73.9123306),
"panaji market": (15.4989635, 73.8220163),
        }

        for activity in all_activities:
            title_key = normalize_text(activity.get("title", ""))
            coordinates = goa_coordinates.get(title_key)
            if coordinates:
                activity["latitude"] = coordinates[0]
                activity["longitude"] = coordinates[1]

    
    # Offline fallback coordinates for named Mysuru attractions.
    # These are fixed map locations, not live routes or live provider results.
    if normalize_text(destination_name) in {"mysuru", "mysore"}:
        mysuru_coordinates = {
            "st philomena s church": (12.32104, 76.65830),
            "devaraja market": (12.31086, 76.65206),
            "brindavan gardens": (12.42811, 76.57380),
            "chamundi hills": (12.27482, 76.66873),
            "karanji lake": (12.30278, 76.67361),
            "mysuru zoo": (12.30080, 76.66770),
        }

        for activity in all_activities:
            title_key = normalize_attraction_name(
                activity.get("title", "")
            )
            coordinates = mysuru_coordinates.get(title_key)

            # Never overwrite coordinates already supplied by a provider.
            if coordinates and (
                activity.get("latitude") is None
                or activity.get("longitude") is None
            ):
                activity["latitude"] = coordinates[0]
                activity["longitude"] = coordinates[1]

    # Enrich activities using coordinate-bearing records from OSM and Wikipedia.
    # Keep the curated itinerary intact; only add coordinates from source records.
    if all_activities:
        # Coordinates from Geoapify and OpenStreetMap have already been
        # merged into all_activities during provider discovery. Do not
        # repeat slow external lookups during coordinate enrichment.
        coordinate_sources = []

        # Explicit aliases for well-known name variations.
        # Do not use fuzzy matching for restaurants or generic shopping areas.

        name_aliases = {
            "mysuru palace": "mysore palace",
            "mysore palace": "mysore palace",
            "jaganmohan palace art gallery": "jaganmohan palace",
            "jaganmohan palace": "jaganmohan palace",
            "rail museum": "railway museum mysore",
            "railway museum mysore": "railway museum mysore",
            "st philomena s church": "st philomena s church",
            "st bartholomew s church mysore": (
                "st bartholomew s church mysore"
            ),
            "jambukeswara temple": "jambukeswara temple",
            "jambukeswara temple jamkhandi": "jambukeswara temple",
            "melgiri kemp lingeshwara temple": "melgiri kemp lingeshwara temple",
        }

        def coordinate_match_key(title):
            key = normalize_attraction_name(title)
            return name_aliases.get(key, key)

        mapped_by_title = {}

        for source_name, source_data in coordinate_sources:
            if not source_data:
                continue

            for mapped_activity in flatten_destination(source_data):
                title = str(mapped_activity.get("title") or "").strip()
                if not title:
                    continue

                latitude = mapped_activity.get(
                    "latitude", mapped_activity.get("lat")
                )
                longitude = mapped_activity.get(
                    "longitude", mapped_activity.get("lon")
                )

                # Wikipedia may store coordinates in a descriptive location
                # such as "Near Mysuru (12.30389, 76.65444)".
                if latitude is None or longitude is None:
                    location = str(mapped_activity.get("location") or "")
                    coordinate_match = re.search(
                        r"(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)",
                        location,
                    )
                    if coordinate_match:
                        latitude = coordinate_match.group(1)
                        longitude = coordinate_match.group(2)

                try:
                    latitude = float(latitude)
                    longitude = float(longitude)
                except (TypeError, ValueError):
                    continue

                if not (
                    -90 <= latitude <= 90
                    and -180 <= longitude <= 180
                ):
                    continue

                title_key = coordinate_match_key(title)
                if not title_key:
                    continue

                # Prefer a matching OSM record if both providers return
                # the same place; otherwise retain the first valid record.
                if title_key not in mapped_by_title or source_name == "openstreetmap":
                    mapped_by_title[title_key] = (
                        latitude,
                        longitude,
                        mapped_activity,
                        source_name,
                    )

        for activity in all_activities:
            # Preserve any existing, valid coordinates.
            try:
                existing_lat = float(activity.get("latitude"))
                existing_lon = float(activity.get("longitude"))
                if (
                    -90 <= existing_lat <= 90
                    and -180 <= existing_lon <= 180
                ):
                    continue
            except (TypeError, ValueError):
                pass

            title_key = coordinate_match_key(activity.get("title", ""))
            match = mapped_by_title.get(title_key)
            if not match:
                continue

            latitude, longitude, mapped_record, source_name = match

            activity["latitude"] = latitude
            activity["longitude"] = longitude
            activity["source_name"] = (
                activity.get("source_name")
                or mapped_record.get("source_name")
                or source_name
            )
            activity["source_url"] = (
                activity.get("source_url")
                or mapped_record.get("source_url")
            )

    # Apply curated official-source metadata to final activities as well as
    # flattened database records. Some curated destinations also carry a
    # place_activities list, which bypasses flatten_destination's metadata map.
    # Never overwrite a source URL already supplied by a live provider.
    for activity in all_activities:
        if str(activity.get("source_url") or "").strip():
            continue
        source_metadata = curated_source_metadata(
            str(activity.get("title") or ""),
            str(activity.get("region") or activity.get("location") or ""),
            destination_name,
        )
        if not source_metadata:
            continue
        activity["source_url"] = source_metadata.get("source_url")
        activity["source_name"] = source_metadata.get("source_name")
        activity["verification_status"] = source_metadata.get(
            "verification_status",
            "official_source_supports_place_identity_access_not_verified",
        )

    # Keep curated regions as the itinerary's scheduling backbone. Live
    # discoveries retain their actual region in each activity record, but
    # provider locality names must not reorder or replace curated clusters.
    regions = list(curated_region_order)
    if not regions:
        regions = list(destination_data.get("regions", {}).keys())
    if not regions:
        regions = list(dict.fromkeys(
            activity.get("region", destination_name) for activity in all_activities
        ))
    if not regions:
        regions = [destination_name]

    # The requested duration is a ceiling. Do not create extra itinerary days
    # just to distribute a small set of eligible attractions across the whole
    # requested period.
    effective_days = determine_effective_trip_days(
        requested_days=request.days,
        all_activities=all_activities,
        interests=request.interests,
    )

    itinerary = []
    used_titles = set()
    used_activities = []
    overall_category_counts = {}
    previous_day_coordinates = None
    previous_day_region = None
    # Include credible live-discovery localities on longer trips without
    # changing the curated order or the established short-trip itinerary.
    schedule_regions = list(regions)
    # Used by both curated-region discovery and the date-aware Goa market
    # adjustment below. Define it unconditionally: live/non-curated requests
    # can also reach the adjustment block.
    destination_key_normalized = normalize_text(destination_name)
    if is_curated and effective_days >= 3:
        curated_keys = {normalize_text(region) for region in regions}
        discovered_region_counts = {}

        for activity in all_activities:
            region = str(activity.get("region") or "").strip()
            title = str(activity.get("title") or "").strip()
            source_url = str(activity.get("source_url") or "").strip()
            source_name = str(activity.get("source_name") or "").strip()
            status = str(activity.get("verification_status") or "").lower()
            latitude = activity.get("latitude", activity.get("lat"))
            longitude = activity.get("longitude", activity.get("lon"))

            india_discovery_evidence = (
                activity.get("feature_type") in {
                    "historic_feature",
                    "historic_building",
                    "natural_landmark",
                    "mapped_tourism_attraction",
                    "mapped_park",
                    "verified_cultural_site",
                }
                and activity.get("verification_status") in {
                    "provider_record",
                    "csv_verified_record",
                }
                and activity.get("locality_status") in {
                    "provider_reported_match",
                    "user_confirmed_match",
                    "csv_confirmed_match",
                }
                and isinstance(activity.get("sources"), list)
                and any(
                    isinstance(source, dict)
                    and str(source.get("provider") or "").strip()
                    for source in activity.get("sources", [])
                )
            )

            if not region or not title or not source_name:
                continue
            if not source_url and not india_discovery_evidence:
                continue
            if "needs_review" in status or "needs review" in status:
                continue
            if normalize_text(region) in curated_keys:
                continue
            if normalize_text(region) == destination_key_normalized:
                continue
            if (
                (latitude is None or longitude is None)
                and not india_discovery_evidence
            ):
                continue

            discovered_region_counts[region] = (
                discovered_region_counts.get(region, 0) + 1
            )

        # Only consider localities with at least one source-backed place.
        for region in discovered_region_counts:
            if region not in schedule_regions:
                schedule_regions.append(region)

    planned_regions = build_region_schedule(
        all_activities=all_activities,
        regions=schedule_regions,
        days=effective_days,
        interests=request.interests,
    )

    # Date-aware regional adjustment: if a trip includes Wednesday and the
    # Anjuna Flea Market is among the curated places, make North Goa the
    # planned region for that Wednesday so the weekly market can actually be
    # selected. Keep build_region_schedule's established ordering unchanged
    # for existing callers/tests; adjust only this dated itinerary instance.
    wednesday_dates = [
        request.start_date + timedelta(days=index)
        for index in range(effective_days)
        if (request.start_date + timedelta(days=index)).weekday() == 2
    ]
    has_anjuna_market = any(
        normalize_text(activity.get("title", ""))
        == normalize_text("Anjuna Flea Market")
        and any(
            is_itinerary_activity_eligible(
                activity, request.interests, wednesday_date
            )
            for wednesday_date in wednesday_dates
        )
        for activity in all_activities
    )
    is_goa_destination = destination_key_normalized in {
        normalize_text("Goa"), normalize_text("Panaji"),
    } or any(
        region in ("North Goa", "Panaji and Old Goa", "South Goa")
        for region in schedule_regions
    )
    if has_anjuna_market and is_goa_destination and planned_regions:
        wednesday_indices = [
            index for index in range(effective_days)
            if (request.start_date + timedelta(days=index)).weekday() == 2
        ]
        for wednesday_index in wednesday_indices:
            if planned_regions[wednesday_index] == "North Goa":
                continue
            north_indices = [
                index for index, region in enumerate(planned_regions)
                if region == "North Goa"
            ]
            if north_indices:
                nearest_north_index = min(
                    north_indices,
                    key=lambda index: abs(index - wednesday_index),
                )
                planned_regions[wednesday_index], planned_regions[nearest_north_index] = (
                    planned_regions[nearest_north_index], planned_regions[wednesday_index]
                )
                break

    for day_index in range(effective_days):
        current_date = request.start_date + timedelta(days=day_index)

        # Keep regional clusters together to reduce unnecessary backtracking.
        planned_region = (
            planned_regions[day_index]
            if day_index < len(planned_regions)
            else regions[0]
        )
        preferred_region = choose_daily_region(
            all_activities=all_activities,
            regions=schedule_regions,
            preferred_region=planned_region,
            used_titles=used_titles,
            interests=request.interests,
            activity_date=current_date,
            used_activities=used_activities,
        )

        daily_category_counts = {}

        # Allocate unused eligible attractions across the remaining days
        # assigned to this region, not across the entire trip.
        daily_target = calculate_daily_activity_target(
            all_activities=all_activities,
            preferred_region=preferred_region,
            planned_regions=planned_regions,
            day_index=day_index,
            used_titles=used_titles,
            interests=request.interests,
            activity_date=current_date,
            used_activities=used_activities,
        )
        preferred_locality = None
        if (
            is_goa_destination
            and preferred_region == "Panaji and Old Goa"
        ):
            preferred_locality = choose_goa_daily_locality(
                all_activities=all_activities,
                used_titles=used_titles,
                interests=request.interests,
                activity_date=current_date,
            )

        daily_activities = select_daily_activities(
            all_activities=all_activities,
            preferred_region=preferred_region,
            interests=request.interests,
            used_titles=used_titles,
            daily_category_counts=daily_category_counts,
            overall_category_counts=overall_category_counts,
            allow_repeats=False,
            max_activities=daily_target,
            previous_coordinates=(
                previous_day_coordinates
                if previous_day_region == preferred_region
                else None
            ),
            activity_date=current_date,
            preferred_locality=preferred_locality,
            used_activities=used_activities,
        )

        # Curated Goa's Panaji and Old Goa attractions are in separate
        # localities. Keep each locality's stops together to avoid the previous
        # Panaji -> Old Goa -> Panaji -> Old Goa backtracking pattern.
        if (
            is_goa_destination
            and preferred_region == "Panaji and Old Goa"
        ):
            daily_activities = order_goa_panaji_old_goa_stops(daily_activities)

        activities_for_day = []

        # Access-sensitive stops (for example, places reached by boat or trek)
        # cannot safely use fixed clock times or make later stops look guaranteed.
        # Detect these from the place's title and access notes, not coordinates.
        access_sensitive_indices = []
        for candidate_index, candidate in enumerate(daily_activities):
            candidate_title = str(candidate.get("title") or "").casefold()
            candidate_access_note = str(candidate.get("access_note") or "").casefold()
            if (
                "butterfly beach" in candidate_title
                or any(marker in candidate_access_note for marker in (
                    "no direct road access", "boat", "forest trek", "access route",
                    "difficult access", "trek"
                ))
            ):
                access_sensitive_indices.append(candidate_index)
        first_access_sensitive_index = (
            min(access_sensitive_indices) if access_sensitive_indices else None
        )

        # Treat an access-sensitive attraction as a standalone outing. A stop
        # such as Butterfly Beach may require a boat, trek, or locally arranged
        # return, so do not schedule other attractions before or after it on the
        # same day as though the full sequence were dependable. Any activities
        # removed here remain unused and can be scheduled on later days.
        if first_access_sensitive_index is not None:
            daily_activities = [daily_activities[first_access_sensitive_index]]
            first_access_sensitive_index = 0

        for activity_index, activity in enumerate(daily_activities):
            used_titles.add(activity["title"])
            used_activities.append(activity)

            activity_location = activity.get("location")
            if (
                not isinstance(activity_location, str)
                or not activity_location.strip()
                or re.fullmatch(
                    r"\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*",
                    activity_location,
                )
            ):
                activity_location = activity.get("region") or destination_name

            # Always resolve recognized curated Goa titles to their specific
            # display locality. Do not depend on the day's preferred_region:
            # activity records may pass through provider merges with a different
            # region value while the frontend still needs the specific locality.
            activity_location = goa_activity_locality(
                str(activity.get("title") or ""),
                str(activity_location or activity.get("region") or destination_name),
            )
            activity_location = re.sub(
                r"\s*\(-?\d+(?:\.\d+)?,\s*-?\d+(?:\.\d+)?\)\s*$",
                "",
                str(activity_location or ""),
            ).strip()

            fee_status = activity.get(
                "entry_fee_status",
                "illustrative_estimate_not_live_verified"
                if normalize_text(activity["title"]) in TITLE_ENTRY_ESTIMATES
                else "unknown_not_verified",
            )
            estimated_entry_fee = (
                None
                if fee_status == "unknown_not_verified"
                else estimate_activity_entry_fee(
                    activity["title"], activity["category"]
                )
            )

            if activity.get("verification_status") == (
                "geosearch_identity_and_nearby_locality_verified_access_unverified"
            ):
                activity_time = "Flexible — confirm access locally"
                schedule_status = "access_dependent_provisional"
            elif (
                first_access_sensitive_index is None
                or activity_index < first_access_sensitive_index
            ):
                activity_time = TIME_SLOTS[activity_index]
                schedule_status = "estimated"
            elif activity_index == first_access_sensitive_index:
                activity_time = "Flexible — confirm access locally"
                schedule_status = "access_dependent_provisional"
            else:
                activity_time = "Time to be confirmed"
                schedule_status = "provisional_after_access_sensitive_stop"

            # Resolve source metadata at the final API-serialization boundary as
            # well as during flattening/discovery. This protects curated records
            # that were copied through a live-provider merge or carry empty source
            # fields. Only use the small explicit map of supported source links.
            final_source_metadata = curated_source_metadata(
                str(activity.get("title") or ""),
                str(activity.get("region") or activity_location or destination_name),
                destination_name,
            )
            final_source_url = (
                str(activity.get("source_url") or "").strip()
                or final_source_metadata.get("source_url")
            )
            final_source_name = (
                str(activity.get("source_name") or "").strip()
                or final_source_metadata.get("source_name")
            )
            final_verification_status = (
                activity.get("verification_status")
                if str(activity.get("source_url") or "").strip()
                else final_source_metadata.get("verification_status")
                or activity.get("verification_status", "not_specified")
            )

            # Preserve only source coordinates explicitly approved for mapping.
            # Coordinate-free and unverified records remain coordinate-free.
            try:
                activity_latitude = float(activity.get("latitude"))
                activity_longitude = float(activity.get("longitude"))
                activity_coordinates_valid = (
                    activity.get("map_ready") is True
                    and math.isfinite(activity_latitude)
                    and math.isfinite(activity_longitude)
                    and -90 <= activity_latitude <= 90
                    and -180 <= activity_longitude <= 180
                )
            except (TypeError, ValueError, OverflowError):
                activity_coordinates_valid = False
                activity_latitude = None
                activity_longitude = None

            activities_for_day.append({
                "time": activity_time,
                "schedule_status": schedule_status,
                "title": activity["title"],
                "location": activity_location,
                "region": goa_activity_locality(
                    str(activity.get("title") or ""),
                    str(activity.get("region") or destination_name),
                ),
                "category": activity["category"],
                "visit_duration_minutes": estimate_activity_visit_duration(activity),
                "visit_duration_status": "planning_estimate_not_official",
                "latitude": activity_latitude if activity_coordinates_valid else None,
                "longitude": activity_longitude if activity_coordinates_valid else None,
                "source_name": final_source_name,
                "source_url": final_source_url,
                "source_excerpt": activity.get("source_excerpt"),
                "heritage_relevance": activity.get("heritage_relevance", "curated"),
                "verification_status": final_verification_status or "not_specified",
                "access_note": (
                    "No direct road access to the beach shore; commonly reached by boat "
                    "or a forest trek. Confirm conditions, access, and return arrangements "
                    "locally."
                    if "butterfly beach" in str(activity.get("title", "")).casefold()
                    else activity.get("access_note")
                ),
                "entry_fee_status": fee_status,
                "estimated_entry_fee_per_person": estimated_entry_fee,
                "map_ready": activity_coordinates_valid,
                "feature_type": activity.get("feature_type"),
                "provider_locality": activity.get("provider_locality"),
                "distance_from_destination_m": activity.get(
                    "distance_from_destination_m"
                ),
            "locality_status": activity.get("locality_status"),
            "coordinate_source_name": activity.get("coordinate_source_name"),
            "coordinate_source_url": activity.get("coordinate_source_url"),
            "coordinate_result": activity.get("coordinate_result"),
            "coordinate_status": activity.get("coordinate_status"),
            "location_precision": activity.get("location_precision"),
            "sources": activity.get("sources", []),
            "evidence_notes": activity.get("evidence_notes", []),
            "description": activity.get("description"),
            "cost_currency": "INR",
            })


        actual_regions = list(dict.fromkeys(
            activity["region"] for activity in daily_activities
        ))
        day_region = (
            actual_regions[0]
            if len(actual_regions) == 1
            else ("Multiple regions" if actual_regions else "No verified activities found")
        )

        daily_costs = build_daily_cost_breakdown(
            activities_for_day, request.travelers
        )
        daily_routes = build_daily_routes(activities_for_day)
        daily_schedule = build_day_schedule(activities_for_day, daily_routes)

        # Be transparent when the requested interests only yield repetitive
        # verified options in a region. Do not force unrelated categories or
        # unsupported attractions just to make the day look more varied.
        base_day_notice = None
        if not activities_for_day:
            base_day_notice = (
                "No verified activities were found for this day. Check locally for "
                "additional options and confirm access before visiting."
            )
        elif first_access_sensitive_index is not None:
            base_day_notice = (
                "This day includes an access-sensitive stop that may require a boat, "
                "trek, or other locally confirmed approach. Its time is flexible, and "
                "later stops are provisional until access, return arrangements, and "
                "travel time are confirmed. Consider making this a standalone outing "
                "or removing later stops if timing cannot be confirmed."
            )
        elif any(
            activity.get("verification_status")
            == "geosearch_identity_and_nearby_locality_verified_access_unverified"
            for activity in activities_for_day
        ):
            base_day_notice = (
                "This day includes an attraction whose public access and opening "
                "hours have not been verified. Confirm entry arrangements locally "
                "before visiting. Visit times are flexible."
            )

        category_counts_for_day = {}
        for scheduled_activity in activities_for_day:
            category_key = normalize_interest(
                str(scheduled_activity.get("category") or "Other")
            )
            category_counts_for_day[category_key] = (
                category_counts_for_day.get(category_key, 0) + 1
            )
        repeated_category = next(
            (
                category for category, count in category_counts_for_day.items()
                if count >= 3
            ),
            None,
        )
        has_long_route_leg = any(
            route.get("long_leg_warning") for route in daily_routes
        )
        quality_notices = []
        if repeated_category and len(activities_for_day) >= 3:
            quality_notices.append(
                f"This day contains {category_counts_for_day[repeated_category]} "
                f"{repeated_category} stops. The planner kept to the selected interests "
                "and available eligible records rather than adding unrelated or "
                "unverified attractions. Consider choosing another interest or "
                "removing a stop if you prefer a more varied day."
            )
        if has_long_route_leg:
            quality_notices.append(
                "At least one planned transfer is 30 km or longer. Review the route "
                "before finalizing the day; driving estimates do not include live traffic."
            )
        if base_day_notice:
            quality_notices.insert(0, base_day_notice)
        final_day_notice = " ".join(quality_notices) if quality_notices else None

        itinerary.append({
            "day": day_index + 1,
            "date": current_date.isoformat(),
            "region": day_region,
            "activities": activities_for_day,
            "schedule": daily_schedule,
            "routes": daily_routes,
            "day_notice": final_day_notice,
            "estimated_costs": daily_costs,
        })

        # Carry the final stop forward only when the next day stays in this region.
        if activities_for_day and day_region != "Multiple regions":
            last_activity = activities_for_day[-1]
            try:
                latitude = float(last_activity.get("latitude"))
                longitude = float(last_activity.get("longitude"))
                if (
                    math.isfinite(latitude)
                    and math.isfinite(longitude)
                    and -90 <= latitude <= 90
                    and -180 <= longitude <= 180
                ):
                    previous_day_coordinates = (latitude, longitude)
                    previous_day_region = day_region
                else:
                    previous_day_coordinates = None
                    previous_day_region = None
            except (TypeError, ValueError):
                previous_day_coordinates = None
                previous_day_region = None
        else:
            previous_day_coordinates = None
            previous_day_region = None

    daily_budget = round(request.budget / effective_days, 2)
    total_estimated_cost = sum(
        day["estimated_costs"]["estimated_total_for_travelers"]
        for day in itinerary
    )
    budget_difference = round(request.budget - total_estimated_cost, 2)
    budget_summary = {
        "currency": "INR",
        "provided_budget": request.budget,
        "estimated_total_cost": total_estimated_cost,
        "remaining_budget": max(0, budget_difference),
        "over_budget_amount": max(0, -budget_difference),
        "within_budget": total_estimated_cost <= request.budget,
        "estimated_daily_budget_limit": daily_budget,
        "travelers": request.travelers,
        "cost_scope": (
            "Includes estimated attraction/activity entry fees, food, and local "
            "transport. Excludes accommodation, intercity travel, shopping, and "
            "optional extras unless represented as an activity fee."
        ),
        "pricing_note": (
            "Illustrative estimates only, not live prices or confirmed quotes. "
            "Verify actual ticket prices and local costs before travelling."
        ),
    }

    
    if is_curated and not any((
        is_geoapify, is_osm, is_wikipedia, is_official_local,
        is_india_discovery,
    )):
        notice = (
            "Recommendations are based on VoyageAI's built-in "
            "destination database. Interest balancing and regional "
            "grouping are planning suggestions, not verified routes "
            "or confirmed bookings. Check opening hours, travel times, "
            "ticket prices, and availability before travelling."
        )
        data_source = "curated_database"
        mode = "curated"

    elif is_curated and any((
        is_geoapify, is_osm, is_wikipedia, is_official_local,
        is_india_discovery,
    )):
        notice = (
            "Recommendations combine VoyageAI's curated destination database "
            "with dynamically discovered place records. Each activity retains "
            "source information where available. Map categories are not proof "
            "of heritage significance; verify source details, public access, "
            "opening hours, routes, and entry fees before travelling."
        )
        data_source = "curated_and_live_discovery"
        mode = "combined_discovery"

    elif sum((
        is_geoapify, is_osm, is_wikipedia, is_official_local,
        is_india_discovery,
    )) > 1:
        notice = (
            "Recommendations combine places discovered from multiple configured sources. "
            "Each activity retains its source information where available. Some records may "
            "be incomplete or unverified; check the source and confirm the exact location, "
            "public access, opening hours, routes, and entry fees before travelling. "
            "Budget figures are estimates."
        )
        data_source = "combined_discovery"
        mode = "combined_discovery"

    elif is_india_discovery:
        notice = (
            "Recommendations include eligible attraction records from "
            "VoyageAI's India-wide discovery catalogue. Records retain their "
            "source and locality evidence. Missing coordinates have not been "
            "invented; places without verified coordinates are not map-ready. "
            "Confirm public access, opening hours, routes, and entry fees "
            "before travelling."
        )
        data_source = "india_discovery"
        mode = "india_discovery"

    elif is_geoapify:
        notice = (
            "Place names and coordinates were dynamically retrieved from Geoapify using map data. "
            "Nearby settlements may appear when a village has few mapped places. Categories are discovery "
            "signals, not proof of historical significance; use each source link to verify details. "
            "Opening hours, routes, availability, and ticket prices are not verified; budget figures are estimates."
        )
        data_source = "geoapify"
        mode = "geoapify"

    elif is_osm:
        notice = (
            "Place names were retrieved from OpenStreetMap. Heritage and historic tags are prioritized, "
            "but map tags are not independent proof of historical significance and the map may be incomplete. "
            "Open the source link to review each mapped place. Entry fees are estimates, not live prices. "
            "Check opening hours, travel times, and local details before travelling."
        )
        data_source = "openstreetmap"
        mode = "osm"

    elif is_official_local:
        notice = (
            "Recommendations use named places documented by Government of India or Government of Karnataka sources "
            "stored as a limited offline fallback because online map/encyclopedia providers were unavailable. "
            "For Jambukeswara Temple and Melgiri Kemp Lingeshwara Temple, the government tourism page supports the attraction names, "
            "but exact coordinates and current public access are not verified; no coordinates have been invented. "
            "Opening hours, routes, and entry fees are also not verified. "
            "Ramteertha Palace has been reported as privately owned; confirm permission before planning a visit. "
            "Unknown entry fees are excluded from estimates, not treated as confirmed free entry. "
            "Food and local transport are illustrative estimates."
        )
        data_source = "official_local_records_fallback"
        mode = "official_local_fallback"

    elif is_wikipedia:
        notice = (
            "These named places were discovered through online Wikipedia encyclopedia records. "
            "Open each source link to review the available record. An online record is evidence that "
            "information exists, but is not independent confirmation of every historical claim; check "
            "official heritage or local sources before travelling. Opening hours and routes are not live-verified. "
            "Unknown entry fees are excluded from the budget, not treated as confirmed free entry; budget figures are estimates."
        )
        data_source = "wikipedia_online_records"
        mode = "online_records"

    else:
        notice = (
            "No named places with suitable online records were found through the configured map and "
            "encyclopedia sources. VoyageAI has not invented recommendations. Try including the district "
            "and state, or retry later; online records for lesser-known places may be incomplete."
        )
        data_source = "no_verified_results"
        mode = "no_results"


    review_required_activities = []
    review_required_titles = set()
    for activity in all_activities:
        title = str(activity.get("title", "")).strip()
        status = str(activity.get("verification_status") or "").casefold()
        heritage_status = str(activity.get("heritage_relevance") or "").casefold()
        if title and (
            "needs_review" in status
            or "needs review" in status
            or "needs_review" in heritage_status
            or "needs review" in heritage_status
            or status in {
                "government_source_found_access_not_verified",
                "article_found_coordinates_and_public_access_not_verified",
                "coordinates_near_destination_article_found_public_access_not_verified",
                "search_result_found_locality_and_access_not_verified",
            }
        ):
            review_required_titles.add(title)
            review_required_activities.append({
                "title": title,
                "region": activity.get("region"),
                "location": activity.get("location"),
                "source_name": activity.get("source_name"),
                "source_url": activity.get("source_url"),
                "source_excerpt": activity.get("source_excerpt"),
                "additional_sources": [
                    {
                        "source_name": ref.get("source_name"),
                        "source_url": ref.get("source_url"),
                    }
                    for ref in activity.get("additional_sources", [])
                    if isinstance(ref, dict) and ref.get("source_url")
                ],
                "heritage_relevance": activity.get("heritage_relevance"),
                "verification_status": activity.get("verification_status"),
                "latitude": None,
                "longitude": None,
            })

    unsourced_itinerary_titles = sorted({
        str(activity.get("title", "")).strip()
        for day in itinerary
        for activity in day.get("activities", [])
        if str(activity.get("title", "")).strip()
        and not str(activity.get("source_url") or "").strip()
        and str(activity.get("source_name") or "").strip() == "VoyageAI curated destination database"
    })
    if unsourced_itinerary_titles:
        notice += (
            f" Source quality note: {len(unsourced_itinerary_titles)} curated attraction(s) "
            "do not yet have an attached external source link: "
            + ", ".join(unsourced_itinerary_titles)
            + ". Treat these as database suggestions, not independently source-verified records; "
            "confirm exact location and access before travel."
        )

    if review_required_titles:
        review_names = ", ".join(sorted(review_required_titles))
        notice += (
            f" Verification note: {len(review_required_titles)} discovered "
            f"place(s) were excluded pending identity/location review: {review_names}. "
            "Their source references are available in review_candidates; they are "
            "not itinerary recommendations until identity and exact location can be verified."
        )

    empty_days = [day["day"] for day in itinerary if not day["activities"]]
    if empty_days:
        day_labels = ", ".join(str(day_number) for day_number in empty_days)
        notice += (
            f" Itinerary completeness: no verified activities were found for day(s) {day_labels}. "
            "VoyageAI has left those days unfilled rather than inventing attractions; "
            "check local tourism sources before planning additional visits."
        )

    if total_estimated_cost > request.budget:
        notice += (
            f" Budget warning: estimated known costs are ₹{total_estimated_cost:,.0f}, "
            f"which is ₹{total_estimated_cost - request.budget:,.0f} above the requested "
            f"₹{request.budget:,.0f} budget. Reduce trip duration or food/transport spending; "
            "unverified entry fees and excluded expenses may increase the actual cost."
        )

    result = {
        "destination": destination_name,
        "start_date": request.start_date.isoformat(),
        "days": effective_days,
        "requested_days": request.days,
        "travelers": request.travelers,
        "budget": request.budget,
        "interests": request.interests,
        "estimated_daily_budget": daily_budget,
        "budget_summary": budget_summary,
        "itinerary": itinerary,
        "mode": mode,
        "matched_destination": destination_key,
        "data_source": data_source,
        "live_data": data_source in (
            "geoapify", "openstreetmap", "wikipedia_online_records",
            "combined_discovery", "curated_and_live_discovery",
            "official_local_records_fallback", "india_discovery",
        ),
        "discovery_focus": "online_records_heritage_first_no_fabricated_attractions",
        "discovered_place_count": sum(
            len(day.get("activities", [])) for day in itinerary
        ),
        "review_candidates": review_required_activities,
        "notice": notice,
    }
    validate_generated_itinerary(result, request)
    return result


def validate_generated_itinerary(result: dict, request: TripRequest) -> None:
    """Verify generated duration and dates stay within the requested maximum."""
    days = result.get("itinerary")
    effective_days = result.get("days")
    if (
        not isinstance(days, list)
        or not isinstance(effective_days, int)
        or effective_days != request.days
        or len(days) != request.days
    ):
        raise HTTPException(
            status_code=500,
            detail="The generated itinerary has an incorrect number of days.",
        )
    seen_activities = []
    for index, day in enumerate(days):
        expected_date = (request.start_date + timedelta(days=index)).isoformat()
        if day.get("day") != index + 1 or day.get("date") != expected_date:
            raise HTTPException(
                status_code=500,
                detail="The generated itinerary contains inconsistent dates.",
            )
        activities = day.get("activities")
        if not isinstance(activities, list):
            raise HTTPException(
                status_code=500,
                detail="An itinerary day contains invalid activity data.",
            )
        for activity in activities:
            if not isinstance(activity, dict) or not activity.get("title"):
                raise HTTPException(
                    status_code=500,
                    detail="An itinerary activity is missing required details.",
                )
            if any(
                same_attraction_identity(activity, previous)
                for previous in seen_activities
            ):
                raise HTTPException(
                    status_code=500,
                    detail="The generated itinerary contains a repeated attraction.",
                )
            seen_activities.append(activity)


# ============================================================
# 12. API ENDPOINTS
# ============================================================

@app.get("/")
def root():
    return {
        "message": "Welcome to VoyageAI Travel Planner API",
        "version": APP_VERSION,
        "status": "running",
    }


@app.get("/api/health")
def health_check():
    return {
        "status": "healthy",
        "service": "VoyageAI",
        "version": APP_VERSION,
    }


from india_destinations import (
    INDIA_ADMINISTRATIVE_UNITS,
    get_india_destination_directory,
)


@app.get("/api/destinations/discover")
async def discover_destination_live(
    destination: str = Query(..., min_length=1, max_length=160),
    state: Optional[str] = Query(default=None, max_length=100),
    radius_m: int = Query(default=10000, ge=1000, le=50000),
):
    """Source-aware live attraction discovery; does not alter itinerary generation."""
    from india_discovery.discovery import discover_destination

    destination = destination.strip()
    if not destination:
        raise HTTPException(status_code=422, detail="Destination cannot be blank.")
    return await discover_destination(destination=destination, state=state, radius_m=radius_m)


@app.get("/api/destinations")
def get_destinations():
    """Return curated destinations and searchable India directory suggestions."""
    directory = get_india_destination_directory()

    return {
        # Preserve the original fields for existing frontend functionality.
        "count": len(DESTINATIONS),
        "destinations": [
            {
                "key": key,
                "name": value["name"],
                "regions": list(value["regions"].keys()),
            }
            for key, value in DESTINATIONS.items()
        ],

        # Additional India-wide directory fields.
        "administrative_unit_count": len(INDIA_ADMINISTRATIVE_UNITS),
        "directory_count": len(directory),
        "administrative_units": INDIA_ADMINISTRATIVE_UNITS,
        "directory": directory,
        "directory_note": (
            "Directory entries are destination suggestions. Attraction availability "
            "and travel details must be verified separately."
        ),
    }


@app.post("/api/trips/preview")
def create_trip_preview(request: TripRequest):
    return generate_trip_preview(request)


# ============================================================
# 13. SQLITE DATABASE AND SAVED TRIPS
# Existing database path and table structure are preserved.
# ============================================================

DATABASE_PATH = Path(os.getenv("VOYAGEAI_DATABASE_PATH", "")).expanduser() if os.getenv("VOYAGEAI_DATABASE_PATH", "").strip() else Path(__file__).resolve().parent / "voyageai.db"


@contextmanager
def get_db_connection():
    """Manage a SQLite connection and always close it."""
    connection = sqlite3.connect(str(DATABASE_PATH))
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_database():
    with get_db_connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS saved_trips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                destination TEXT NOT NULL,
                trip_data TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.commit()


initialize_database()

# Add account tables and ownership without deleting saved trips.
initialize_auth_database()
require_jwt_secret()


@app.post("/api/auth/register", status_code=201)
def register(payload: RegisterRequest):
    return register_account(payload)


@app.post("/api/auth/login")
def login(payload: LoginRequest):
    return login_account(payload)


@app.post("/api/trips/save")
def save_trip(
    payload: TripRequest,
    current_user: dict = Depends(get_current_user),
):
    trip_data = generate_trip_preview(payload)
    created_at = datetime.now(timezone.utc).isoformat()
    try:
        with get_db_connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO saved_trips
                    (destination, trip_data, created_at, user_id)
                VALUES (?, ?, ?, ?)
                """,
                (
                    trip_data["destination"],
                    json.dumps(trip_data, ensure_ascii=False),
                    created_at,
                    current_user["id"],
                ),
            )
            connection.commit()
            trip_id = cursor.lastrowid
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=500, detail="Unable to save the trip."
        ) from exc
    return {
        "message": "Trip saved successfully.",
        "id": trip_id,
        "destination": trip_data["destination"],
        "created_at": created_at,
        "trip": trip_data,
    }


@app.get("/api/trips")
def get_saved_trips(
    limit: int = 50,
    offset: int = 0,
    current_user: dict = Depends(get_current_user),
):
    if not 1 <= limit <= 100:
        raise HTTPException(
            status_code=422,
            detail="Limit must be between 1 and 100.",
        )
    if offset < 0:
        raise HTTPException(
            status_code=422,
            detail="Offset cannot be negative.",
        )

    try:
        with get_db_connection() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM saved_trips WHERE user_id = ?",
                (current_user["id"],),
            ).fetchone()[0]

            rows = connection.execute(
                """
                SELECT id, destination, trip_data, created_at
                FROM saved_trips
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (current_user["id"], limit, offset),
            ).fetchall()

        trips = []
        for row in rows:
            trips.append({
                "id": row["id"],
                "destination": row["destination"],
                "created_at": row["created_at"],
                "createdAt": row["created_at"],
                "trip": json.loads(row["trip_data"]),
            })

        return {
            "count": total,
            "limit": limit,
            "offset": offset,
            "trips": trips,
        }
    except (sqlite3.Error, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve saved trips.",
        ) from exc


@app.get("/api/trips/{trip_id}")
def get_saved_trip(
    trip_id: int,
    current_user: dict = Depends(get_current_user),
):
    try:
        with get_db_connection() as connection:
            row = connection.execute(
                """
                SELECT id, destination, trip_data, created_at
                FROM saved_trips
                WHERE id = ? AND user_id = ?
                """,
                (trip_id, current_user["id"]),
            ).fetchone()

        if row is None:
            raise HTTPException(status_code=404, detail="Saved trip not found.")

        return {
            "id": row["id"],
            "destination": row["destination"],
            "created_at": row["created_at"],
            "createdAt": row["created_at"],
            "trip": json.loads(row["trip_data"]),
        }
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500, detail="Saved trip data could not be read."
        ) from exc
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=500, detail="Unable to retrieve the saved trip."
        ) from exc


@app.delete("/api/trips/{trip_id}")
def delete_saved_trip(
    trip_id: int,
    current_user: dict = Depends(get_current_user),
):
    try:
        with get_db_connection() as connection:
            cursor = connection.execute(
                """
                DELETE FROM saved_trips
                WHERE id = ? AND user_id = ?
                """,
                (trip_id, current_user["id"]),
            )
            connection.commit()

        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Saved trip not found.")

        return {
            "message": "Saved trip deleted successfully.",
            "id": trip_id,
        }
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=500, detail="Unable to delete the saved trip."
        ) from exc
