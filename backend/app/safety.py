"""Guards for untrusted URLs.

Scan targets are user input, so browser workers must not be usable to reach internal
services (cloud metadata endpoints, databases, admin panels on the private network).
"""

from __future__ import annotations

import ipaddress
import re
import socket
import time
from urllib.parse import urldefrag, urljoin, urlparse

from .config import ALLOWED_PRIVATE_HOSTS, BLOCKED_ADDRESSES

# Longer links are skipped: Postgres cannot index them, and real pages do not need them.
MAX_URL_LENGTH = 2000


class UnsafeURL(ValueError):
    pass


def is_public_ip(value: str) -> bool:
    """True only for addresses on the public internet.

    `is_global` is the allow-list form: besides private, loopback and link-local ranges it
    also refuses shared address space (100.64.0.0/10), which Tailscale uses for a tailnet.
    """
    ip = ipaddress.ip_address(value.split("%")[0])
    if ip.version == 6:
        # An IPv6 form of an IPv4 address (mapped, 6to4, NAT64) is as private as what it wraps.
        inner = ip.ipv4_mapped or ip.sixtofour
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return is_public_ip(str(inner))
        if ip.is_site_local:  # fec0::/10: deprecated, still private
            return False
    # Azure serves machine metadata and credentials to its VMs on this otherwise public address.
    if str(ip) == "168.63.129.16":
        return False
    if any(ip in network for network in BLOCKED_ADDRESSES):
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def resolve_public(host: str, port: int | None = None) -> list[str]:
    """Addresses of `host`. Raises UnsafeURL if it does not resolve or any address is not public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:  # UnicodeError: a label too long for DNS
        raise UnsafeURL(f"no website was found at {host!r}. Check the address") from exc
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses or not all(is_public_ip(a) for a in addresses):
        raise UnsafeURL(f"{host!r} is a private or reserved address, and only public websites can be scanned")
    return addresses


_CACHE_S = 60
_verdicts: dict[str, tuple[float, bool]] = {}


def host_allowed(host: str | None) -> bool:
    """Quick check used to refuse requests early. The browser's proxy (netguard.py) makes the
    binding check, on the address it actually connects to."""
    if not host:
        return False
    if host in ALLOWED_PRIVATE_HOSTS:
        return True
    now = time.monotonic()
    hit = _verdicts.get(host)
    if hit and hit[0] > now:
        return hit[1]
    try:
        resolve_public(host)
        ok = True
    except UnsafeURL:
        ok = False
    if len(_verdicts) > 2000:
        _verdicts.clear()
    _verdicts[host] = (now + _CACHE_S, ok)
    return ok


def check_url(url: str) -> str:
    """Return the normalised URL or raise UnsafeURL."""
    url = url.strip()
    if len(url) > MAX_URL_LENGTH:
        raise UnsafeURL("the URL is too long")
    # People type "example.com"; "host:port" must not be read as a scheme.
    if not re.match(r"^[a-z][a-z0-9+.-]*:(?!\d)", url, re.I):
        url = ("http://" if re.match(r"^[^/]+:\d", url) else "https://") + url.lstrip("/")
    try:
        parsed = urlparse(url)
        host, _ = parsed.hostname, parsed.port
    except ValueError as exc:
        raise UnsafeURL("that is not a valid URL") from exc
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURL("only http and https URLs can be scanned")
    if not host or re.search(r"[\s\x00-\x1f\\\\]", parsed.netloc):
        raise UnsafeURL("that is not a web address. Try one like https://example.com")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeURL("URLs with credentials are not allowed")
    if host not in ALLOWED_PRIVATE_HOSTS:
        resolve_public(host)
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
    netloc = p.netloc.lower()
    default_port = {"http": ":80", "https": ":443"}.get(p.scheme)
    if default_port and netloc.endswith(default_port):
        netloc = netloc[: -len(default_port)]
    return f"{p.scheme}://{netloc}{path}{query}"


def same_site(a: str, b: str) -> bool:
    """Whether two origins are one site for a person who typed one and landed on the other:
    http or https, with or without "www.", or a subdomain of the other."""
    ha, hb = (urlparse(o).hostname or "" for o in (a, b))
    ha, hb = ha.removeprefix("www."), hb.removeprefix("www.")
    return bool(ha and hb) and (ha == hb or ha.endswith("." + hb) or hb.endswith("." + ha))


SKIP_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".pdf", ".zip",
    ".mp4", ".mp3", ".css", ".js", ".json", ".xml", ".woff", ".woff2",
)


def same_site_link(base: str, href: str, origin: str) -> str | None:
    """Resolve href against base; return it only if it is a crawlable page on the same origin."""
    if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
        return None
    try:
        absolute = normalise(urljoin(base, href.strip()))
    except ValueError:  # "http://[oops": broken links are common on real pages
        return None
    if origin_of(absolute) != origin or len(absolute) > MAX_URL_LENGTH or not absolute.isprintable():
        return None
    if urlparse(absolute).path.lower().endswith(SKIP_EXTENSIONS):
        return None
    return absolute
