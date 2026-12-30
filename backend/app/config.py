"""Runtime configuration, read from environment variables."""

import ipaddress
import os


def _list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://a11y:a11y@localhost:5432/a11ypilot")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# Hosts that may resolve to private addresses (the bundled sample site, local dev).
# Everything else that resolves to a private, loopback or link-local address is refused.
ALLOWED_PRIVATE_HOSTS = set(_list("ALLOWED_PRIVATE_HOSTS", "sample-site,localhost,127.0.0.1"))

# Public addresses or ranges to refuse as well. Set it to the network's own public address: many
# routers show their admin page there to anyone inside, and the scanner is inside.
BLOCKED_ADDRESSES = [ipaddress.ip_network(a, strict=False) for a in _list("BLOCKED_ADDRESSES")]

MAX_PAGES_LIMIT = int(os.getenv("MAX_PAGES_LIMIT", "300"))
PAGE_TIMEOUT_MS = int(os.getenv("PAGE_TIMEOUT_MS", "15000"))
# Max interactive controls (menus, dialogs, disclosures) opened per page before re-scanning.
MAX_INTERACTIONS = int(os.getenv("MAX_INTERACTIONS", "4"))

# Public demo. Anyone may scan public sites, but fixing installs and builds the project under
# repair, which runs its code, so fixes run only on the bundled sample site and on the
# repositories listed in DEMO_REPOS. Pull requests are off.
PUBLIC_DEMO = os.getenv("PUBLIC_DEMO", "").lower() not in ("", "0", "false", "no")
DEMO_REPOS = set(_list("DEMO_REPOS"))
# Scans that may be queued or crawling at once (0 = no limit), so one visitor can't fill the queue.
MAX_ACTIVE_SCANS = int(os.getenv("MAX_ACTIVE_SCANS", "0"))
# Of those, how many one visitor may have (public demo only; 0 = no limit).
MAX_SCANS_PER_VISITOR = int(os.getenv("MAX_SCANS_PER_VISITOR", "2"))
# A visitor id is easy to change, so one network address has a limit too (public demo only;
# 0 = no limit). Higher, because several people can share an address.
MAX_SCANS_PER_ADDRESS = int(os.getenv("MAX_SCANS_PER_ADDRESS", "6"))
MAX_RUNS_PER_ADDRESS = int(os.getenv("MAX_RUNS_PER_ADDRESS", "2"))

# Fix runs that may be queued or running at once (0 = no limit). There is one fix worker, so on a
# public demo a long queue only makes every visitor wait.
MAX_ACTIVE_RUNS = int(os.getenv("MAX_ACTIVE_RUNS", "0"))
# Where the bundled sample site is served; a scan of it can be fixed without naming a repository.
SAMPLE_SITE_HOSTS = set(_list("SAMPLE_SITE_HOSTS", "sample-site,localhost,127.0.0.1"))

CORS_ORIGINS = _list("CORS_ORIGINS", "*")
