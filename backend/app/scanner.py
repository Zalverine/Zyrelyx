"""Headless browser scanning: load a page, run axe-core, open interactive controls, re-scan.

Each worker process keeps one Chromium instance alive and opens a fresh, isolated
browser context per page. The browser belongs to one thread, and the caller waits for it
with a deadline: a page that never yields (an endless script) costs that browser, which is
killed and replaced, not the worker.
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import signal
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from pathlib import Path
from queue import SimpleQueue
from urllib.parse import urlparse

from playwright.sync_api import Browser, Error as PlaywrightError, Route, sync_playwright

from .config import MAX_INTERACTIONS, PAGE_TIMEOUT_MS
from .netguard import NetGuard
from .safety import host_allowed, normalise

log = logging.getLogger(__name__)

AXE_SOURCE = (Path(__file__).parent / "vendor" / "axe.min.js").read_text()
AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"]

# Below the crawl task's 30 s soft limit, so a stuck page is reported here and not by a killed worker.
SCAN_DEADLINE_S = 26
# No new menu is opened after this long; the results so far are kept instead of lost to the deadline.
INTERACTION_CUTOFF_S = 17


class PageError(RuntimeError):
    """The page could not be scanned. The message is written for the dashboard."""

    def __init__(self, msg: str, retry: bool = True):
        super().__init__(msg)
        self.retry = retry


# ---------------------------------------------------------------- browser ownership


class _BrowserThread:
    """One Chromium and the thread that owns it (Playwright's sync API is bound to a thread)."""

    def __init__(self) -> None:
        self.jobs: SimpleQueue = SimpleQueue()
        self.broken = False
        self.guard: NetGuard | None = None
        self.browser: Browser | None = None
        self.children_before = _children(os.getpid())
        threading.Thread(target=self._run, name="browser", daemon=True).start()

    def _run(self) -> None:
        pw = None
        while (job := self.jobs.get()) is not None:
            future, fn = job
            try:
                if pw is None:
                    self.guard = NetGuard()
                    pw = sync_playwright().start()
                    self.browser = pw.chromium.launch(
                        # Every connection goes through the guard, loopback included.
                        proxy={"server": self.guard.url, "bypass": "<-loopback>"},
                        args=["--no-sandbox", "--disable-dev-shm-usage",
                              # WebRTC speaks UDP and would go around the proxy.
                              "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                              "--webrtc-ip-handling-policy=disable_non_proxied_udp"],
                    )
                future.set_result(fn(self.browser, self.guard))
            except BaseException as exc:  # noqa: BLE001 - handed to the caller
                if self.browser is None or not self.browser.is_connected():
                    self.broken = True
                future.set_exception(exc)
        try:
            if self.browser is not None:
                self.browser.close()
            if pw is not None:
                pw.stop()
        except Exception:  # noqa: BLE001 - best effort on exit
            pass
        if self.guard is not None:
            self.guard.close()

    def kill(self) -> None:
        """Kill the driver and Chromium. A call blocked on them then fails, which ends the thread."""
        self.broken = True
        started = [pid for pid in _children(os.getpid()) - self.children_before if _is_browser(pid)]
        for pid in [d for p in started for d in _descendants(p)] + started:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        self.jobs.put(None)
        if self.guard is not None:
            self.guard.close()


def _children(pid: int) -> set[int]:
    out: set[int] = set()
    for task in Path(f"/proc/{pid}/task").glob("*/children"):
        try:
            out |= {int(p) for p in task.read_text().split()}
        except OSError:
            pass
    return out


def _descendants(pid: int) -> list[int]:
    return [d for child in _children(pid) for d in (*_descendants(child), child)]


def _is_browser(pid: int) -> bool:
    """Only processes Playwright started; never a build or another child of this worker."""
    try:
        return b"playwright" in Path(f"/proc/{pid}/cmdline").read_bytes().lower()
    except OSError:
        return False


_thread: _BrowserThread | None = None


def _in_browser(fn, timeout: float):
    """Run fn(browser, guard) on the browser thread, replacing a browser that crashed or hangs."""
    global _thread
    if _thread is None or _thread.broken:
        if _thread is not None:
            _thread.kill()
        _thread = _BrowserThread()
    current = _thread
    future: Future = Future()
    current.jobs.put((future, fn))
    try:
        return future.result(timeout)
    except FutureTimeout:
        current.kill()
        raise PageError(f"the page did not finish within {timeout:.0f} s (a script may never end)") from None
    except BaseException:
        if not future.done():  # the task's own time limit interrupted the wait
            current.kill()
        raise


@atexit.register
def _shutdown() -> None:
    if _thread is not None and not _thread.broken:
        _thread.jobs.put(None)
        time.sleep(0.2)
        _thread.kill()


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
    # What a visitor gets on load, so the verifier can tell a fixed page from an emptied one.
    rendered: dict = field(default_factory=dict)
    script_errors: list[str] = field(default_factory=list)


# Text, images and controls a visitor can see and reach. A fix may rename these or wrap them in
# other elements, but it has no reason to make any of them go away.
_RENDERED_JS = """() => {
    const shown = (el) => el.checkVisibility({ visibilityProperty: true });
    const reachable = (el) => shown(el) && !el.closest('[aria-hidden="true"], [inert]');
    const count = (sel, ok) => [...document.querySelectorAll(sel)].filter(ok).length;
    return {
        text: (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().length,
        images: count('img, picture > img, video, canvas', shown),
        controls: count("a[href], button, input:not([type=hidden]), select, textarea, [role='button'], summary", reachable),
    };
}"""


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


_SOURCE_JS = """(sels) => {
    const mark = Symbol.for('a11ypilot.src');
    // The project's JSX that made an element: its own tag, or else the nearest component above it in
    // React's tree that the project wrote (see instrumented-build.mjs).
    const sourceOf = (el) => {
        const own = el.getAttribute('data-a11y-src');
        if (own) return { src: own };
        const key = Object.keys(el).find((k) => /^__react(Fiber|InternalInstance)[$]/.test(k));
        for (let f = key && el[key]; f; f = f.return) {
            const p = f.memoizedProps;
            if (!p || typeof p !== 'object') continue;
            if (p[mark]) return { src: p[mark].src, via: p[mark].name };
            if (p['data-a11y-src']) return { src: p['data-a11y-src'] };
        }
        return null;
    };
    return sels.map((sel) => {
        let el = null;
        try { el = sel ? document.querySelector(sel) : null; } catch (e) {}
        if (!el) return null;
        const chain = [];
        for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
            const s = sourceOf(n);
            if (s && s.src !== chain[0]) chain.unshift(s.src);
        }
        return { src: null, via: null, ...sourceOf(el), chain };
    });
}"""


def _attach_sources(page, results: list[Result], capture_images: bool, captured: set) -> None:
    """For instrumented builds: record which source line produced each failing element."""
    if not results:
        return
    sels = [p[0] for p in _pairs(results)]
    infos = page.evaluate(_SOURCE_JS, sels)
    for r, info, sel in zip(results, infos, sels):
        if not info:
            continue
        chain = info["chain"]
        # The outermost wrapper decides which landmark is missing, so a deep page keeps it as well.
        chain = chain if len(chain) <= 6 else [chain[0], *chain[-5:]]
        r.data = {**(r.data or {}), "src": info["src"], "src_chain": chain}
        if info["via"]:
            r.data["via"] = info["via"]
        if capture_images and r.rule_id == "image-alt" and info["src"] and info["src"] not in captured:
            try:
                png = page.locator(sel).first.screenshot(timeout=3000, animations="disabled")
                if len(png) < 300_000:
                    import base64

                    r.data["image_png_b64"] = base64.b64encode(png).decode()
                    captured.add(info["src"])
            except PlaywrightError:
                pass


_NET_ERRORS = {
    "ERR_CERT": "the site's HTTPS certificate is not valid",
    "ERR_SSL": "the site's HTTPS connection failed",
    "ERR_EMPTY_RESPONSE": "the site closed the connection without answering",
    "ERR_CONNECTION": "the connection to the site was refused or dropped",
    "ERR_TOO_MANY_REDIRECTS": "the page redirects in a loop",
    "ERR_INVALID_REDIRECT": "the page redirects to something that is not a web page",
    "ERR_UNSAFE_PORT": "the browser refuses to open that port",
    "ERR_HTTP2": "the site ended the connection (it may block automated browsers)",
}


def _load_error(exc: PlaywrightError, guard: NetGuard, url: str) -> PageError:
    """Say in plain words why page.goto failed, and whether trying again could help."""
    text = str(exc)
    if "Download is starting" in text:
        return PageError("this link is a file download, not a web page", retry=False)
    if "ERR_SOCKS" in text or "ERR_PROXY" in text or "ERR_TUNNEL" in text or "ERR_BLOCKED_BY_CLIENT" in text:
        # Refused or unreachable at the guard. The host may be the target of a redirect.
        own = guard.failures.get(urlparse(url).hostname or "")
        reason = own or next(reversed(guard.failures.values()), None)
        if reason and own is None:
            reason = f"the page redirects to an address that cannot be scanned: {reason}"
        return PageError(reason or "the address is not allowed", retry=bool(own and "could not connect" in own))
    for code, message in _NET_ERRORS.items():
        if code in text:
            return PageError(message, retry=code in ("ERR_EMPTY_RESPONSE", "ERR_CONNECTION", "ERR_HTTP2"))
    if "Timeout" in text:
        return PageError(f"the page did not load within {PAGE_TIMEOUT_MS // 1000} s")
    return PageError(text.splitlines()[0].removeprefix("Page.goto: ")[:300])


def scan_page(
    url: str,
    extra_hosts: tuple[str, ...] = (),
    source_tags: bool = False,
    capture_images: bool = False,
) -> PageScan:
    """Scan one page. Raises PageError if it cannot be loaded or does not finish in time.

    extra_hosts: private hosts this call may reach (the verifier's own local server).
    source_tags: read data-a11y-src attributes left by the instrumented build.
    capture_images: screenshot elements failing image-alt, for the vision model.
    """
    def job(browser: Browser, guard: NetGuard) -> PageScan:
        return _scan(browser, guard, url, extra_hosts, source_tags, capture_images)

    try:
        return _in_browser(job, SCAN_DEADLINE_S)
    except PlaywrightError as exc:
        if _thread is None or not _thread.broken:
            raise PageError(str(exc).splitlines()[0][:300]) from exc
        # Chromium died since the last page; that is not this page's fault, so use a new one.
        return _in_browser(job, SCAN_DEADLINE_S / 2)


def _scan(browser: Browser, net: NetGuard, url: str, extra_hosts: tuple[str, ...],
          source_tags: bool, capture_images: bool) -> PageScan:
    started = time.monotonic()
    captured: set = set()
    net.extra_hosts = extra_hosts
    net.failures.clear()
    context = browser.new_context(
        viewport={"width": 1280, "height": 900},
        user_agent="A11yPilot/0.1 (+accessibility scanner)",
        java_script_enabled=True,
        accept_downloads=False,
        service_workers="block",  # their requests are invisible to the route below
    )
    blocked = 0

    def guard(route: Route) -> None:
        # Refuses private targets early. Redirects and sockets do not come through here; the
        # network guard behind the browser stops those.
        nonlocal blocked
        parsed = urlparse(route.request.url)
        if parsed.scheme in ("data", "blob") or parsed.hostname in extra_hosts or host_allowed(parsed.hostname):
            route.continue_()
        else:
            blocked += 1
            net.failures.setdefault(parsed.hostname or "", f"host {parsed.hostname!r} is private or does not resolve")
            route.abort("blockedbyclient")

    context.route("**/*", guard)
    page = context.new_page()
    page.set_default_timeout(PAGE_TIMEOUT_MS)
    script_errors: list[str] = []
    page.on("pageerror", lambda e: script_errors.append(str(e)[:300]))
    try:
        try:
            response = page.goto(url, wait_until="load", timeout=PAGE_TIMEOUT_MS)
        except PlaywrightError as exc:
            if page.is_closed() or not browser.is_connected():
                raise PageError("the browser crashed on this page") from exc
            raise _load_error(exc, net, url) from exc
        if response is not None and response.status >= 400:
            # An error page is not the site; its failures must not be reported as the site's.
            hint = " (it may block automated browsers)" if response.status in (401, 403, 429) else ""
            raise PageError(f"the site answered with HTTP {response.status}{hint}",
                            retry=response.status == 429 or response.status >= 500)
        content_type = (response.headers.get("content-type", "") if response else "").lower()
        if content_type and not re.search(r"html|xml", content_type):
            raise PageError(f"this link is not a web page ({content_type.split(';')[0][:60]})", retry=False)
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except PlaywrightError:
            pass  # long-polling sites never go idle; the load event is enough

        if page.url.startswith("chrome-error:"):  # a script sent the page somewhere it cannot go
            raise _load_error(PlaywrightError("ERR_SOCKS"), net, url)

        result = PageScan(url=url, final_url=page.url, title=page.title())
        result.links = _links(page)
        result.rendered = page.evaluate(_RENDERED_JS)

        initial = _flatten(_run_axe(page), "initial")
        if source_tags:
            _attach_sources(page, initial, capture_images, captured)
        result.results.extend(initial)
        _interact(page, result, initial, source_tags, capture_images, captured, started)
        if result.interactions:
            # Menus often hold links that were not in the DOM before they opened.
            result.links += _links(page)
        result.blocked_requests = blocked
        result.script_errors = script_errors
        return result
    except PlaywrightError as exc:
        if not browser.is_connected() or "crash" in str(exc).lower():
            raise PageError("the browser crashed on this page") from exc
        raise PageError(str(exc).splitlines()[0][:300]) from exc
    finally:
        try:
            context.close()
        except PlaywrightError:
            pass  # the browser is already gone


def _links(page) -> list[str]:
    # The resolved URL honours <base href>; an SVG link has an object there, so use its attribute.
    return page.eval_on_selector_all(
        "a[href]", "els => els.map(e => typeof e.href === 'string' && e.href ? e.href : e.getAttribute('href'))"
    )


def _interact(page, result: PageScan, initial: list[Result], source_tags: bool, capture_images: bool,
              captured: set, started: float) -> None:
    """Open menus, dialogs and disclosures, then scan again to catch issues that only exist in
    the opened state."""
    seen = {_key(r) for r in initial}
    page.evaluate(_MARK_JS, _pairs(initial))
    here = normalise(page.url)
    # Handles, not a live locator: opening one control stops it matching "aria-expanded=false",
    # which would shift the positions of the rest and skip some.
    controls = page.locator(INTERACTIVE_SELECTOR).element_handles()[:MAX_INTERACTIONS]
    for i, control in enumerate(controls):
        if time.monotonic() - started > INTERACTION_CUTOFF_S:
            log.info("%s: skipped %s controls, out of time", result.url, len(controls) - i)
            return
        try:
            if not control.is_visible():
                continue
            label = (control.inner_text().strip() or control.get_attribute("aria-label") or "unnamed button").strip()
            control.click(timeout=3000)
            page.wait_for_timeout(300)
            if normalise(page.url) != here:
                return  # the control was a link in disguise: what is open now is another page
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
            log.info("interaction %s on %s failed: %s", i, result.url, str(exc).splitlines()[0])
