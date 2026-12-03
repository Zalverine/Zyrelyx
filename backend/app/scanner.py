"""Headless browser scanning: load a page, run axe-core, open interactive controls, re-scan.

Each worker process keeps one Chromium instance alive and opens a fresh, isolated
browser context per page.
"""

from __future__ import annotations

import atexit
import logging
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Browser, Error as PlaywrightError, Route, sync_playwright

from .config import MAX_INTERACTIONS, PAGE_TIMEOUT_MS
from .safety import host_allowed

log = logging.getLogger(__name__)

AXE_SOURCE = (Path(__file__).parent / "vendor" / "axe.min.js").read_text()
AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"]

_pw = None
_browser: Browser | None = None


def _get_browser() -> Browser:
    global _pw, _browser
    if _browser is None or not _browser.is_connected():
        _pw = sync_playwright().start()
        _browser = _pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
    return _browser


@atexit.register
def _shutdown() -> None:
    try:
        if _browser is not None:
            _browser.close()
        if _pw is not None:
            _pw.stop()
    except Exception:  # pragma: no cover - best effort on exit
        pass


@dataclass
class Result:
    rule_id: str
    kind: str  # violation | review
    state: str  # initial | interaction
    impact: str | None
    help: str
    help_url: str | None
    tags: list[str]
    target: list
    html: str
    summary: str | None
    data: dict | None


@dataclass
class PageScan:
    url: str
    final_url: str
    title: str
    links: list[str] = field(default_factory=list)
    results: list[Result] = field(default_factory=list)
    interactions: list[str] = field(default_factory=list)
    blocked_requests: int = 0


def _run_axe(page) -> dict:
    page.evaluate(AXE_SOURCE)
    return page.evaluate(
        """async (tags) => {
            const r = await axe.run(document, {
                runOnly: { type: 'tag', values: tags },
                resultTypes: ['violations', 'incomplete'],
            });
            return { violations: r.violations, incomplete: r.incomplete };
        }""",
        AXE_TAGS,
    )


def _flatten(raw: dict, state: str) -> list[Result]:
    out: list[Result] = []
    for kind_key, kind in (("violations", "violation"), ("incomplete", "review")):
        for rule in raw.get(kind_key, []):
            for node in rule.get("nodes", []):
                checks = (node.get("any") or []) + (node.get("all") or []) + (node.get("none") or [])
                data = next((c.get("data") for c in checks if c.get("data")), None)
                out.append(
                    Result(
                        rule_id=rule["id"],
                        kind=kind,
                        state=state,
                        impact=node.get("impact") or rule.get("impact"),
                        help=rule.get("help", ""),
                        help_url=rule.get("helpUrl"),
                        tags=rule.get("tags", []),
                        target=node.get("target", []),
                        html=(node.get("html") or "")[:2000],
                        summary=node.get("failureSummary"),
                        data=data if isinstance(data, dict) else None,
                    )
                )
    return out


def _key(r: Result) -> tuple:
    return (r.rule_id, r.kind, str(r.target))


# Remember which (element, rule) pairs failed on load by tagging the live DOM nodes, so
# after an interaction we can tell a genuinely new failure from a known one whose CSS
# selector merely changed because new elements appeared.
_MARK_JS = """(items) => {
    for (const [sel, rule] of items) {
        let el = null;
        try { el = document.querySelector(sel); } catch (e) {}
        if (el) { (el.__a11yRules = el.__a11yRules || new Set()).add(rule); }
    }
}"""
_KNOWN_JS = """(items) => items.map(([sel, rule]) => {
    let el = null;
    try { el = document.querySelector(sel); } catch (e) {}
    return !!(el && el.__a11yRules && el.__a11yRules.has(rule));
})"""


def _pairs(results: list[Result]) -> list[list[str]]:
    # axe targets are arrays for iframes/shadow DOM; only plain selectors can be checked
    return [[r.target[0] if len(r.target) == 1 and isinstance(r.target[0], str) else "", r.rule_id] for r in results]


# Controls whose content only exists or becomes visible after interaction.
INTERACTIVE_SELECTOR = (
    "button[aria-expanded='false'], [role='button'][aria-expanded='false'], "
    "button[aria-haspopup], [data-a11y-toggle], details:not([open]) > summary"
)


_SOURCE_JS = """(sels) => sels.map((sel) => {
    let el = null;
    try { el = sel ? document.querySelector(sel) : null; } catch (e) {}
    if (!el) return null;
    const chain = [];
    for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
        const s = n.getAttribute('data-a11y-src');
        if (s) chain.unshift(s);
    }
    return { src: el.getAttribute('data-a11y-src'), chain };
})"""


def _attach_sources(page, results: list[Result], capture_images: bool, captured: set) -> None:
    """For instrumented builds: record which source line produced each failing element."""
    if not results:
        return
    sels = [p[0] for p in _pairs(results)]
    infos = page.evaluate(_SOURCE_JS, sels)
    for r, info, sel in zip(results, infos, sels):
        if not info:
            continue
        r.data = {**(r.data or {}), "src": info["src"], "src_chain": info["chain"][-6:]}
        if capture_images and r.rule_id == "image-alt" and info["src"] and info["src"] not in captured:
            try:
                png = page.locator(sel).first.screenshot(timeout=3000, animations="disabled")
                if len(png) < 300_000:
                    import base64

                    r.data["image_png_b64"] = base64.b64encode(png).decode()
                    captured.add(info["src"])
            except PlaywrightError:
                pass


def scan_page(
    url: str,
    extra_hosts: tuple[str, ...] = (),
    source_tags: bool = False,
    capture_images: bool = False,
) -> PageScan:
    """Scan one page.

    extra_hosts: private hosts this call may reach (the verifier's own local server).
    source_tags: read data-a11y-src attributes left by the instrumented build.
    capture_images: screenshot elements failing image-alt, for the vision model.
    """
    browser = _get_browser()
    captured: set = set()
    context = browser.new_context(
        viewport={"width": 1280, "height": 900},
        user_agent="A11yPilot/0.1 (+accessibility scanner)",
        java_script_enabled=True,
    )
    blocked = 0

    def guard(route: Route) -> None:
        nonlocal blocked
        req_url = route.request.url
        parsed = urlparse(req_url)
        if parsed.scheme in ("data", "blob") or parsed.hostname in extra_hosts or host_allowed(parsed.hostname):
            route.continue_()
        else:
            blocked += 1
            route.abort("blockedbyclient")

    context.route("**/*", guard)
    page = context.new_page()
    page.set_default_timeout(PAGE_TIMEOUT_MS)
    try:
        page.goto(url, wait_until="load", timeout=PAGE_TIMEOUT_MS)
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except PlaywrightError:
            pass  # long-polling sites never go idle; the load event is enough

        result = PageScan(url=url, final_url=page.url, title=page.title())
        result.links = page.eval_on_selector_all(
            "a[href]", "els => els.map(e => e.getAttribute('href'))"
        )

        initial = _flatten(_run_axe(page), "initial")
        if source_tags:
            _attach_sources(page, initial, capture_images, captured)
        result.results.extend(initial)
        seen = {_key(r) for r in initial}
        page.evaluate(_MARK_JS, _pairs(initial))

        # Open menus, dialogs and disclosures, then scan again to catch issues that
        # only exist in the opened state.
        controls = page.locator(INTERACTIVE_SELECTOR)
        count = min(controls.count(), MAX_INTERACTIONS)
        for i in range(count):
            control = controls.nth(i)
            try:
                if not control.is_visible():
                    continue
                label = (
                    control.inner_text(timeout=1000).strip()
                    or control.get_attribute("aria-label")
                    or "unnamed button"
                ).strip()
                control.click(timeout=3000)
                page.wait_for_timeout(300)
                result.interactions.append(label[:60])
                after = [r for r in _flatten(_run_axe(page), "interaction") if _key(r) not in seen]
                known = page.evaluate(_KNOWN_JS, _pairs(after)) if after else []
                fresh = [r for r, k in zip(after, known) if not k]
                if source_tags:
                    _attach_sources(page, fresh, capture_images, captured)
                for r in after:
                    seen.add(_key(r))
                for r in fresh:
                    r.data = {**(r.data or {}), "after": label[:60]}
                    result.results.append(r)
                page.evaluate(_MARK_JS, _pairs(fresh))
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
            except PlaywrightError as exc:
                log.info("interaction %s on %s failed: %s", i, url, exc)
        if result.interactions:
            # Menus often hold links that were not in the DOM before they opened.
            result.links += page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))")
        result.blocked_requests = blocked
        return result
    finally:
        context.close()
