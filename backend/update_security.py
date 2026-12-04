
from pathlib import Path
import re

MAIN_FILE = Path(__file__).resolve().parent / "main.py"

source = MAIN_FILE.read_text(encoding="utf-8")

# ------------------------------------------------------------
# 1. Add required imports
# ------------------------------------------------------------

if "import os\n" not in source:
    source = source.replace(
        "import math\n",
        "import math\nimport os\n",
        1,
    )

source = source.replace(
    "from fastapi import FastAPI, HTTPException",
    "from fastapi import FastAPI, HTTPException, Request",
    1,
)

# ------------------------------------------------------------
# 2. Make CORS configurable
# ------------------------------------------------------------

old_cors = '''app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)'''

new_cors = '''# Configure frontend origins through VOYAGEAI_CORS_ORIGINS.
# Defaults are for local development only.
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "VOYAGEAI_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)'''

if old_cors in source:
    source = source.replace(old_cors, new_cors, 1)
elif "CORS_ORIGINS =" not in source:
    raise RuntimeError("Could not locate the original CORS block.")

# ------------------------------------------------------------
# 3. Add a streaming request-body limit
# ------------------------------------------------------------

if "class RequestBodyLimitMiddleware" not in source:
    middleware = '''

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
'''

    marker = "@app.exception_handler(RequestValidationError)"
    if marker not in source:
        raise RuntimeError("Could not locate the validation handler.")

    source = source.replace(marker, middleware + "\n\n" + marker, 1)

# ------------------------------------------------------------
# 4. Strengthen TripRequest validation
# ------------------------------------------------------------

source = source.replace(
    "from pydantic import BaseModel, Field, field_validator",
    "from pydantic import BaseModel, ConfigDict, Field, field_validator",
    1,
)

if "model_config = ConfigDict" not in source:
    source = source.replace(
        "class TripRequest(BaseModel):\n",
        """class TripRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
""",
        1,
    )

source = source.replace(
    "interests: List[str] = Field(default_factory=list, max_length=15)",
    """interests: List[str] = Field(default_factory=list, max_length=15)""",
    1,
)

# Add a per-interest length check while preserving existing cleaning.
old_interest_validator = '''    @field_validator("interests")
    @classmethod
    def clean_interests(cls, values):
        cleaned = []'''

new_interest_validator = '''    @field_validator("interests")
    @classmethod
    def clean_interests(cls, values):
        for value in values:
            if not isinstance(value, str):
                raise ValueError("Each interest must be text.")
            if len(value) > 60:
                raise ValueError("Each interest must be 60 characters or fewer.")

        cleaned = []'''

if old_interest_validator in source:
    source = source.replace(
        old_interest_validator,
        new_interest_validator,
        1,
    )
elif "Each interest must be 60 characters or fewer." not in source:
    raise RuntimeError("Could not locate the interests validator.")

# ------------------------------------------------------------
# 5. Add pagination to GET /api/trips
# ------------------------------------------------------------

start = source.find('@app.get("/api/trips")')
end = source.find('@app.get("/api/trips/{trip_id}")', start)

if start == -1 or end == -1:
    raise RuntimeError("Could not locate the saved-trips endpoint.")

new_list_endpoint = '''@app.get("/api/trips")
def get_saved_trips(
    limit: int = 50,
    offset: int = 0,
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
                "SELECT COUNT(*) FROM saved_trips"
            ).fetchone()[0]

            rows = connection.execute(
                """
                SELECT id, destination, trip_data, created_at
                FROM saved_trips
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()

        trips = []
        for row in rows:
            trip_data = json.loads(row["trip_data"])
            trips.append({
                "id": row["id"],
                "destination": row["destination"],
                "created_at": row["created_at"],
                "createdAt": row["created_at"],
                "trip": trip_data,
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


'''

source = source[:start] + new_list_endpoint + source[end:]

# ------------------------------------------------------------
# 6. Save updated file
# ------------------------------------------------------------

MAIN_FILE.write_text(source, encoding="utf-8")

print("VoyageAI main.py updated successfully.")
print("Existing destination and itinerary functions were preserved.")
print("SQLite database file was not modified.")
