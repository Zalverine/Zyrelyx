"""Runtime configuration, read from environment variables."""

import os


def _list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://a11y:a11y@localhost:5432/a11ypilot")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# Hosts that may resolve to private addresses (the bundled sample site, local dev).
# Everything else that resolves to a private, loopback or link-local address is refused.
ALLOWED_PRIVATE_HOSTS = set(_list("ALLOWED_PRIVATE_HOSTS", "sample-site,localhost,127.0.0.1"))

MAX_PAGES_LIMIT = int(os.getenv("MAX_PAGES_LIMIT", "300"))
PAGE_TIMEOUT_MS = int(os.getenv("PAGE_TIMEOUT_MS", "15000"))
# Max interactive controls (menus, dialogs, disclosures) opened per page before re-scanning.
MAX_INTERACTIONS = int(os.getenv("MAX_INTERACTIONS", "4"))

CORS_ORIGINS = _list("CORS_ORIGINS", "*")
