
"""VoyageAI authentication and saved-trip ownership helpers."""

import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

import jwt
from dotenv import load_dotenv
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pwdlib import PasswordHash

load_dotenv(Path(__file__).resolve().parent / ".env")

DATABASE_PATH = Path(os.getenv("VOYAGEAI_DATABASE_PATH", "")).expanduser() if os.getenv("VOYAGEAI_DATABASE_PATH", "").strip() else Path(__file__).resolve().parent / "voyageai.db"
JWT_SECRET = os.getenv("VOYAGEAI_JWT_SECRET", "").strip()
JWT_ALGORITHM = "HS256"
TOKEN_MINUTES = 60

password_hasher = PasswordHash.recommended()
# Reuse a dummy hash to avoid extra hashing work for unknown email addresses.
DUMMY_PASSWORD_HASH = password_hasher.hash(
    "dummy-password-used-only-for-timing-consistency"
)
bearer_scheme = HTTPBearer(auto_error=False)


@contextmanager
def get_auth_connection():
    """Manage an authentication database connection and always close it."""
    connection = sqlite3.connect(str(DATABASE_PATH), timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_auth_database():
    """Add authentication tables without deleting existing trips."""
    with get_auth_connection() as connection:
        connection.execute("PRAGMA busy_timeout = 15000")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL
            )
            """
        )

        columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(saved_trips)"
            ).fetchall()
        }
        if "user_id" not in columns:
            connection.execute(
                "ALTER TABLE saved_trips ADD COLUMN user_id INTEGER "
                "REFERENCES users(id)"
            )

        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_saved_trips_user_id
            ON saved_trips(user_id)
            """
        )


def require_jwt_secret():
    if not JWT_SECRET:
        raise RuntimeError(
            "VOYAGEAI_JWT_SECRET is missing. Set it in backend/.env."
        )


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(..., min_length=5, max_length=254)
    password: str = Field(..., min_length=12, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("Enter a valid email address.")
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("Password cannot start or end with spaces.")
        return value


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(..., min_length=5, max_length=254)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("Enter a valid email address.")
        return value


def create_access_token(user_id: int) -> str:
    require_jwt_secret()
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "iat": now,
        "exp": now + timedelta(minutes=TOKEN_MINUTES),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def get_current_user(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(bearer_scheme),
    ],
) -> dict:
    require_jwt_secret()

    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = jwt.decode(
            credentials.credentials,
            JWT_SECRET,
            algorithms=[JWT_ALGORITHM],
            options={"require": ["sub", "exp", "iat"]},
        )
        user_id = int(payload["sub"])
    except (jwt.InvalidTokenError, ValueError, TypeError, KeyError):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    with get_auth_connection() as connection:
        user = connection.execute(
            "SELECT id, email FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()

    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return {"id": user["id"], "email": user["email"]}


def register_account(payload: RegisterRequest) -> dict:
    """Create an account and let only the first account claim legacy trips."""
    require_jwt_secret()
    password_hash = password_hasher.hash(payload.password)
    created_at = datetime.now(timezone.utc).isoformat()

    try:
        with get_auth_connection() as connection:
            # Serialize account creation so simultaneous registrations
            # cannot both claim unassigned legacy trips.
            connection.execute("BEGIN IMMEDIATE")

            existing = connection.execute(
                "SELECT id FROM users WHERE email = ?",
                (payload.email,),
            ).fetchone()
            if existing:
                raise HTTPException(
                    status_code=409,
                    detail="An account with this email already exists.",
                )

            user_count = connection.execute(
                "SELECT COUNT(*) FROM users"
            ).fetchone()[0]

            cursor = connection.execute(
                """
                INSERT INTO users (email, password_hash, created_at)
                VALUES (?, ?, ?)
                """,
                (payload.email, password_hash, created_at),
            )
            user_id = cursor.lastrowid

            marker = connection.execute(
                """
                SELECT setting_value FROM app_settings
                WHERE setting_key = 'legacy_trips_claimed'
                """
            ).fetchone()

            if user_count == 0 and marker is None:
                connection.execute(
                    """
                    UPDATE saved_trips SET user_id = ?
                    WHERE user_id IS NULL
                    """,
                    (user_id,),
                )
                connection.execute(
                    """
                    INSERT INTO app_settings (setting_key, setting_value)
                    VALUES ('legacy_trips_claimed', 'true')
                    """
                )

        token = create_access_token(user_id)
        return {
            "message": "Account created successfully.",
            "user": {"id": user_id, "email": payload.email},
            "access_token": token,
            "token_type": "bearer",
            "expires_in": TOKEN_MINUTES * 60,
        }

    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail="An account with this email already exists.",
        ) from exc


def login_account(payload: LoginRequest) -> dict:
    require_jwt_secret()

    with get_auth_connection() as connection:
        user = connection.execute(
            """
            SELECT id, email, password_hash
            FROM users WHERE email = ?
            """,
            (payload.email,),
        ).fetchone()

    # Use the same public error for unknown emails and wrong passwords.
    stored_hash = (
        user["password_hash"] if user is not None
        else DUMMY_PASSWORD_HASH
    )
    password_matches = password_hasher.verify(
        payload.password, stored_hash
    )

    if user is None or not password_matches:
        raise HTTPException(
            status_code=401,
            detail="Invalid email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = create_access_token(user["id"])
    return {
        "message": "Login successful.",
        "user": {"id": user["id"], "email": user["email"]},
        "access_token": token,
        "token_type": "bearer",
        "expires_in": TOKEN_MINUTES * 60,
    }

