import os
from datetime import timedelta
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_DIR / ".env"


def load_private_environment() -> None:
    """Load local private settings without replacing Passenger variables."""
    if not ENV_FILE.is_file():
        return

    for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name and name.replace("_", "").isalnum():
            os.environ.setdefault(name, value)


load_private_environment()


class Config:
    """Runtime configuration for a private, server-hosted Cortex instance."""

    BASE_DIR = PROJECT_DIR
    DATA_DIR = BASE_DIR / "data"
    DATA_DIR.mkdir(exist_ok=True)

    SECRET_KEY = os.environ.get("SECRET_KEY")
    if not SECRET_KEY:
        raise RuntimeError("SECRET_KEY is required.")

    raw_database_url = os.environ.get("DATABASE_URL")
    SQLALCHEMY_DATABASE_URI = (
        raw_database_url
        if raw_database_url and "://" in raw_database_url
        else f"sqlite:///{DATA_DIR / 'cortex.db'}"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Wait for SQLite locks instead of failing with "database is locked".
    SQLALCHEMY_ENGINE_OPTIONS = (
        {"connect_args": {"timeout": 30}}
        if SQLALCHEMY_DATABASE_URI.startswith("sqlite")
        else {}
    )

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "true").lower() == "true"
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=30)
    WTF_CSRF_TIME_LIMIT = 3600

    RATELIMIT_HEADERS_ENABLED = False
    raw_rate_limit_storage = os.environ.get("RATELIMIT_STORAGE_URI", "memory://")
    RATELIMIT_STORAGE_URI = (
        raw_rate_limit_storage
        if raw_rate_limit_storage == "memory://" or "://" in raw_rate_limit_storage
        else "memory://"
    )

    SETUP_TOKEN = os.environ.get("SETUP_TOKEN")
