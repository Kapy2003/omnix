from __future__ import annotations

import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()

_DEV_SECRET_FALLBACK = "omnix-dev-only-secret-change-in-production-32bytes"
_DEV_ADMIN_PASSWORD = "Admin@12345"


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    app_env: str
    database_url: str
    session_secret: str
    session_ttl_seconds: int
    cookie_secure: bool
    admin_email: str
    admin_name: str
    admin_password: str
    auto_submit_poll_seconds: int
    rate_limit_max_attempts: int
    rate_limit_window_seconds: int


def load_settings() -> Settings:
    app_env = os.getenv("APP_ENV", "development").strip().lower()
    raw_db = os.getenv("DATABASE_URL", "sqlite:///./omnix.db").strip()
    session_secret = os.getenv("OMNIX_SESSION_SECRET", "").strip()
    admin_password = os.getenv("OMNIX_ADMIN_PASSWORD", "").strip()

    if app_env == "production":
        if len(session_secret) < 32:
            raise RuntimeError(
                "OMNIX_SESSION_SECRET must be set (>= 32 chars) in production."
            )
        if len(admin_password) < 8 or admin_password == _DEV_ADMIN_PASSWORD:
            raise RuntimeError(
                "OMNIX_ADMIN_PASSWORD must be explicitly configured (>= 8 chars) in production."
            )
    else:
        if not session_secret:
            session_secret = _DEV_SECRET_FALLBACK
        if not admin_password:
            admin_password = _DEV_ADMIN_PASSWORD

    return Settings(
        app_env=app_env,
        database_url=raw_db,
        session_secret=session_secret,
        session_ttl_seconds=int(os.getenv("OMNIX_SESSION_TTL_SECONDS", "43200")),
        cookie_secure=_parse_bool(
            os.getenv("OMNIX_COOKIE_SECURE"), default=(app_env == "production")
        ),
        admin_email=os.getenv("OMNIX_ADMIN_EMAIL", "admin@omnix.local").strip().lower(),
        admin_name=os.getenv("OMNIX_ADMIN_NAME", "Omnix Admin").strip(),
        admin_password=admin_password,
        auto_submit_poll_seconds=max(
            1, int(os.getenv("OMNIX_AUTO_SUBMIT_POLL_SECONDS", "5"))
        ),
        rate_limit_max_attempts=max(
            3, int(os.getenv("OMNIX_RATE_LIMIT_MAX_ATTEMPTS", "15"))
        ),
        rate_limit_window_seconds=max(
            10, int(os.getenv("OMNIX_RATE_LIMIT_WINDOW_SECONDS", "60"))
        ),
    )


settings = load_settings()
