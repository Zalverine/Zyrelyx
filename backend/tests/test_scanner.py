"""The scanner against hostile and broken pages. Needs Chromium: pytest -m integration

evil.test stands for a public site (allowed by name); 127.0.0.2 stands for an internal
service that no page may reach.
"""

import os
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytestmark = pytest.mark.integration

HEAD = "<html lang=en><title>x</title>"
hits: list[str] = []


def _serve(address, handler):
    server = ThreadingHTTPServer((address, 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Internal(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def handle(self):
        hits.append("connection")  # also one that does not speak HTTP
        super().handle()

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"<title>INTERNAL</title>")


@pytest.fixture(scope="module")
def site():
    from app import netguard, safety

    internal = _serve("127.0.0.2", Internal)
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.2", 0))
    udp_address = "127.0.0.2:%d" % udp.getsockname()[1]
    threading.Thread(target=lambda: [hits.append(f"udp {udp.recv(2000)[:8]}") for _ in iter(int, 1)], daemon=True).start()
    secret = f"127.0.0.2:{internal.server_port}"
    pages = {
        "/ok": (200, {}, HEAD + "<main><h1>ok</h1></main>"),
        "/redirect": (302, {"Location": f"http://{secret}/redirect"}, ""),
        "/redirect-chain": (302, {"Location": "/redirect"}, ""),
        "/image": (200, {}, HEAD + "<img alt='' src='/redirect'>"),
        "/frame": (200, {}, HEAD + "<iframe title=f src='/redirect'></iframe>"),
        "/script": (200, {}, HEAD + f"<script>location='http://{secret}/script'</script>"),
        "/websocket": (200, {}, HEAD + f"<script>new WebSocket('ws://{secret}/ws')</script>"),
        "/worker": (200, {}, HEAD + "<script>new Worker('/worker.js')</script>"),
        "/worker.js": (200, {"Content-Type": "text/javascript"}, f"fetch('http://{secret}/worker',{{mode:'no-cors'}})"),
        "/import": (200, {}, HEAD + "<style>@import url(/redirect);body{background:url(/redirect)}</style>"),
        "/refresh": (200, {}, HEAD + "<meta http-equiv=refresh content='0;url=/redirect'>"),
        "/numeric": (200, {}, HEAD + f"<img alt='' src='http://2130706434:{internal.server_port}/n'>"),
        "/webrtc": (200, {}, HEAD + f"<script>const p=new RTCPeerConnection({{iceServers:[{{urls:'stun:{udp_address}'}}]}});"
                    "p.createDataChannel('x');p.createOffer().then(o=>p.setLocalDescription(o))</script>"),
        # WebRTC over TCP; the slow image keeps the page open long enough for it to connect.
        "/turn-tcp": (200, {}, HEAD + f"<img alt='' src='/slow'><script>const p=new RTCPeerConnection({{iceServers:[{{"
                      f"urls:'turn:{secret}?transport=tcp',username:'u',credential:'p'}}]}});"
                      "p.createDataChannel('x');p.createOffer().then(o=>p.setLocalDescription(o))</script>"),
        "/slow": (200, {}, ""),
        "/shared-worker": (200, {}, HEAD + "<script>new SharedWorker('/worker.js')</script>"),
        "/preload": (200, {"Link": f"<http://{secret}/p>; rel=preload; as=image, </redirect>; rel=preload; as=style"}, HEAD),
        "/endless": (200, {}, HEAD + "<script>onload=()=>setTimeout(()=>{for(;;);},50)</script>"),
        "/file": (200, {"Content-Type": "application/zip"}, "zip"),
        "/json": (200, {"Content-Type": "application/json"}, "{}"),
        "/forbidden": (403, {}, HEAD),
        "/broken": (500, {}, HEAD),
        "/menus": (200, {}, HEAD + "<main><h1>m</h1>" + "".join(
            f"<button aria-expanded=false onclick=\"this.setAttribute('aria-expanded','true')\">b{i}</button>"
            for i in range(4)) + "</main>"),
        "/fake-menu": (200, {}, HEAD + "<main><h1>m</h1><button aria-expanded=false onclick=\"location='/bad'\">go</button></main>"),
        "/bad": (200, {}, HEAD + "<img src=x><img src=y>"),
    }

    class Evil(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/slow":
                time.sleep(2)
            code, headers, body = pages.get(self.path, (404, {}, HEAD))
            self.send_response(code)
            for k, v in {"Content-Type": "text/html", **headers}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body.encode())

    evil = _serve("127.0.0.1", Evil)
    # evil.test is not in DNS: allow it by name and send its connections to the local server.
    allowed, connect = set(safety.ALLOWED_PRIVATE_HOSTS), netguard.asyncio.open_connection
    safety.ALLOWED_PRIVATE_HOSTS.clear()
    safety.ALLOWED_PRIVATE_HOSTS.add("evil.test")
    netguard.asyncio.open_connection = lambda host, port: connect("127.0.0.1" if host == "evil.test" else host, port)
    yield f"http://evil.test:{evil.server_port}"
    netguard.asyncio.open_connection = connect
    safety.ALLOWED_PRIVATE_HOSTS.clear()
    safety.ALLOWED_PRIVATE_HOSTS.update(allowed)


@pytest.mark.parametrize("path", ["/redirect", "/redirect-chain", "/image", "/frame", "/script", "/websocket", "/worker",
                                  "/import", "/refresh", "/numeric", "/webrtc", "/turn-tcp", "/shared-worker", "/preload"])
def test_no_page_reaches_an_internal_service(site, path):
    from app.scanner import PageError, scan_page

    hits.clear()
    try:
        assert "INTERNAL" not in scan_page(site + path).title
    except PageError as exc:
        assert "cannot be scanned" in str(exc) or "private or reserved" in str(exc)
    assert hits == []


@pytest.mark.parametrize("path, message, retry", [
    ("/file", "file download", False), ("/json", "not a web page", False), ("/missing", "HTTP 404", False),
    ("/forbidden", "block automated browsers", False), ("/broken", "HTTP 500", True),
])
def test_pages_that_are_not_the_site_are_errors_with_a_reason(site, path, message, retry):
    from app.scanner import PageError, scan_page

    with pytest.raises(PageError, match=message) as exc:
        scan_page(site + path)
    assert exc.value.retry is retry


def test_every_control_is_opened_and_navigation_is_not_an_interaction(site):
    from app.scanner import scan_page

    assert scan_page(site + "/menus").interactions == ["b0", "b1", "b2", "b3"]
    result = scan_page(site + "/fake-menu")
    assert result.interactions == [] and not [r for r in result.results if r.rule_id == "image-alt"]


def test_an_endless_script_or_a_dead_browser_costs_the_browser_not_the_worker(site, monkeypatch):
    from app import scanner

    monkeypatch.setattr(scanner, "SCAN_DEADLINE_S", 6)
    with pytest.raises(scanner.PageError, match="did not finish"):
        scanner.scan_page(site + "/endless")
    assert scanner.scan_page(site + "/ok").title == "x"

    replaced = scanner._thread
    for pid in [p for p in scanner._children(os.getpid()) if scanner._is_browser(p)]:
        for child in scanner._descendants(pid):  # Chromium, not Playwright's driver: an out-of-memory kill
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
    assert scanner.scan_page(site + "/ok").title == "x"
    assert scanner._thread is not replaced
