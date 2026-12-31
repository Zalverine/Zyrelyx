"""URL guard: what may be scanned, and which links count as the same site."""

import pytest

from app import safety


@pytest.mark.parametrize("address, public", [
    ("8.8.8.8", True),
    ("2606:4700:4700::1111", True),
    ("127.0.0.1", False),
    ("10.0.0.5", False),
    ("169.254.169.254", False),  # cloud metadata
    ("100.101.102.103", False),  # shared address space: Tailscale
    ("0.0.0.0", False),
    ("224.0.0.1", False),
    ("::1", False),
    ("fd7a:115c:a1e0::1", False),  # Tailscale over IPv6
    ("fe80::1%eth0", False),
    ("::ffff:10.0.0.5", False),  # IPv4 in IPv6 clothing
    ("::ffff:8.8.8.8", True),
    ("64:ff9b::7f00:1", False),
    ("2002:7f00:1::", False),
    ("fec0::1", False),
    ("::127.0.0.1", False),
    ("168.63.129.16", False),  # Azure's metadata address
])
def test_only_public_addresses_count_as_public(address, public):
    assert safety.is_public_ip(address) is public


@pytest.mark.parametrize("url", [
    "http://127.0.0.2/", "http://2130706433/", "http://0x7f.1/", "http://[::1]/", "http://100.64.0.1:9443/",
    "file:///etc/passwd", "javascript:alert(1)", "ftp://8.8.8.8/", "http://user:pw@8.8.8.8/", "http://@8.8.8.8/",
    "http://[oops", "http://" + "a" * 70 + ".com/", "http://8.8.8.8:99999/", "http://", "", "http://8.8.8.8/" + "a" * 2100,
])
def test_unsafe_or_broken_urls_are_refused_not_crashed_on(url):
    with pytest.raises(safety.UnsafeURL):
        safety.check_url(url)


def test_typed_addresses_are_completed_and_normalised():
    assert safety.check_url("8.8.8.8") == "https://8.8.8.8/"
    assert safety.check_url("8.8.8.8:8080/a/") == "http://8.8.8.8:8080/a"
    assert safety.check_url(" https://8.8.8.8:443/#top ") == "https://8.8.8.8/"


def test_a_host_with_any_private_address_is_refused(monkeypatch):
    answers = [(2, 1, 6, "", ("8.8.8.8", 0)), (2, 1, 6, "", ("10.0.0.5", 0))]
    monkeypatch.setattr(safety.socket, "getaddrinfo", lambda *a, **k: answers)
    with pytest.raises(safety.UnsafeURL):
        safety.resolve_public("mixed.example")


def test_the_proxy_connects_only_to_an_address_it_checked(monkeypatch):
    """DNS rebinding: a name that is public when checked and private a moment later."""
    import asyncio

    from app import netguard

    answers = iter(["8.8.8.8", "10.0.0.5"])
    monkeypatch.setattr(safety.socket, "getaddrinfo", lambda h, p, **k: [(2, 1, 6, "", (next(answers), p))])
    connected = []

    async def connect(host, port):
        connected.append(host)

    monkeypatch.setattr(netguard.asyncio, "open_connection", connect)
    guard = netguard.NetGuard.__new__(netguard.NetGuard)
    guard.extra_hosts = guard.allowed = ()
    asyncio.run(guard._connect("rebind.example", 80))
    with pytest.raises(safety.UnsafeURL):
        asyncio.run(guard._connect("rebind.example", 80))
    assert connected == ["8.8.8.8"]  # the address, never the name again


def test_broken_and_oversized_links_are_skipped():
    base, origin = "https://a.example/x/", "https://a.example"
    assert safety.same_site_link(base, "http://[oops", origin) is None
    assert safety.same_site_link(base, "/q?" + "a" * 3000, origin) is None
    assert safety.same_site_link(base, "https://b.example/", origin) is None
    assert safety.same_site_link(base, " ../y#z ", origin) == "https://a.example/y"


def test_same_site_covers_www_scheme_and_subdomains_only():
    assert safety.same_site("http://example.com", "https://www.example.com")
    assert safety.same_site("https://example.com", "https://shop.example.com")
    assert not safety.same_site("https://example.com", "https://login.other.com")
    assert not safety.same_site("https://ample.com", "https://example.com")


def test_the_networks_own_public_address_can_be_refused_too(monkeypatch):
    """A home router often shows its admin page on that address to anyone inside."""
    import ipaddress

    monkeypatch.setattr(safety, "BLOCKED_ADDRESSES", [ipaddress.ip_network("8.8.8.8/32")])
    assert not safety.is_public_ip("8.8.8.8") and not safety.is_public_ip("::ffff:8.8.8.8")
    assert safety.is_public_ip("8.8.4.4") and safety.is_public_ip("2606:4700:4700::1111")
