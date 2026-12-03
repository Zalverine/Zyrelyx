"""Guards for untrusted URLs.

Scan targets are user input, so browser workers must not be usable to reach internal
services (cloud metadata endpoints, databases, admin panels on the private network).
"""

from __future__ import annotations

import ipaddress
import socket
from functools import lru_cache
from urllib.parse import urldefrag, urljoin, urlparse

from .config import ALLOWED_PRIVATE_HOSTS


class UnsafeURL(ValueError):
    pass


@lru_cache(maxsize=1024)
def _resolves_to_private(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise UnsafeURL(f"cannot resolve host {host!r}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return True
    return False


def host_allowed(host: str | None) -> bool:
    if not host:
        return False
    if host in ALLOWED_PRIVATE_HOSTS:
        return True
    try:
        return not _resolves_to_private(host)
    except UnsafeURL:
        return False


def check_url(url: str) -> str:
    """Return the normalised URL or raise UnsafeURL."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURL("only http and https URLs can be scanned")
    if not parsed.hostname:
        raise UnsafeURL("URL has no host")
    if parsed.username or parsed.password:
        raise UnsafeURL("URLs with credentials are not allowed")
    if not host_allowed(parsed.hostname):
        raise UnsafeURL(f"host {parsed.hostname!r} resolves to a private or reserved address")
    return normalise(url)


def origin_of(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def normalise(url: str) -> str:
    """Drop fragments and trailing slashes so the same page is not crawled twice."""
    url, _ = urldefrag(url.strip())
    p = urlparse(url)
    path = p.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    query = f"?{p.query}" if p.query else ""
    return f"{p.scheme}://{p.netloc.lower()}{path}{query}"


SKIP_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".pdf", ".zip",
    ".mp4", ".mp3", ".css", ".js", ".json", ".xml", ".woff", ".woff2",
)


def same_site_link(base: str, href: str, origin: str) -> str | None:
    """Resolve href against base; return it only if it is a crawlable page on the same origin."""
    if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
        return None
    absolute = normalise(urljoin(base, href))
    if origin_of(absolute) != origin:
        return None
    if urlparse(absolute).path.lower().endswith(SKIP_EXTENSIONS):
        return None
    return absolute
