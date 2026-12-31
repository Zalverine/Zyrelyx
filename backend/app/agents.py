"""The remediation loop: four agents run as stages of one persisted state machine.

  Analysis agent      re-scans an instrumented build of the project so every finding
                      carries the source line that produced it; sorts findings into
                      families and separates items that need a human review.
  Root-cause agent    groups findings by what actually has to change: a design token,
                      a component file, a page shell. Pure code, no model calls.
  Remediation agent   writes a patch per root cause. Deterministic fixers handle what
                      maths can solve (contrast tokens, page language); the model gets
                      one call per source file for the rest. Every patch gets a tier.
  Verification agent  applies the patches, rebuilds, re-scans every page and compares
                      against the baseline. Patches that fix nothing or introduce new
                      failures are rejected.

Each stage writes its progress to the RemediationRun row, so the dashboard can follow
along and a run that dies can be inspected.
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
import shutil
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from urllib.parse import urlparse

from sqlalchemy import select

from . import colors, llm, workspace
from .config import DEMO_REPOS, PUBLIC_DEMO
from .db import Page, RemediationRun, RootCause, Scan, session_scope, utcnow
from .scanner import PageError, scan_page

log = logging.getLogger(__name__)

FAMILY = {
    "color-contrast": "contrast",
    "image-alt": "image-alt",
    "role-img-alt": "image-alt",
    "svg-img-alt": "image-alt",
    "input-image-alt": "image-alt",
    "button-name": "control-name",
    "link-name": "control-name",
    "input-button-name": "control-name",
    "label": "form-label",
    "select-name": "form-label",
    "label-title-only": "form-label",
    "html-has-lang": "page-lang",
    "html-lang-valid": "page-lang",
    "region": "landmarks",
    "landmark-one-main": "landmarks",
    "landmark-no-duplicate-main": "landmarks",
    "heading-order": "headings",
    "page-has-heading-one": "headings",
    "empty-heading": "headings",
}

FAMILY_TITLES = {
    "contrast": "Low colour contrast",
    "image-alt": "Images without a text alternative",
    "control-name": "Buttons or links with no accessible name",
    "form-label": "Form fields without labels",
    "page-lang": "Page language not declared",
    "landmarks": "Content outside landmark regions",
    "headings": "Heading levels skip",
    "other": "Other accessibility issues",
}

# The highest tier a family's patches can reach. Contrast and language fixes are
# computed, so they can apply automatically once verified. Anything that writes words
# a user will hear (labels, alt text) or changes structure waits for a person.
MAX_TIER = {
    "contrast": "safe",
    "page-lang": "safe",
    "control-name": "approve",
    "form-label": "approve",
    "landmarks": "approve",
    "headings": "approve",
    "image-alt": "approve",
    "other": "approve",
}


@dataclass
class F:
    """A finding from a scan of the instrumented build."""

    page: str
    rule: str
    kind: str
    state: str
    impact: str | None
    help: str
    target: list
    html: str
    summary: str | None
    data: dict

    @property
    def src(self) -> str | None:
        return self.data.get("src") or (self.data.get("src_chain") or [None])[-1]

    @property
    def key(self) -> tuple:
        # The source location identifies an element across builds better than a CSS path.
        # Without one (uninstrumented builds, <html>-level rules) fall back to a fingerprint.
        anchor = self.data.get("src") or fingerprint(self)
        if self.rule == "color-contrast":
            # Same element, different colours = a different failure (e.g. a patch that swapped
            # a failing token for a failing inline colour).
            return (self.page, self.rule, anchor, _hex(self.data.get("fgColor")), _hex(self.data.get("bgColor")))
        return (self.page, self.rule, anchor)


_NTH = re.compile(r":nth-(child|of-type)\(\d+\)")
# Attributes that accessibility fixes add. They must not change an element's identity, or
# adding lang="en" to <html> would turn its unrelated landmark failure into a "new" one.
_FIX_ATTR = re.compile(r"^(lang|dir|alt|title|role|tabindex|id|for|aria-[\w-]+)$")
_TAG = re.compile(r"^<([a-zA-Z0-9-]+)([^>]*)>")
_ATTR = re.compile(r'([\w:-]+)(?:="([^"]*)")?')


def fingerprint(f: "F") -> str:
    """Stable id for an element without a source tag: rule, page, selector without positional
    parts, and the element's skeleton (tag, sorted classes, attribute names, src/href/type)."""
    import hashlib

    selector = _NTH.sub("", " ".join(str(t) for t in f.target))
    m = _TAG.match(f.html or "")
    skeleton = ""
    if m:
        attrs = dict(_ATTR.findall(m.group(2)))
        classes = " ".join(sorted((attrs.get("class") or "").split()))
        keep = {k: attrs[k] for k in ("src", "href", "type") if k in attrs}
        names = sorted(a for a in attrs if a != "data-a11y-src" and not _FIX_ATTR.match(a))
        skeleton = f"{m.group(1)}|{classes}|{','.join(names)}|{keep}"
    return hashlib.sha1(f"{f.rule}|{f.page}|{selector}|{skeleton}".encode()).hexdigest()[:16]


# ---------------------------------------------------------------- run bookkeeping


class Run:
    def __init__(self, run_id: str):
        self.id = run_id
        self.t0 = time.monotonic()

    def event(self, stage: str, msg: str, **extra) -> None:
        log.info("[run %s] %s: %s", self.id, stage, msg)
        with session_scope() as s:
            run = s.get(RemediationRun, self.id)
            run.stage = stage
            run.events = [*run.events, {"t": round(time.monotonic() - self.t0, 1), "stage": stage, "msg": msg, **extra}]

    def stats(self, **values) -> None:
        with session_scope() as s:
            run = s.get(RemediationRun, self.id)
            run.stats = {**(run.stats or {}), **values}


# ---------------------------------------------------------------- scanning a build


def scan_build(ws: workspace.Workspace, name: str, files: dict[str, str], paths: list[str],
               capture_images: bool = False) -> tuple[list[F], dict, dict[str, "Render"]]:
    """Build the project with `files` overlaid, serve it, scan every path.

    Returns the findings, build and scan facts, and what each page rendered. A page missing from
    the last one could not be scanned: it has no findings, which must not be read as "all fixed".
    """
    t0 = time.monotonic()
    project = workspace.materialise(ws, name, files)
    dist, instrumented = workspace.build(ws, project)
    build_s = time.monotonic() - t0
    found: list[F] = []
    rendered: dict[str, Render] = {}
    t1 = time.monotonic()
    with workspace.StaticServer(dist) as server:
        for path in paths:
            for attempt in (1, 2):
                try:
                    res = scan_page(server.origin + path, extra_hosts=("127.0.0.1",), source_tags=True,
                                    capture_images=capture_images)
                    break
                except PageError as exc:
                    log.warning("verify scan of %s failed (attempt %s): %s", path, attempt, exc)
            else:
                continue
            rendered[path] = Render(**res.rendered, script_errors=len(res.script_errors))
            for r in res.results:
                found.append(F(path, r.rule_id, r.kind, r.state, r.impact, r.help, r.target, r.html,
                               r.summary, r.data or {}))
    meta = {"build_s": round(build_s, 1), "scan_s": round(time.monotonic() - t1, 1),
            "pages": len(rendered), "pages_failed": len(paths) - len(rendered), "instrumented": instrumented}
    shutil.rmtree(project, ignore_errors=True)
    return found, meta, rendered


@dataclass(frozen=True)
class Render:
    """What a visitor gets when a page loads."""

    text: int  # characters of visible text
    images: int
    controls: int  # links, buttons and fields that are visible and not hidden from screen readers
    script_errors: int


def damage(before: dict[str, Render], after: dict[str, Render]) -> dict[str, str]:
    """Pages a set of patches broke or emptied: {path: what is wrong}.

    Deleting an element, hiding it, or crashing the app also makes its failures go away. axe
    cannot tell that from a fix, so this compares what the page still shows.
    """
    out = {}
    for path, was in before.items():
        now = after.get(path)
        if now is None:
            out[path] = "the page no longer loads"
        elif now.script_errors > was.script_errors:
            out[path] = "the page throws a script error it did not have before"
        elif now.images < was.images:
            out[path] = f"{was.images - now.images} of {was.images} images are gone"
        elif now.controls < was.controls:
            out[path] = f"{was.controls - now.controls} of {was.controls} links, buttons and fields are gone or hidden"
        elif now.text < was.text * 0.9:
            out[path] = f"the visible text shrank from {was.text} to {now.text} characters"
    return out


# ---------------------------------------------------------------- root-cause agent


@dataclass
class Cluster:
    key: str
    family: str
    file: str | None
    findings: list[F] = field(default_factory=list)
    strategy: str = "model"
    meta: dict = field(default_factory=dict)


def _file_of(loc: str | None) -> str | None:
    return loc.rsplit(":", 2)[0] if loc else None


def _hex(value) -> str | None:
    rgb = colors.parse_color(str(value)) if value else None
    return colors.to_hex(rgb) if rgb else None


def _ratio(value, default: float = 4.5) -> float:
    try:
        return float(str(value).split(":")[0])
    except (TypeError, ValueError):
        return default


def cluster(findings: list[F], sources: dict[str, str]) -> list[Cluster]:
    tokens = colors.find_tokens(sources)
    clusters: dict[str, Cluster] = {}

    def add(key: str, family: str, file: str | None, f: F, strategy: str = "model", **meta) -> Cluster:
        c = clusters.get(key)
        if c is None:
            c = clusters[key] = Cluster(key, family, file, strategy=strategy, meta=dict(meta))
        c.findings.append(f)
        return c

    pending_main: list[F] = []
    for f in findings:
        family = FAMILY.get(f.rule, "other")
        if family == "contrast":
            fg, bg = _hex(f.data.get("fgColor")), _hex(f.data.get("bgColor"))
            need = _ratio(f.data.get("expectedContrastRatio"))
            choice = None
            for colour, other, role in ((fg, bg, "text"), (bg, fg, "background")):
                # Never a white or black token: "fixing" a white page background would turn it dark.
                if colour and other and colour in tokens and colour not in ("#ffffff", "#000000"):
                    choice = (colour, other, role)
                    break
            if choice:
                colour, other, role = choice
                file, name, raw = tokens[colour][0]
                c = add(f"contrast:{name}", family, file, f, strategy="token-contrast",
                        token=name, value=raw, colour=colour)
                c.meta.setdefault("pairs", {})
                c.meta["pairs"][f"{other}|{need}"] = {"other": other, "need": need, "role": role}
            else:
                add(f"contrast:{fg}/{bg}:{_file_of(f.src)}", family, _file_of(f.src), f)
        elif family == "page-lang":
            add("page-lang", family, "index.html", f, strategy="page-lang")
        elif family == "landmarks":
            chain = f.data.get("src_chain") or []
            if f.rule == "region" and chain:
                add(f"landmarks:{chain[0]}", family, _file_of(chain[0]), f, outer=chain[0])
            else:
                pending_main.append(f)
        else:
            file = _file_of(f.src)
            add(f"{family}:{file}", family, file, f)

    # "Document should have one main landmark" is fixed by whichever wrapper becomes
    # <main>; attach it to the landmark cluster holding the most page content.
    if pending_main:
        landmark = [c for c in clusters.values() if c.family == "landmarks"]
        if landmark:
            max(landmark, key=lambda c: len(c.findings)).findings.extend(pending_main)
        else:
            for f in pending_main:
                add("landmarks:unknown", "landmarks", None, f)
    return list(clusters.values())


def _title(c: Cluster) -> str:
    base = FAMILY_TITLES.get(c.family, c.family)
    if c.strategy == "token-contrast":
        return f"{base}: design token {c.meta['token']} ({c.meta['value']})"
    if c.family == "page-lang":
        return base
    if c.family == "landmarks" and c.meta.get("outer"):
        return f"{base}: wrapper at {c.meta['outer']}"
    return f"{base} in {c.file}" if c.file else base


def _evidence(c: Cluster) -> dict:
    samples, seen = [], set()
    images = []
    for f in c.findings:
        loc = f.data.get("src") or json.dumps(f.target)
        if f.data.get("image_png_b64") and len(images) < 3:
            images.append({"src": f.data.get("src"), "png": f.data["image_png_b64"]})
        if loc in seen or len(samples) >= 6:
            continue
        seen.add(loc)
        samples.append({"page": f.page, "rule": f.rule, "html": f.html[:400], "summary": (f.summary or "")[:400],
                        "src": f.data.get("src"), "state": f.state, "target": f.target})
    return {"samples": samples, "images": images}


# ---------------------------------------------------------------- remediation agent


@dataclass
class Edit:
    file: str
    find: str
    replace: str


def apply_edits(content: str, edits: list[dict]) -> str:
    for e in edits:
        n = content.count(e["find"])
        if n != 1:
            raise ValueError(f"edit target found {n} times in {e['file']}: {e['find'][:60]!r}")
        content = content.replace(e["find"], e["replace"], 1)
    return content


def unified(file: str, before: str, after: str) -> str:
    """A diff `git apply` accepts, also for files with \\r\\n endings or no newline at the end."""
    def lines(text: str) -> list[str]:  # not splitlines(): that also splits on form feeds and U+2028
        return re.findall(r"[^\n]*\n|[^\n]+$", text)

    out = []
    for line in difflib.unified_diff(lines(before), lines(after), fromfile=f"a/{file}", tofile=f"b/{file}"):
        out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(out)


def fix_token_contrast(c: Cluster, sources: dict[str, str]) -> dict:
    current = colors.parse_color(c.meta["colour"])
    against = [(colors.parse_color(p["other"]), p["need"]) for p in c.meta["pairs"].values()]
    new = colors.adjust_to_contrast(current, against)
    if new is None:
        return {"tier": "human", "explanation": (
            f"{c.meta['token']} is used against both light and dark colours, so no single change to it "
            "meets contrast everywhere. Split the token per use.")}
    new_hex = colors.to_hex(new)
    text = sources[c.file]
    m = re.search(re.escape(c.meta["token"]) + r"\s*:\s*" + re.escape(c.meta["value"]), text)
    if not m:
        return {"tier": "human", "explanation": f"could not locate the declaration of {c.meta['token']}"}
    decl = m.group(0)
    worst = min(colors.contrast(current, o) for o, _ in against)
    best = min(colors.contrast(new, o) for o, _ in against)
    return {
        "tier": "safe",
        "explanation": (
            f"{c.meta['token']} ({c.meta['value']}) is the colour behind {len(c.findings)} contrast failures "
            f"on {len({f.page for f in c.findings})} pages. Changing it once to {new_hex} keeps the hue and raises "
            f"the lowest contrast from {worst:.2f}:1 to {best:.2f}:1 against every background it is used on."
        ),
        "edits": [{"file": c.file, "find": decl, "replace": decl.replace(c.meta["value"], new_hex)}],
    }


def fix_page_lang(c: Cluster, sources: dict[str, str]) -> dict:
    text = sources.get("index.html")
    if text is None:
        return {"tier": "human", "explanation": "index.html not found; add a lang attribute to the <html> element."}
    m = re.search(r"<html(\s[^>]*)?>", text, re.I)
    if not m or "lang=" in m.group(0).lower():
        return {"tier": "human", "explanation": "the <html> element could not be patched automatically."}
    tag = m.group(0)
    return {
        "tier": "safe",
        "explanation": "Screen readers pick a pronunciation from the page language. Declares English on the root "
                       "<html> element, which every page shares. Change the code if the site is in another language.",
        "edits": [{"file": "index.html", "find": tag, "replace": tag[:5] + ' lang="en"' + tag[5:]}],
    }


SYSTEM_PROMPT = """You are a senior accessibility engineer fixing WCAG 2.2 AA failures in a React codebase.
You receive one source file and the root causes found in it by automated testing of the built site.
Each failing element was traced to an exact line and column of this file.

Rules:
- Make the smallest change that fixes the root cause at its source. Change the component once, not each use.
- Prefer native semantics over ARIA: a <label> for a field, <main>/<header>/<footer>/<nav> for regions,
  a real <button>. Use aria-label only for icon-only controls with no visible text.
- Never invent facts. Alt text and names must come from what the image shows, from data already in the
  code (for example a product name prop) or from what the code shows a control does. Do not name a
  brand, person or destination the code does not show: a link to example.com is not "Facebook".
  If the code does not show what a link or button is for, set needs_human to true and ask one short question.
- An image that only decorates gets alt="". An image that carries information (a chart, a size table,
  text) needs that information in the alt or nearby text. If you cannot tell an image's purpose, set
  needs_human to true and ask one short question.
- Only use CSS classes the project already defines (see "Project styles"). Do not change styling,
  copy or behaviour beyond the fix. Keep the file's code style.
- Each change belongs to one root cause. If the edits for one root cause also fix another, give the
  other no edits and set its "fixed_by" to the id of the root cause whose edits fix it.
- Each edit's "find" must be copied exactly from the file, long enough to occur exactly once, without
  the line numbers. "replace" is the full replacement text for that span. Edits must not overlap.

Return JSON only:
{"fixes": [{"root_cause_id": <int>, "explanation": "<one or two sentences: cause and fix>",
  "confidence": <0..1>, "needs_human": <bool>, "question": "<only if needs_human>",
  "fixed_by": <root_cause_id or null>,
  "edits": [{"find": "<exact text>", "replace": "<new text>"}]}]}"""

HIDDEN_CLASSES = ("sr-only", "visually-hidden", "visuallyhidden", "screen-reader-text", "a11y-hidden")


def defined_classes(sources: dict[str, str]) -> set[str] | None:
    """Class names the project's own stylesheets define; None when that can't be known
    (Tailwind generates its classes, and a stylesheet loaded from elsewhere is not in the repo)."""
    css = {f: t for f, t in sources.items() if f.endswith((".css", ".scss"))}
    if any("@tailwind" in t or "tailwindcss" in t for t in css.values()) or \
            any(re.search(r"(^|/)tailwind\.config\.", f) for f in sources):
        return None
    if re.search(r"<link[^>]+href=[\"']https?://[^>]*stylesheet|<link[^>]+stylesheet[^>]*href=[\"']https?://",
                 sources.get("index.html", "")):
        return None
    return {m for t in css.values() for m in re.findall(r"\.(-?[_a-zA-Z][\w-]*)", t)}


def _class_tokens(text: str) -> set[str]:
    return {c for m in re.findall(r"class(?:Name)?\s*=\s*[\"']([^\"']*)[\"']", text) for c in m.split()}


def undefined_classes(edits: list[dict], sources: dict[str, str]) -> list[str]:
    """Classes a patch adds that no stylesheet in the project defines."""
    known = defined_classes(sources)
    if known is None:
        return []
    added = set().union(*[_class_tokens(e["replace"]) - _class_tokens(e["find"]) for e in edits]) if edits else set()
    return sorted(added - known)


def style_notes(sources: dict[str, str]) -> str:
    known = defined_classes(sources)
    if known is None:
        return "Project styles: classes come from a framework or an external stylesheet; use only classes already used in this file."
    hidden = [c for c in HIDDEN_CLASSES if c in known]
    if hidden:
        return f'Project styles: for text only screen readers should get, use the existing class "{hidden[0]}".'
    return ("Project styles: the project defines no visually hidden class (no sr-only or similar), so do not use one. "
            "Use a visible <label>, or aria-label on an icon-only control.")


def _numbered(text: str) -> str:
    return "\n".join(f"{i + 1:4d} | {line}" for i, line in enumerate(text.splitlines()))


def _text(value) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def read_fixes(data: dict) -> dict[int, dict]:
    """The model's answer in the shape the loop relies on: {root cause id: fix}.

    The answer is outside input: a field can be missing or have another type. An unusable fix or
    edit is dropped; ValueError means nothing in the answer follows the format.
    """
    items = data.get("fixes")
    if not isinstance(items, list):
        raise ValueError('the answer has no "fixes" list')
    fixes: dict[int, dict] = {}
    for item in items:
        rc_id = _as_int(item.get("root_cause_id")) if isinstance(item, dict) else None
        if rc_id is None:
            continue
        raw = item.get("edits")
        edits = [{"find": e["find"], "replace": e["replace"]} for e in (raw if isinstance(raw, list) else [])
                 if isinstance(e, dict) and isinstance(e.get("find"), str) and e["find"].strip()
                 and isinstance(e.get("replace"), str)]
        try:
            confidence = float(item.get("confidence") or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        fixes[rc_id] = {
            "explanation": _text(item.get("explanation")),
            "question": _text(item.get("question")),
            # Half a patch is not a fix: if any edit was unusable, a person decides.
            "needs_human": item.get("needs_human") is True or (isinstance(raw, list) and len(edits) < len(raw)),
            "fixed_by": _as_int(item.get("fixed_by")),
            "confidence": confidence,
            "edits": edits,
        }
    if items and not fixes:
        raise ValueError("no fix in the answer names a root cause")
    return fixes


def model_fix_file(file: str, items: list[tuple[int, Cluster]], sources: dict[str, str],
                   only_remembered: bool = False, notify=lambda msg: None) -> tuple[dict, dict]:
    """One model call for every root cause in one file. Returns ({rc id: fix}, call info).

    The answer is remembered for the same code with failures in the same places. So the question
    numbers the root causes itself (their database ids are new in every run), and what differs
    between two scans of one site, such as counts and example pages, is not part of the key.
    """
    items = sorted(items, key=lambda item: (item[1].family, item[1].key))
    ids = {n: rc_id for n, (rc_id, _) in enumerate(items, 1)}
    remember_as = json.dumps([file, sources[file], style_notes(sources), [
        (c.family, sorted({f.rule for f in c.findings}), sorted({f.data.get("src") or "" for f in c.findings}))
        for _, c in items]])
    lines = [f"File: {file}", "", _numbered(sources[file]), "", "Root causes in this file:"]
    images: list[str] = []
    for number, (_, c) in enumerate(items, 1):
        locs = Counter(f.data.get("src") for f in c.findings)
        lines.append(f"\n- root_cause_id {number} ({c.family}): {', '.join(sorted({f.rule for f in c.findings}))}")
        lines.append(f"  rule help: {c.findings[0].help}")
        lines.append(f"  {len(c.findings)} failing elements on {len({f.page for f in c.findings})} pages")
        lines.append("  source locations (line:col -> count): " + ", ".join(
            f"{(loc or '?').split(':', 1)[-1]} x{n}" for loc, n in locs.most_common(8)))
        for sample in _evidence(c)["samples"][:4]:
            lines.append(f"  example on {sample['page']}: {sample['html'][:240]}")
            if sample["summary"]:
                lines.append(f"    axe says: {sample['summary'][:240]}")
        for img in _evidence(c)["images"]:
            images.append(img["png"])
            lines.append(f"  attached image #{len(images)} is the element at {img['src']}")
    lines.append("\n" + style_notes(sources))
    if any(c.family == "landmarks" for _, c in items):
        lines.append("\nFor landmark root causes, the location is the outermost wrapper element whose content "
                     "is not inside any landmark. Make that wrapper the right landmark element.")
    result = llm.complete_json(SYSTEM_PROMPT, "\n".join(lines), images[:4], purpose=f"remediate:{file}",
                               check=read_fixes, remember_as=remember_as, only_remembered=only_remembered,
                               notify=notify)
    fixes = {ids[n]: {**fx, "fixed_by": ids.get(fx["fixed_by"])}
             for n, fx in read_fixes(result.data).items() if n in ids}
    return fixes, {"provider": result.provider, "model": result.model, "cached": result.cached,
                   "latency_ms": result.latency_ms, "images": len(images[:4])}


# ---------------------------------------------------------------- verification agent


def overlay(rcs: list[RootCause], sources: dict[str, str]) -> tuple[dict[str, str], list[int]]:
    """Apply the edits of the given root causes, in order, to the pristine sources.

    A patch that no longer applies (it was written on top of a patch that is now left out)
    is skipped; its id is returned so the caller can say so.
    """
    files: dict[str, str] = {}
    skipped: list[int] = []
    for rc in rcs:
        after: dict[str, str] = {}
        try:
            for e in rc.edits:
                f = e["file"]
                after[f] = apply_edits(after.get(f, files.get(f, sources[f])), [e])
        except (ValueError, KeyError):
            skipped.append(rc.id)
            continue
        files.update(after)
    return files, skipped


def apply_root_cause(edits: list[dict], working: dict[str, str], applied: dict[str, list],
                     sources: dict[str, str]) -> tuple[dict[str, str], list[dict], list[int], list[int]]:
    """Apply one root cause's edits on top of the patches accepted before it.

    One model answer can change the same element under two root causes (an icon link's name
    and its image's alt). An edit whose target an earlier patch already changed is then:
    rebased onto that patch when its target can still be found, or counted as covered by it.
    Returns (changed files, the edits it makes itself, root causes whose patches cover the
    rest, root causes its own edits build on).
    """
    after: dict[str, str] = {}
    own: list[dict] = []
    covered: list[int] = []
    builds_on: list[int] = []
    for e in edits:
        f = e["file"]
        current = after.get(f, working.get(f, sources[f]))
        n = current.count(e["find"])
        if n == 1:
            after[f] = current.replace(e["find"], e["replace"], 1)
            own.append(e)
            continue
        earlier = applied.get(f, [])
        if n == 0:
            owner = _already_made(e, earlier, current)
            if owner is not None:
                covered.append(owner)
                continue
            rebased, bases = _rebase(e, earlier)
            if bases and current.count(rebased["find"]) == 1:
                after[f] = current.replace(rebased["find"], rebased["replace"], 1)
                own.append(rebased)
                builds_on += bases
                continue
            owner = _overlapping(e, earlier, sources[f])
            if owner is not None:
                covered.append(owner)
                continue
        raise ValueError(f"edit target found {n} times in {f}: {e['find'][:60]!r}")
    return after, own, list(dict.fromkeys(covered)), list(dict.fromkeys(builds_on))


def _already_made(e: dict, earlier: list[tuple[int, dict]], current: str) -> int | None:
    """The earlier root cause whose patch already makes exactly this change."""
    if e["replace"].strip() and e["replace"] in current:
        for rc_id, pe in reversed(earlier):
            if e["replace"] in pe["replace"]:
                return rc_id
    return None


def _rebase(e: dict, earlier: list[tuple[int, dict]]) -> tuple[dict, list[int]]:
    """Rewrite an edit whose target contains code an earlier patch changed, so it applies after it.
    The earlier change is kept unless this edit already rewrites that code itself."""
    find, replace, bases = e["find"], e["replace"], []
    for rc_id, pe in earlier:
        if pe["find"] and pe["find"] in find:
            find = find.replace(pe["find"], pe["replace"], 1)
            if pe["find"] in replace:
                replace = replace.replace(pe["find"], pe["replace"], 1)
            bases.append(rc_id)
    return {**e, "find": find, "replace": replace}, bases


def _overlapping(e: dict, earlier: list[tuple[int, dict]], pristine: str) -> int | None:
    """The earlier root cause whose patch rewrote code this edit targets."""
    if pristine.count(e["find"]) != 1:
        return None
    start = pristine.find(e["find"])
    end = start + len(e["find"])
    for rc_id, pe in earlier:
        s0 = pristine.find(pe["find"])
        if s0 >= 0 and s0 < end and start < s0 + len(pe["find"]):
            return rc_id
    return None


TIER_ORDER = {"safe": 0, "approve": 1, "human": 2}


def merge_into(into: RootCause, rc: RootCause, rc_findings: dict[int, list], why: str) -> None:
    """Fold a root cause into the one whose patch fixes it: its failures are verified there."""
    rc_findings[into.id] = rc_findings[into.id] + rc_findings[rc.id]
    into.finding_count += rc.finding_count
    into.page_count = len({f.page for f in rc_findings[into.id]})
    into.rules = sorted(set(into.rules) | set(rc.rules))
    if into.tier == "safe" and rc.tier != "safe":
        into.tier, into.decision = "approve", None
    rc.status = "merged"
    rc.edits, rc.diff = [], None
    rc.verification = {"merged_into": into.id}
    note = f"Fixed by the patch for \u201c{into.title}\u201d, which {why}; these failures are checked as part of that patch."
    rc.explanation = f"{rc.explanation} {note}" if rc.explanation else note


def compare(baseline: list[F], after: list[F], rc_findings: dict[int, list[F]]) -> tuple[dict, list[F]]:
    """Multiset comparison by element key: one source line rendered three times on a page
    counts three times."""
    after_count = Counter(f.key for f in after if f.kind == "violation")
    base_count = Counter(f.key for f in baseline if f.kind == "violation")
    per_rc = {}
    for rc_id, fs in rc_findings.items():
        mine = Counter(f.key for f in fs)
        remaining = sum(min(n, after_count.get(k, 0)) for k, n in mine.items())
        per_rc[rc_id] = {"before": sum(mine.values()), "after": remaining}
    new = []
    spare = after_count - base_count  # keys that appear more often than before
    for f in after:
        if f.kind == "violation" and spare.get(f.key, 0) > 0:
            spare[f.key] -= 1
            new.append(f)
    return per_rc, new


# ---------------------------------------------------------------- the loop


def _origin_map(before: str, after: str):
    """Translate a position in the patched text to the same code's position in the original.

    Source tags are line and column numbers, so a patch that adds a line moves every element
    below it. Compared as they are, an untouched failure would look both fixed (its old place is
    empty) and new (its new place was not known).
    """
    old, new = before.splitlines(), after.splitlines()
    blocks = difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()

    def translate(line: int, col: int) -> tuple[int, int] | None:
        for tag, i1, i2, j1, j2 in blocks:
            if j1 <= line - 1 < j2:
                if tag == "equal":
                    return i1 + (line - 1 - j1) + 1, col
                was, now = "\n".join(old[i1:i2]), "\n".join(new[j1:j2])
                at = sum(len(x) + 1 for x in new[j1:line - 1]) + col - 1
                for a, b, size in difflib.SequenceMatcher(None, was, now, autojunk=False).get_matching_blocks():
                    if b <= at < b + size:
                        text = was[: a + at - b]
                        return i1 + text.count("\n") + 1, len(text) - (text.rfind("\n") + 1) + 1
        return None

    return translate


def to_original_positions(found: list[F], sources: dict[str, str], files: dict[str, str]) -> list[F]:
    """Rewrite source tags of a patched build to the positions the baseline used."""
    maps = {name: _origin_map(sources[name], text) for name, text in files.items()}
    known: dict[str, str] = {}

    def original(loc: str | None) -> str | None:
        name = _file_of(loc)
        if name not in maps:
            return loc
        if loc not in known:
            line, col = loc.rsplit(":", 2)[1:]
            place = maps[name](int(line), int(col))
            # Code the patch wrote has no old position; "+" keeps it apart from every one that does.
            known[loc] = f"{name}:{place[0]}:{place[1]}" if place else f"{name}:+{line}:{col}"
        return known[loc]

    for f in found:
        if f.data.get("src") or f.data.get("src_chain"):
            f.data = {**f.data, "src": original(f.data.get("src")),
                      "src_chain": [original(x) for x in f.data.get("src_chain") or []]}
    return found


def attribute(new: list[F], active: list[RootCause]) -> Counter:
    """The patches that may have caused the new failures: for each failure, first those that
    edited a file on the element's source chain, otherwise contrast tokens whose new value is
    one of the failing colours, otherwise patches of the same rule family."""
    suspects: Counter = Counter()
    for f in new:
        files = {_file_of(loc) for loc in (f.data.get("src_chain") or []) + [f.data.get("src")] if loc}
        by_file = [rc for rc in active if files & {e["file"] for e in rc.edits}]
        if by_file:
            hit = by_file
        elif f.rule == "color-contrast":
            colours = {_hex(f.data.get("fgColor")), _hex(f.data.get("bgColor"))}
            hit = [rc for rc in active if rc.strategy == "token-contrast"
                   and any(_hex(e["replace"].split(":")[-1]) in colours for e in rc.edits)]
        else:
            hit = [rc for rc in active if rc.family == FAMILY.get(f.rule, "other")]
        for rc in hit:
            suspects[rc.id] += 1
    return suspects


PER_TEMPLATE = 3
MAX_VERIFY_PAGES = 60
_DYNAMIC = re.compile(r"^(\d+|[0-9a-f]{8,}|[0-9a-f-]{36})$", re.I)


def template_of(path: str) -> str:
    """/products/42 -> /products/:id ; keeps static segments."""
    base = path.split("?")[0]
    return "/".join(":id" if _DYNAMIC.match(seg) else seg for seg in base.split("/"))


def sample_paths(paths: list[str]) -> list[str]:
    """Pages built from one template share their source, so a few of each are enough to
    find and verify every root cause. Keeps the crawl order (shallow pages first)."""
    seen: Counter = Counter()
    out = []
    for p in paths:
        t = template_of(p)
        if seen[t] < PER_TEMPLATE:
            seen[t] += 1
            out.append(p)
    return out[:MAX_VERIFY_PAGES]


def _as_int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# Model calls stop after this many seconds so one run always finishes inside the task's time limit.
MODEL_STAGE_BUDGET_S = float(os.getenv("MODEL_STAGE_BUDGET_S", "900"))


# Problems that no further call in this run can get past, in words for the dashboard.
MODEL_PROBLEMS = {
    "no_key": "No AI key is set on this server, so no patch was written for this root cause. "
              "Set GEMINI_API_KEY and run the fix again.",
    "bad_key": "The AI provider rejected this server's key, so no patch was written for this root cause. "
               "Set a valid GEMINI_API_KEY and run the fix again.",
    "quota": "The free AI quota for today is used up, so no patch was written for this root cause. Run the fix "
             "again tomorrow: answers already received are cached, so only the rest is asked again.",
}


def run_remediation(run_id: str) -> None:
    run = Run(run_id)
    with session_scope() as s:
        r = s.get(RemediationRun, run_id)
        scan = s.get(Scan, r.scan_id)
        repo_url = r.repo_url
        paths = []
        for p in s.scalars(select(Page).where(Page.scan_id == scan.id, Page.status == "done", Page.error.is_(None)).order_by(Page.id)):
            u = urlparse(p.url)
            paths.append((u.path or "/") + (f"?{u.query}" if u.query else ""))
        s.query(RootCause).filter(RootCause.run_id == run_id).delete()  # clean slate on redelivery

    if PUBLIC_DEMO and not workspace.is_sample(repo_url) and repo_url not in DEMO_REPOS:
        raise RuntimeError("this public demo fixes only the bundled sample site")
    if not paths:
        raise RuntimeError("the scan read no pages, so there is nothing to fix")

    # --- prepare
    run.stats(started_at=utcnow().isoformat())
    run.event("preparing", f"Fetching source ({'bundled sample site' if workspace.is_sample(repo_url) else repo_url})")
    ws = workspace.prepare(run_id, repo_url)
    run.stats(source=ws.source)
    all_paths = paths
    ws.entry = paths[0].split("?")[0]
    paths = sample_paths(all_paths)
    if len(paths) < len(all_paths):
        run.event("preparing", f"Verifying {len(paths)} representative pages of {len(all_paths)} "
                               f"(at most {PER_TEMPLATE} per page template)")
    t0 = time.monotonic()
    workspace.install(ws)
    run.event("preparing", f"Installed dependencies in {time.monotonic() - t0:.0f}s")
    sources = {f: ws.read(f) for f in ws.source_files()}

    # --- analysis agent: baseline on an instrumented build
    run.event("baseline", f"Building an instrumented copy and scanning {len(paths)} pages")
    baseline, meta, rendered = scan_build(ws, "baseline", {}, paths, capture_images=True)
    if not rendered:
        raise RuntimeError("none of the pages could be opened on a fresh build of the source; "
                           "check that the repository is the source of the scanned site")
    if not any(r.text or r.images or r.controls for r in rendered.values()):
        raise RuntimeError("a fresh build of the source shows only blank pages, so fixes could not be verified; "
                           "the project may need environment variables or a server that the build does not have, "
                           f"or run under another path than the scanned {ws.entry}")
    paths = [p for p in paths if p in rendered]  # a page without a baseline has nothing to compare with
    violations = [f for f in baseline if f.kind == "violation"]
    review = [f for f in baseline if f.kind == "review"]
    mapped = sum(1 for f in violations if f.src)
    run.stats(baseline={**meta, "violations": len(violations), "needs_review": len(review),
                        "mapped_to_source": mapped})
    run.event("analysing", (
        f"{len(violations)} violations on {meta['pages']} pages; {mapped} traced to a source line; "
        f"{len(review)} need a human review" + ("" if meta["instrumented"] else "; source tagging unavailable")))

    # --- root-cause agent
    clusters = cluster(violations, sources)
    run.event("clustering", f"Grouped {len(violations)} violations into {len(clusters)} root causes")
    rc_findings: dict[int, list[F]] = {}
    with session_scope() as s:
        for c in sorted(clusters, key=lambda c: -len(c.findings)):
            locs = Counter(f.data.get("src") for f in c.findings if f.data.get("src"))
            rc = RootCause(
                run_id=run_id, key=c.key, family=c.family, rules=sorted({f.rule for f in c.findings}),
                title=_title(c), file=c.file, locations=[{"src": k, "count": n} for k, n in locs.most_common(10)],
                finding_count=len(c.findings), page_count=len({f.page for f in c.findings}),
                evidence={**_evidence(c), "meta": {k: v for k, v in c.meta.items() if k != "pairs"}},
                strategy=c.strategy, tier=MAX_TIER.get(c.family, "approve"),
            )
            s.add(rc)
            s.flush()
            rc_findings[rc.id] = c.findings
            c.meta["rc_id"] = rc.id
    by_id = {c.meta["rc_id"]: c for c in clusters}

    # --- remediation agent
    run.event("remediating", "Writing fixes: computed fixes first, then one model call per file")
    fixes: dict[int, dict] = {}
    for rc_id, c in by_id.items():
        if c.strategy == "token-contrast":
            fixes[rc_id] = {**fix_token_contrast(c, sources), "strategy": "computed"}
        elif c.strategy == "page-lang":
            fixes[rc_id] = {**fix_page_lang(c, sources), "strategy": "computed"}

    untraced = "These elements could not be traced to a source file."
    if any(name.endswith((".jsx", ".tsx")) for name in sources):
        untraced += " They may be made inside a component library, or outside React."
    else:
        untraced += " A11yPilot traces elements in React JSX files, and this project has none."
    per_file: dict[str, list[tuple[int, Cluster]]] = defaultdict(list)
    for rc_id, c in by_id.items():
        if rc_id in fixes:
            continue
        if c.file and c.file in sources:
            per_file[c.file].append((rc_id, c))
        else:
            fixes[rc_id] = {"tier": "human", "strategy": "none", "explanation": untraced}
    calls = cached = failed_in_row = 0
    problem = None if llm.available() else "no_key"  # why the model wrote no patches, for the dashboard
    model_deadline = time.monotonic() + MODEL_STAGE_BUDGET_S
    for file, items in per_file.items():
        skip = None
        if problem in MODEL_PROBLEMS:
            skip = MODEL_PROBLEMS[problem]
        elif failed_in_row >= 2:
            skip = ("The model service failed for two files in a row, so this file was skipped. Run the fix "
                    "again later: answers already received are cached, so only the skipped files are asked again.")
        elif time.monotonic() > model_deadline:
            skip = ("The time allowed for model calls in one run was used up, so this file was skipped. Run the fix "
                    "again later: answers already received are cached, so only the skipped files are asked again.")
        try:
            got, info = model_fix_file(file, items, sources, only_remembered=skip is not None,
                                       notify=lambda msg, file=file: run.event("remediating", f"{file}: {msg}"))
            calls += 1
            cached += info["cached"]
            if not info["cached"]:
                failed_in_row, problem = 0, None
            run.event("remediating", f"{file}: {len(items)} root causes, {info['provider']} {info['model']}"
                      + (" (cached)" if info["cached"] else f" in {info['latency_ms']} ms"))
        except llm.LLMUnavailable as exc:
            if skip:
                for rc_id, _ in items:
                    fixes[rc_id] = {"tier": "human", "strategy": "none", "explanation": skip}
                if problem != "no_key":
                    why = skip.split(",")[0]
                    run.event("remediating", f"{file}: skipped ({why[0].lower()}{why[1:]})")
                continue
            got, info = None, None
            failed_in_row += 1
            problem = exc.reason
            run.event("remediating", f"{file}: model unavailable ({str(exc)[:200]})")
        for rc_id, c in items:
            if got is None:
                fixes[rc_id] = {"tier": "human", "strategy": "none", "explanation": MODEL_PROBLEMS.get(problem) or (
                    "Every configured model was busy or out of quota for this file, so no patch was written. "
                    "Run the fix again later.")}
                continue
            fx = got.get(rc_id)
            if not fx:
                fixes[rc_id] = {"tier": "human", "strategy": "model", "explanation": "The model returned no fix."}
                continue
            edits = [{"file": file, **e} for e in fx["edits"]]
            tier = MAX_TIER.get(c.family, "approve")
            if fx["needs_human"] or not edits:
                tier = "human"
            elif c.family == "image-alt" and fx["confidence"] < 0.6:
                tier = "human"
            explanation = fx.get("explanation")
            unknown = undefined_classes(edits, sources)
            if unknown:
                explanation = (f"{explanation or ''} Check before merging: the patch uses the class "
                               f"{', '.join(unknown)}, which no stylesheet in the project defines.").strip()
            fixes[rc_id] = {"tier": tier, "strategy": "model", "explanation": explanation,
                            "question": fx.get("question"), "edits": edits, "fixed_by": fx.get("fixed_by"),
                            "confidence": fx.get("confidence"), "model": info}
    run.stats(model={"calls": calls, "cached": cached, "configured": [p.name for p in llm.providers()],
                     "problem": problem})

    # Validate each patch applies, in order, and record its own diff.
    working: dict[str, str] = {}
    applied: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    with session_scope() as s:
        rcs = s.scalars(select(RootCause).where(RootCause.run_id == run_id).order_by(RootCause.id)).all()
        by_rc = {rc.id: rc for rc in rcs}
        for rc in rcs:
            fx = fixes.get(rc.id, {})
            rc.tier = fx.get("tier", "human")
            rc.explanation = fx.get("explanation")
            rc.question = fx.get("question")
            rc.model = fx.get("model")
            rc.strategy = fx.get("strategy", rc.strategy)
            edits = fx.get("edits") or []
            if not edits:
                rc.status = "no_patch"
                continue
            try:
                after, own, owners, bases = apply_root_cause(edits, working, applied, sources)
            except (ValueError, KeyError) as exc:
                rc.status = "no_patch"
                rc.tier = "human"
                rc.explanation = (rc.explanation or "") + f" (Patch could not be applied: {exc})"
                continue
            if not own:
                merge_into(by_rc[owners[0]], rc, rc_findings, "already makes this change")
                continue
            rc.edits = own
            rc.diff = "".join(unified(f, working.get(f, sources[f]), after[f]) for f in after)
            working.update(after)
            for e in own:
                applied[e["file"]].append((rc.id, e))
            rc.status = "proposed"
            if owners:
                rc.explanation = (rc.explanation or "") + " Part of this change is made by the patch for " + \
                    ", ".join(f"\u201c{by_rc[o].title}\u201d" for o in owners) + "."
            if bases:
                rc.explanation = (rc.explanation or "") + " This patch applies on top of the patch for " + \
                    ", ".join(f"\u201c{by_rc[o].title}\u201d" for o in bases) + "."
            if rc.tier == "safe":
                rc.decision = "auto"

        # Root causes the model says another root cause's edits already fix.
        for rc in rcs:
            target = by_rc.get(_as_int(fixes.get(rc.id, {}).get("fixed_by")))
            while target is not None and target.status == "merged":
                target = by_rc.get((target.verification or {}).get("merged_into"))
            if rc.status == "no_patch" and not rc.edits and target is not None and target.id != rc.id \
                    and target.status == "proposed":
                merge_into(target, rc, rc_findings, "fixes these elements too")

    # --- verification agent
    verify(run, ws, sources, paths, baseline, rendered, rc_findings)


def build_culprit(exc: Exception, round_no: int, active: list[RootCause]) -> tuple[set[int], str]:
    """Find the patches behind a failed verification build: those that edit the file the build error names."""
    out = getattr(exc, "output", "") or str(exc)
    named = re.findall(rf"verify-{round_no}/(\S+?\.(?:jsx|tsx|js|ts|css|html))(?::(\d+):\d+|: ([^\n]+))?", out)
    for path, line, msg in sorted(named, key=lambda m: not (m[1] or m[2])):
        broken = {rc.id for rc in active if any(e.get("file") == path for e in (rc.edits or []))}
        if broken:
            detail = (msg or "").strip() or (f"line {line}" if line else "build error")
            return broken, f"{path}: {detail[:160]}"
    return set(), ""


# Verification keeps going until a round is clean. Each round but the last rejects at least one
# patch, so it ends; this bounds the time when many patches are bad.
VERIFY_BUDGET_S = float(os.getenv("VERIFY_BUDGET_S", "600"))


def find_breaker(ws, name: str, sources: dict[str, str], active: list[RootCause], page: str | None,
                 broken) -> RootCause | None:
    """Find the patch that breaks a page (or, without one, the build) by binary search over how many patches are applied.

    broken(findings, rendered) judges one scan of that page. Patches are added in the order they
    were written, because a later one can build on an earlier one.
    """
    def breaks(n: int) -> bool:
        files, _ = overlay(active[:n], sources)
        try:
            found, _, rendered = scan_build(ws, name, files, [page] if page else [])
            found = to_original_positions(found, sources, files)
        except workspace.WorkspaceError:
            return True  # does not even build
        return broken(found, rendered)

    good, bad = 0, len(active)  # nothing applied is the baseline; everything applied is broken
    if breaks(0):
        return None  # the page differs from one scan to the next; no patch is to blame
    while bad - good > 1:
        mid = (good + bad) // 2
        if breaks(mid):
            bad = mid
        else:
            good = mid
    return active[bad - 1]


def verify(run: Run, ws, sources, paths, baseline, rendered, rc_findings) -> None:
    with session_scope() as s:
        candidates = s.scalars(select(RootCause).where(RootCause.run_id == run.id, RootCause.status == "proposed")
                               .order_by(RootCause.id)).all()
    if not candidates:
        run.event("done", "No patches to verify")
        _finish(run)
        return

    rejected: dict[int, str] = {}
    active = list(candidates)
    after, meta, new, per_rc = [], {}, [], {}
    clean = False  # the last scan covers exactly the patches in `active`
    unstable: set[tuple] = set()  # differences that also appear without any patch
    round_no = 0
    # Leave room before the task's own time limit, which would lose the whole run.
    deadline = min(time.monotonic() + VERIFY_BUDGET_S, run.t0 + 1500)

    def reject(rc: RootCause, why: str) -> None:
        nonlocal active
        rejected[rc.id] = why
        active = [a for a in active if a.id != rc.id]

    while active and not clean and time.monotonic() < deadline:
        round_no += 1
        files, skipped = overlay(active, sources)
        for rc in [rc for rc in active if rc.id in skipped]:
            reject(rc, "it was written on top of a patch that was rejected, and does not apply without it")
        if not active:
            break
        run.event("verifying", f"Round {round_no}: rebuilding with {len(active)} patches and re-scanning {len(paths)} pages")
        try:
            after, meta, now = scan_build(ws, f"verify-{round_no}", files, paths)
            after = to_original_positions(after, sources, files)
        except workspace.WorkspaceError as exc:
            broken, why = build_culprit(exc, round_no, active)
            if not broken:
                # The error names no patched file (a bundler message, say): search for the patch.
                culprit = find_breaker(ws, "search", sources, active, None, lambda _f, _r: False)
                if culprit is None:
                    raise
                broken, why = {culprit.id}, "the bundler reported an error"
            elif len(broken) > 1:
                # Several patches edit that file; only one need go.
                culprit = find_breaker(ws, "search", sources, [rc for rc in active if rc.id in broken], None,
                                       lambda _f, _r: False)
                if culprit is not None:
                    broken = {culprit.id}
            for rc in [rc for rc in active if rc.id in broken]:
                reject(rc, f"the patched file no longer builds: {why}")
            run.event("verifying", f"Rejected {len(broken)} patch{'es' if len(broken) != 1 else ''} that broke the build "
                                   f"({why}); trying again without {'them' if len(broken) != 1 else 'it'}")
            continue

        # First: do the pages still show what they showed? If not, their counts mean nothing.
        hurt = {p: why for p, why in damage(rendered, now).items() if ("page", p) not in unstable}
        if hurt:
            page, why = next(iter(hurt.items()))
            culprit = find_breaker(ws, "search", sources, active, page,
                                   lambda _f, r: bool(damage({page: rendered[page]}, r)))
            if culprit is None:
                unstable.add(("page", page))
                run.event("verifying", f"{page} also changes between scans without any patch; leaving it out")
                paths = [p for p in paths if p != page]
                baseline = [f for f in baseline if f.page != page]
                rc_findings = {k: [f for f in fs if f.page != page] for k, fs in rc_findings.items()}
                if not paths:
                    break
                continue
            reject(culprit, f"it damaged the page {page}: {why}")
            run.event("verifying", f"Rejected a patch that damaged {page} ({why}); trying again without it")
            continue

        per_rc, new = compare(baseline, after, {rc.id: rc_findings[rc.id] for rc in active})
        new = [f for f in new if f.key not in unstable]
        if not new:
            useless = [rc for rc in active if per_rc[rc.id]["after"] >= per_rc[rc.id]["before"]]
            if not useless:
                clean = True
                break
            # Scan once more without them, so the reported count is of exactly the accepted patches.
            for rc in useless:
                reject(rc, "the patch did not remove any failure")
            run.event("verifying", f"Rejected {len(useless)} patch{'es' if len(useless) != 1 else ''} that removed no failure")
            continue
        # Where the element's source names one patch, that is the one; otherwise search for it.
        suspects = attribute(new, active)
        worst = next(rc for rc in active if rc.id in suspects) if len(suspects) == 1 else None
        if worst is None:
            first = new[0]
            limit = Counter(f.key for f in baseline if f.kind == "violation")[first.key]
            worst = find_breaker(ws, "search", sources, active, first.page, lambda fs, _r: sum(
                1 for f in fs if f.kind == "violation" and f.key == first.key) > limit)
            if worst is None:
                unstable.update(f.key for f in new if f.page == first.page and f.rule == first.rule)
                continue
        examples = [f"{f.rule} on {f.page}" for f in new[:3]]
        reject(worst, "introduced new failures: " + ", ".join(examples))
        run.event("verifying", f"Rejected a patch that introduced {len(new)} new failures; trying again without it")

    if not clean:
        for rc in list(active):
            reject(rc, "it could not be verified: no clean build was reached in the time allowed")
    base_v = sum(1 for f in baseline if f.kind == "violation")
    after_v = sum(1 for f in after if f.kind == "violation") if clean else base_v
    with session_scope() as s:
        for rc in s.scalars(select(RootCause).where(RootCause.run_id == run.id, RootCause.status == "proposed")):
            if rc.id in rejected:
                rc.status = "rejected"
                rc.decision = None if rc.decision == "auto" else rc.decision
                rc.verification = {"reason": rejected[rc.id]}
                continue
            rc.verification = per_rc[rc.id]
            rc.status = "verified" if per_rc[rc.id]["after"] == 0 else "partial"
    # meta describes the last build; pages is what the counts below cover.
    run.stats(verification={**meta, "pages": len(paths), "violations_before": base_v, "violations_after": after_v,
                            "new_failures": 0, "rounds": round_no,
                            "patches_tested": len(candidates), "patches_rejected": len(rejected)})
    run.event("done", f"Verified: {base_v} -> {after_v} violations with the accepted patches applied"
              if clean else "No patch passed verification")
    _finish(run)


def _finish(run: Run) -> None:
    with session_scope() as s:
        r = s.get(RemediationRun, run.id)
        r.stage = "done"
        r.finished_at = utcnow()
