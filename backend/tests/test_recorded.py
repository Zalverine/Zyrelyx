"""The recorded copy of run 4 in docs/, which GitHub Pages can serve: it must work without a server,
show the saved numbers, and pass our own scanner. Needs Chromium only.

Rebuild it with: cd frontend && npm run build:recorded
"""

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .test_dashboard import browser  # noqa: F401  (a fixture)

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
RUNS = ROOT / "bench" / "model-runs"


@pytest.fixture()
def recorded(tmp_path, browser):  # noqa: F811
    if not (ROOT / "docs" / "index.html").exists():
        pytest.skip("docs/ is not in this checkout")
    (tmp_path / "Zyrelyx").symlink_to(ROOT / "docs")  # Pages serves it under the repository's name

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}/Zyrelyx/"
    contexts = []

    def open_view(width=1280):
        context = browser.new_context(viewport={"width": width, "height": 800}, reduced_motion="reduce")
        contexts.append(context)
        page = context.new_page()
        page.set_default_timeout(10_000)
        page.requested = []
        page.problems = []
        page.on("request", lambda r: page.requested.append(r.url))
        page.on("response", lambda r: r.status >= 400 and page.problems.append(r.url))
        page.on("pageerror", lambda e: page.problems.append(str(e)))
        page.goto(base)
        page.get_by_text("Patches verified").wait_for()
        return page, base

    yield open_view
    for c in contexts:
        c.close()
    server.shutdown()


def _open_everything(page):
    for name in ("Show all", "Show agent log"):
        for button in page.get_by_role("button", name=name).all():
            button.click()
    # Opened buttons stay in the list, so the count does not change under the loop.
    for card in page.locator("main li > button[aria-expanded=false]").all()[::-1]:
        card.click()


def test_it_shows_the_saved_run_and_offers_nothing_live(recorded):
    page, base = recorded()
    run = json.loads((RUNS / "run4.json").read_text())
    scan = json.loads((RUNS / "run4-scan.json").read_text())
    text = page.locator("body").inner_text()
    checked = run["stats"]["verification"]
    assert "Recorded run, 23 December 2026" in text and "Nothing on this page is running" in " ".join(text.split())
    for n in (scan["findings"]["violations"], checked["violations_before"], checked["violations_after"]):
        assert f"{n:,}" in text
    # Only buttons that open and close things: no start, approve or pull request.
    names = [b.inner_text() for b in page.get_by_role("button").all()]
    _open_everything(page)
    names += [b.inner_text() for b in page.get_by_role("button").all()]
    assert not [n for n in names if n.startswith(("Start", "Run", "Approve", "Reject\n", "Open pull"))]
    assert "Another visitor" not in page.locator("body").inner_text()
    assert page.problems == []
    assert [u for u in page.requested if not u.startswith(base)] == []


def test_the_patches_can_be_downloaded(recorded):
    page, _ = recorded()
    for name, kept in (("Download patch", 4), ("Download every verified patch", 16)):
        href = page.get_by_role("link", name=name).evaluate("e => e.href")
        body = page.request.get(href)
        assert body.ok
        assert sum(line.startswith("# ") for line in body.text().splitlines()) == kept


@pytest.mark.parametrize("width", [1280, 320])
def test_our_own_scanner_finds_nothing_on_the_recorded_run(recorded, width):
    from app.scanner import _run_axe

    page, _ = recorded(width)
    _open_everything(page)
    assert [(v["id"], [n["target"] for n in v["nodes"]]) for v in _run_axe(page)["violations"]] == []
    assert page.evaluate("document.documentElement.scrollWidth") <= width
