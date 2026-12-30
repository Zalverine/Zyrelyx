"""The dashboard must pass its own test: our scanner finds nothing on it, and what a scanner cannot
judge (visible focus, narrow screens, focus after a click) is checked here with a keyboard.

Builds frontend/ and answers its API calls with fixed data, so it needs Node and Chromium but no
database. Run with: pytest -m integration tests/test_dashboard.py
"""

import json
import shutil
import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
LONG_URL = "https://example.com/" + "a-long-path-without-a-break" * 5
LONG_FILE = "src/components/navigation/ResponsiveNavigationHeader.jsx:18:11"
NOW = "2026-12-24T10:00:00+00:00"

SCAN = {
    "id": "s1", "target_url": LONG_URL, "repo_url": None, "label": None, "status": "done", "max_pages": 50,
    "created_at": NOW, "started_at": NOW, "finished_at": NOW, "error": None, "is_sample": True, "can_change": True,
    "metrics": {"pages_total": 1, "pages_done": 1, "pages_failed": 0, "pages_running": 0, "pages_queued": 0,
                "retried_pages": 0, "elapsed_s": 2.0, "pages_per_s": 0.5, "avg_page_ms": 1500, "p95_page_ms": None,
                "avg_queue_wait_ms": 20, "workers": [{"name": "worker@a", "pages": 1}]},
    "findings": {"violations": 3, "needs_review": 0, "interaction_only": 0, "by_impact": {"critical": 3}, "rules": 2},
    "pages": [{"id": 1, "url": LONG_URL, "title": "Home", "status": "done", "error": None, "worker": "worker@a",
               "duration_ms": 1500, "violations": 3, "attempts": 1}],
}
FINDINGS = [
    {"rule_id": rule, "kind": "violation", "impact": "critical", "help": text, "help_url": "https://example.com/rule",
     "wcag": ["wcag2a", "wcag111"], "count": 1, "pages": 1, "interaction_only": 0,
     "instances": [{"page": LONG_URL, "target": ["img"], "state": "initial", "html": "<img src='/a.png'>"}]}
    for rule, text in (("image-alt", "Images must have alternative text"), ("label", "Form elements must have labels"))
]
RUN = {
    "id": "r1", "stage": "done", "error": None, "can_change": True, "ahead": 0,
    "events": [{"t": 1.0, "stage": "analysis", "msg": "started"}],
    "stats": {"baseline": {"violations": 3, "mapped_to_source": 3},
              "verification": {"violations_before": 3, "violations_after": 1, "rounds": 1},
              "model": {"calls": 1, "cached": 0, "configured": ["gemini"], "problem": None}},
    "root_causes": [
        {"id": 7, "title": f"Images without alt text in {LONG_FILE}", "status": "verified", "tier": "approve", "decision": None,
         "finding_count": 2, "page_count": 1, "rules": ["image-alt"], "explanation": "Adds alt text.",
         "verification": {"before": 2, "after": 0}, "locations": [{"src": "src/App.jsx:1:1", "count": 2}],
         "diff": "--- a/src/App.jsx\n+++ b/src/App.jsx\n@@ -1 +1 @@\n-<img>\n+<img alt=\"\">", "samples": []},
    ],
}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    if not shutil.which("npm"):
        pytest.skip("node not installed")
    src = tmp_path_factory.mktemp("dashboard") / "frontend"
    shutil.copytree(FRONTEND, src, ignore=shutil.ignore_patterns("node_modules", "dist"))
    for cmd in (["npm", "ci", "--no-audit", "--no-fund"], ["npm", "run", "build"]):
        done = subprocess.run(cmd, cwd=src, capture_output=True, text=True, timeout=240)
        assert done.returncode == 0, done.stderr[-2000:]

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(src / "dist")))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        yield b
        b.close()


@pytest.fixture()
def dashboard(site, browser):
    """Opens a view of the dashboard on fixed data."""
    contexts = []

    def open_view(route="", width=1280, run_state=None, **state):
        scan = {**SCAN, **state}
        run = {**json.loads(json.dumps(RUN)), **(run_state or {})}

        def answer(r):
            path = r.request.url.split("/api/", 1)[1]
            if r.request.method == "POST":
                if path.endswith("/cancel"):
                    scan["status"] = "cancelled"
                if path.endswith("/decision"):
                    decision = r.request.post_data_json["decision"]
                    run["root_causes"][0]["decision"] = None if decision == "reset" else decision
                body = {}
            elif path == "health":
                body = {"ok": True, "public_demo": True, "max_pages": 100, "ai": {"state": "quota"}}
            elif path == "workers":
                body = [{"name": "worker@a", "active": 1}]
            elif path == "scans":
                body = [{**scan, "pages": {"done": 1}, "violations": 3, "fixed": True}]
            elif path.endswith("/findings"):
                body = FINDINGS
            elif path.endswith("/remediations"):
                body = [{"id": "r1"}]
            elif path.startswith("remediations/"):
                body = run
            else:
                body = scan
            r.fulfill(json=body)

        context = browser.new_context(viewport={"width": width, "height": 800}, reduced_motion="reduce")
        contexts.append(context)
        page = context.new_page()
        page.set_default_timeout(10_000)
        page.route("**/api/**", answer)
        page.goto(f"{site}#/{route}")
        page.get_by_role("heading", level=1).wait_for()
        if route:
            page.get_by_text("Images must have alternative text").last.wait_for()
        return page

    yield open_view
    for c in contexts:
        c.close()


def _open_everything(page):
    page.get_by_role("button", name="Images without alt text").click()
    page.get_by_role("button", name="Images must have alternative text").click()
    page.get_by_role("button", name="Show agent log").click()


@pytest.mark.parametrize("width", [1280, 320])
@pytest.mark.parametrize("route", ["", "scans/s1"])
def test_our_own_scanner_finds_nothing_and_nothing_is_cut_off(dashboard, route, width):
    from app.scanner import _run_axe

    page = dashboard(route, width)
    if route:
        _open_everything(page)
    assert [(v["id"], [n["target"] for n in v["nodes"]]) for v in _run_axe(page)["violations"]] == []
    # 320 px is a 1280 px window at 400% zoom: no sideways scrolling, and no control past the edge.
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    # Cards hide what sticks out, so text that is too wide for its button would be cut off.
    assert page.evaluate("""() => [...document.querySelectorAll('main button')]
        .filter((e) => e.scrollWidth > e.clientWidth).map((e) => e.innerText)""") == []
    assert page.evaluate("""() => [...document.querySelectorAll('a, button, input')]
        .filter((e) => e.getBoundingClientRect().right > innerWidth).map((e) => e.outerHTML.slice(0, 120))""") == []


def test_first_tab_reaches_the_skip_link(dashboard):
    page = dashboard()
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.innerText") == "Skip to content"


def test_focus_is_visible_on_rows_and_fields(dashboard):
    page = dashboard("scans/s1")
    for target in (page.get_by_role("button", name="Images without alt text"),
                   page.get_by_role("button", name="Form elements must have labels"),
                   page.get_by_role("tab", name="Findings")):
        target.focus()
        page.keyboard.press("Shift")  # so the browser treats this as keyboard focus
        # Reduced motion leaves a 0.01 ms transition, so the new outline is in place a frame later.
        page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
        # These sit in boxes that hide what sticks out, so the outline must be drawn inside.
        assert target.evaluate("(e) => getComputedStyle(e).outlineStyle") == "solid"
        assert target.evaluate("(e) => parseFloat(getComputedStyle(e).outlineOffset)") <= -2


def test_focus_is_not_lost_when_a_button_does_its_work(dashboard):
    page = dashboard("scans/s1", status="crawling")
    page.get_by_role("button", name="Cancel scan").press("Enter")
    page.get_by_role("button", name="Cancel scan").wait_for(state="detached")
    assert page.evaluate("document.activeElement.id") == "main"

    page = dashboard("scans/s1")
    page.get_by_role("button", name="Images without alt text").click()
    page.get_by_role("button", name="Approve patch").press("Enter")
    page.get_by_role("button", name="Undo").wait_for()
    assert page.evaluate("document.activeElement.innerText") == "Approve patch"
    assert page.get_by_role("button", name="Approve patch", pressed=True).count() == 1
    page.get_by_role("button", name="Undo").press("Enter")
    page.get_by_role("button", name="Undo").wait_for(state="detached")
    assert "Images without alt text" in page.evaluate("document.activeElement.innerText")


def test_results_are_announced(dashboard):
    page = dashboard("scans/s1")
    said = page.get_by_role("status").all_inner_texts()
    assert sorted(said) == ["Fix run finished: violations went from 3 to 1.", "Scan finished: 3 violations found."]


def test_nothing_is_called_verified_before_the_run_has_finished(dashboard):
    causes = [{**RUN["root_causes"][0], "id": 1, "tier": "safe", "status": "proposed", "verification": None},
              {**RUN["root_causes"][0], "id": 2, "status": "pending", "verification": None}]
    for stage in ("remediating", "failed"):
        page = dashboard("scans/s1", run_state={"stage": stage, "root_causes": causes, "stats": {}})
        text = page.get_by_role("region", name="Fix and verify").inner_text()
        assert "Computed fixes" in text and "Fixes for the model to write" in text
        assert "passed verification" not in text and "Waiting for your approval" not in text


def test_hidden_announcements_do_not_push_the_page_down(dashboard):
    page = dashboard("scans/s1")
    gap = page.evaluate("""() => document.querySelector('main a[href="#/"]').getBoundingClientRect().top
        - document.querySelector('main').getBoundingClientRect().top""")
    assert gap < 45  # 32 px of padding, plus the line's own spacing


def test_lost_connection_is_not_shown_as_ready(dashboard):
    page = dashboard()
    header = page.get_by_role("banner")
    header.get_by_text("1 browser worker").wait_for()
    page.route("**/api/workers", lambda r: r.fulfill(status=502, body="bad gateway"))
    header.get_by_text("No connection, retrying…").wait_for()
    assert header.get_by_text("1 browser worker").count() == 0
    page.unroute("**/api/workers")
    header.get_by_text("1 browser worker").wait_for()
