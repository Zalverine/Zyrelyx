"""HTTP API for starting scans and reading results."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import statistics
import threading
import time
from collections import Counter, defaultdict
from urllib.parse import urlparse

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select, update
from sqlalchemy.exc import SQLAlchemyError

from .celery_app import celery_app
from .config import (
    CORS_ORIGINS, DEMO_REPOS, MAX_ACTIVE_RUNS, MAX_ACTIVE_SCANS, MAX_PAGES_LIMIT, MAX_RUNS_PER_ADDRESS,
    MAX_SCANS_PER_ADDRESS, MAX_SCANS_PER_VISITOR, PUBLIC_DEMO, SAMPLE_SITE_HOSTS,
)
from .db import Finding, Owner, Page, RemediationRun, RootCause, Scan, init_db, session_scope, utcnow
from .safety import UnsafeURL, check_url, origin_of
from .tasks import remediate_task, scan_page_task

log = logging.getLogger(__name__)
app = FastAPI(title="A11yPilot API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def _startup() -> None:
    init_db()


class ScanIn(BaseModel):
    url: str = Field(max_length=2000)
    repo_url: str | None = Field(default=None, max_length=500)
    max_pages: int = Field(default=50, ge=1)
    label: str | None = Field(default=None, max_length=120)


def _iso(dt):
    return dt.isoformat() if dt else None


def _scan_summary(scan: Scan) -> dict:
    return {
        "id": scan.id,
        "target_url": scan.target_url,
        "repo_url": scan.repo_url,
        "label": scan.label,
        "status": scan.status,
        "max_pages": scan.max_pages,
        "created_at": _iso(scan.created_at),
        "started_at": _iso(scan.started_at),
        "finished_at": _iso(scan.finished_at),
    }


@app.get("/api/health")
def health() -> dict:
    from . import llm

    try:
        ai = llm.status()
    except SQLAlchemyError:
        return {"ok": False, "public_demo": PUBLIC_DEMO, "max_pages": MAX_PAGES_LIMIT, "ai": {"state": "ready", "providers": []}}
    return {"ok": True, "public_demo": PUBLIC_DEMO, "max_pages": MAX_PAGES_LIMIT, "ai": ai}


# The dashboard sends a random id it keeps in the browser. On the public demo it decides who may
# cancel a scan or approve a patch, so visitors can't change each other's work. It is not a login.
Visitor = Header(default=None, alias="X-Visitor", max_length=100)


# Set by Caddy (deploy/Caddyfile), which replaces whatever the client sent.
Address = Header(default=None, alias="X-Real-IP", max_length=100)

NETWORK = "net:"  # marks an owner row that holds a network, not a visitor
_address_key = os.urandom(32)  # new at every start, so stored hashes can't be traced back to addresses


def _network(address: str | None) -> str | None:
    """A hash of the visitor's network, or None when it is not known: then only the other limits
    apply, because one shared limit for everybody would lock visitors out."""
    try:
        ip = ipaddress.ip_address(address or "")
    except ValueError:
        return None
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if not PUBLIC_DEMO or not ip.is_global:
        return None
    # One IPv6 customer gets at least a /64, so single addresses would limit nobody.
    network = ipaddress.ip_network(f"{ip}/{32 if ip.version == 4 else 64}", strict=False)
    return hmac.new(_address_key, str(network).encode(), hashlib.sha256).hexdigest()


def _visitor_hash(visitor: str) -> str:
    return hashlib.sha256(visitor.encode()).hexdigest()


def _claim(s, item_id: str, visitor: str | None, network: str | None) -> None:
    if visitor and len(visitor) >= 16:
        s.add(Owner(item_id=item_id, visitor=_visitor_hash(visitor)))
    if network:
        s.add(Owner(item_id=NETWORK + item_id, visitor=network))


def _can_change(s, item_id: str, visitor: str | None) -> bool:
    if not PUBLIC_DEMO:
        return True
    owner = s.get(Owner, item_id)
    return bool(owner and visitor and owner.visitor == _visitor_hash(visitor))


def _has(s, visitor: str | None, model, unfinished) -> int:
    """How many unfinished scans or fix runs this visitor has on the public demo."""
    if not PUBLIC_DEMO or not visitor:
        return 0
    return s.scalar(select(func.count()).select_from(model).join(Owner, Owner.item_id == model.id)
                    .where(Owner.visitor == _visitor_hash(visitor), unfinished))


def _from_network(s, network: str | None, model, unfinished) -> int:
    """How many unfinished scans or fix runs were started from this network."""
    if not network:
        return 0
    return s.scalar(select(func.count()).select_from(model).join(Owner, Owner.item_id == NETWORK + model.id)
                    .where(Owner.visitor == network, unfinished))


def _one_at_a_time(s, name: str) -> None:
    """Hold a lock until this transaction ends, so two requests can't both pass a limit check."""
    s.execute(select(func.pg_advisory_xact_lock(func.hashtext(name))))


def _enqueue(task, item_id) -> None:
    """Hand a job to the workers, or answer 503 when the queue is unreachable."""
    try:
        task.delay(item_id)
    except Exception as exc:  # noqa: BLE001 - kombu and redis raise unrelated types here
        log.exception("could not enqueue %s", task.name)
        raise HTTPException(503, "The job queue is not reachable. Try again in a minute.") from exc


def _is_sample_scan(scan: Scan) -> bool:
    return urlparse(scan.target_url).hostname in SAMPLE_SITE_HOSTS


@app.post("/api/scans", status_code=201)
def create_scan(body: ScanIn, visitor: str | None = Visitor, address: str | None = Address) -> dict:
    from . import workspace

    network = _network(address)
    try:
        url = check_url(body.url)
    except UnsafeURL as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    repo_url = (body.repo_url or "").strip() or None
    if repo_url and not workspace.is_sample(repo_url):
        try:
            workspace.parse_repo_url(repo_url)  # say so now, not after the crawl
        except workspace.WorkspaceError as exc:
            raise HTTPException(400, str(exc)) from exc
    with session_scope() as s:
        if MAX_ACTIVE_SCANS:
            _one_at_a_time(s, "scans")
            active = s.scalar(select(func.count()).select_from(Scan).where(Scan.status.in_(("queued", "crawling"))))
            if active >= MAX_ACTIVE_SCANS:
                raise HTTPException(429, f"{active} scans are already running on this demo. Try again in a minute, "
                                         "or open a finished scan from the list.")
        if MAX_SCANS_PER_VISITOR and _has(s, visitor, Scan, Scan.status.in_(("queued", "crawling"))) >= MAX_SCANS_PER_VISITOR:
            raise HTTPException(429, f"You already have {MAX_SCANS_PER_VISITOR} scans running. "
                                     "Wait for one to finish, or cancel it.")
        if MAX_SCANS_PER_ADDRESS and _from_network(
                s, network, Scan, Scan.status.in_(("queued", "crawling"))) >= MAX_SCANS_PER_ADDRESS:
            raise HTTPException(429, f"{MAX_SCANS_PER_ADDRESS} scans from your network are already running. "
                                     "Try again in a minute, or open a finished scan from the list.")
        scan = Scan(
            target_url=url,
            origin=origin_of(url),
            repo_url=repo_url,
            max_pages=min(body.max_pages, MAX_PAGES_LIMIT),
            label=(body.label or "").replace("\x00", "").strip() or None,
        )
        s.add(scan)
        s.flush()
        page = Page(scan_id=scan.id, url=url, depth=0)
        s.add(page)
        s.flush()
        page_id, summary = page.id, _scan_summary(scan)
        _claim(s, scan.id, visitor, network)
    try:
        _enqueue(scan_page_task, page_id)
    except HTTPException:
        with session_scope() as s:
            s.delete(s.get(Scan, summary["id"]))
        raise
    return summary


@app.get("/api/scans")
def list_scans() -> list[dict]:
    with session_scope() as s:
        scans = s.scalars(select(Scan).order_by(Scan.created_at.desc()).limit(50)).all()
        # Violation count per scan, in one grouped query, for the scan list.
        violations = dict(
            s.execute(
                select(Finding.scan_id, func.count())
                .where(Finding.scan_id.in_([sc.id for sc in scans]), Finding.kind == "violation")
                .group_by(Finding.scan_id)
            ).all()
        ) if scans else {}
        pages: dict[str, dict] = defaultdict(dict)
        for scan_id, status, n in s.execute(
            select(Page.scan_id, Page.status, func.count())
            .where(Page.scan_id.in_([sc.id for sc in scans])).group_by(Page.scan_id, Page.status)
        ):
            pages[scan_id][status] = n
        fixed = set(s.scalars(
            select(RemediationRun.scan_id)
            .where(RemediationRun.scan_id.in_([sc.id for sc in scans]), RemediationRun.stage == "done")))
        out = []
        for scan in scans:
            item = _scan_summary(scan)
            item["fixed"] = scan.id in fixed
            item["pages"] = pages.get(scan.id, {})
            item["violations"] = violations.get(scan.id, 0)
            out.append(item)
        return out


def _metrics(scan: Scan, pages: list[Page]) -> dict:
    """All numbers are computed from recorded timestamps; nothing is estimated."""
    done = [p for p in pages if p.status == "done"]
    durations = [p.duration_ms for p in done if p.duration_ms is not None]
    waits = [
        (p.started_at - p.queued_at).total_seconds() * 1000
        for p in pages
        if p.started_at and p.queued_at
    ]
    elapsed = None
    if scan.started_at:
        end = scan.finished_at or max((p.finished_at for p in done if p.finished_at), default=None)
        if end:
            elapsed = (end - scan.started_at).total_seconds()
    per_worker = Counter(p.worker for p in done if p.worker)
    return {
        "pages_total": len(pages),
        "pages_done": len(done),
        "pages_failed": sum(1 for p in pages if p.status == "failed"),
        "pages_running": sum(1 for p in pages if p.status == "running"),
        "pages_queued": sum(1 for p in pages if p.status == "queued"),
        "retried_pages": sum(1 for p in pages if p.attempts > 1),
        "elapsed_s": round(elapsed, 2) if elapsed is not None else None,
        "pages_per_s": round(len(done) / elapsed, 3) if elapsed else None,
        "avg_page_ms": round(statistics.mean(durations)) if durations else None,
        "p95_page_ms": round(statistics.quantiles(durations, n=20)[-1]) if len(durations) >= 20 else None,
        "avg_queue_wait_ms": round(statistics.mean(waits)) if waits else None,
        "workers": [{"name": w, "pages": n} for w, n in per_worker.most_common()],
    }


@app.get("/api/scans/{scan_id}")
def get_scan(scan_id: str, visitor: str | None = Visitor) -> dict:
    with session_scope() as s:
        scan = s.get(Scan, scan_id)
        if scan is None:
            raise HTTPException(404, "scan not found")
        pages = s.scalars(select(Page).where(Page.scan_id == scan_id).order_by(Page.id)).all()
        # Counted in the database: the dashboard asks every second, and a large scan has thousands
        # of findings with their HTML.
        counts = s.execute(
            select(Finding.kind, Finding.impact, func.count(),
                   func.sum(case((Finding.state == "interaction", 1), else_=0)))
            .where(Finding.scan_id == scan_id).group_by(Finding.kind, Finding.impact)
        ).all()
        rules = s.scalar(select(func.count(Finding.rule_id.distinct()))
                         .where(Finding.scan_id == scan_id, Finding.kind == "violation"))
        by_kind: Counter = Counter()
        for kind, _, n, _ in counts:
            by_kind[kind] += n
        return {
            **_scan_summary(scan),
            # Why a scan failed: the first page's error, since nothing else was reached.
            "error": next((p.error for p in pages if p.error), None) if scan.status == "failed" else None,
            "is_sample": _is_sample_scan(scan),
            "can_change": _can_change(s, scan_id, visitor),
            "metrics": _metrics(scan, pages),
            "findings": {
                "violations": by_kind["violation"],
                "needs_review": by_kind["review"],
                "interaction_only": sum(int(n) for *_, n in counts),
                "by_impact": {impact: n for kind, impact, n, _ in counts if kind == "violation"},
                "rules": rules,
            },
            "pages": [
                {
                    "id": p.id,
                    "url": p.url,
                    "title": p.title,
                    "status": p.status,
                    "attempts": p.attempts,
                    "worker": p.worker,
                    "duration_ms": p.duration_ms,
                    "started_at": _iso(p.started_at),
                    "finished_at": _iso(p.finished_at),
                    "violations": p.violation_count,
                    "interactions": p.interactions or [],
                    "error": p.error,
                }
                for p in pages
            ],
        }


IMPACT_ORDER = {"critical": 0, "serious": 1, "moderate": 2, "minor": 3, None: 4}


@app.get("/api/scans/{scan_id}/findings")
def get_findings(scan_id: str) -> list[dict]:
    """Findings grouped by rule. Root causes are grouped separately, in agents.py."""
    with session_scope() as s:
        if s.get(Scan, scan_id) is None:
            raise HTTPException(404, "scan not found")
        rows = s.execute(
            select(Finding, Page.url).join(Page, Page.id == Finding.page_id).where(Finding.scan_id == scan_id)
        ).all()
        groups: dict[tuple, dict] = {}
        pages_per_group: dict[tuple, set] = defaultdict(set)
        for f, page_url in rows:
            key = (f.rule_id, f.kind)
            g = groups.setdefault(
                key,
                {
                    "rule_id": f.rule_id,
                    "kind": f.kind,
                    "impact": f.impact,
                    "help": f.help,
                    "help_url": f.help_url,
                    "wcag": [t for t in f.tags if t.startswith("wcag") and t[4:5].isdigit() and len(t) > 6],
                    "count": 0,
                    "interaction_only": 0,
                    "instances": [],
                },
            )
            g["count"] += 1
            g["interaction_only"] += f.state == "interaction"
            pages_per_group[key].add(page_url)
            if len(g["instances"]) < 25:
                g["instances"].append(
                    {"page": page_url, "target": f.target, "html": f.html, "summary": f.summary, "state": f.state, "data": f.data}
                )
        for key, g in groups.items():
            g["pages"] = len(pages_per_group[key])
        return sorted(groups.values(), key=lambda g: (g["kind"] != "violation", IMPACT_ORDER.get(g["impact"], 4), -g["count"]))


@app.post("/api/scans/{scan_id}/cancel")
def cancel_scan(scan_id: str, visitor: str | None = Visitor) -> dict:
    with session_scope() as s:
        scan = s.get(Scan, scan_id)
        if scan is None:
            raise HTTPException(404, "scan not found")
        if not _can_change(s, scan_id, visitor):
            raise HTTPException(403, "Only the visitor who started this scan can cancel it.")
        if scan.status in ("queued", "crawling"):
            scan.status = "cancelled"
            scan.finished_at = utcnow()
            s.execute(update(Page).where(Page.scan_id == scan_id, Page.status == "queued").values(status="cancelled"))
        return _scan_summary(scan)


_workers = {"until": 0.0, "list": []}
_workers_lock = threading.Lock()


@app.get("/api/workers")
def workers() -> list[dict]:
    """Live Celery workers, from a broadcast ping (1 second timeout).

    Every open home page asks, and each ping keeps a server thread busy for that second, so all
    of them share one answer for a few seconds.
    """
    if time.monotonic() > _workers["until"] and _workers_lock.acquire(blocking=not _workers["until"]):
        try:  # one request asks; the others get the previous answer meanwhile
            if time.monotonic() > _workers["until"]:
                replies = celery_app.control.inspect(timeout=1.0).active() or {}
                _workers["list"] = [{"name": name, "active": len(tasks)} for name, tasks in sorted(replies.items())]
        except Exception:  # noqa: BLE001 - broker down shows as no workers
            _workers["list"] = []
        finally:
            _workers["until"] = time.monotonic() + 3
            _workers_lock.release()
    return _workers["list"]


# ---------------------------------------------------------------- remediation


class RemediationIn(BaseModel):
    repo_url: str | None = Field(default=None, max_length=500)


def _rc_out(rc: RootCause) -> dict:
    ev = rc.evidence or {}
    return {
        "id": rc.id,
        "title": rc.title,
        "family": rc.family,
        "rules": rc.rules,
        "file": rc.file,
        "locations": rc.locations,
        "finding_count": rc.finding_count,
        "page_count": rc.page_count,
        "tier": rc.tier,
        "strategy": rc.strategy,
        "status": rc.status,
        "decision": rc.decision,
        "explanation": rc.explanation,
        "question": rc.question,
        "diff": rc.diff,
        "verification": rc.verification,
        "model": rc.model,
        "samples": ev.get("samples", [])[:4],
        "image_count": len(ev.get("images", [])),
    }


def _run_out(run: RemediationRun, with_causes: bool = True) -> dict:
    out = {
        "id": run.id,
        "scan_id": run.scan_id,
        "repo_url": run.repo_url,
        "stage": run.stage,
        "error": run.error,
        "events": run.events,
        "stats": run.stats,
        "created_at": _iso(run.created_at),
        "finished_at": _iso(run.finished_at),
    }
    if with_causes:
        out["root_causes"] = [_rc_out(rc) for rc in run.root_causes]
    return out


@app.post("/api/scans/{scan_id}/remediations", status_code=201)
def start_remediation(scan_id: str, body: RemediationIn, visitor: str | None = Visitor,
                      address: str | None = Address) -> dict:
    from . import workspace

    network = _network(address)
    with session_scope() as s:
        scan = s.get(Scan, scan_id)
        if scan is None:
            raise HTTPException(404, "scan not found")
        if scan.status != "done":
            raise HTTPException(409, "wait for the scan to finish")
        repo_url = (body.repo_url or "").strip() or scan.repo_url
        if workspace.is_sample(repo_url):
            # Fixing the shop's code with another site's pages would report numbers about neither.
            if not _is_sample_scan(scan):
                raise HTTPException(
                    403 if PUBLIC_DEMO else 400,
                    "This public demo fixes only the bundled sample site. Scan http://sample-site:4173/ to see fixes, "
                    "or run A11yPilot yourself to fix your own site." if PUBLIC_DEMO else
                    "Fixes need the site's source code: give the repository this site is built from.")
        else:
            try:
                workspace.parse_repo_url(repo_url)
            except workspace.WorkspaceError as exc:
                raise HTTPException(400, str(exc)) from exc
        if PUBLIC_DEMO and not workspace.is_sample(repo_url) and repo_url not in DEMO_REPOS:
            raise HTTPException(403, "This public demo fixes only the bundled sample site, because building a "
                                     "repository runs its code. Run A11yPilot yourself to fix your own repository.")
        _one_at_a_time(s, "runs")
        unfinished = RemediationRun.stage.not_in(("done", "failed"))
        current = s.scalars(select(RemediationRun).where(RemediationRun.scan_id == scan_id, unfinished)).first()
        if current is not None:
            return _run_out(current, with_causes=False)  # a double click, or a second visitor: show the same run
        if MAX_ACTIVE_RUNS:
            active = s.scalar(select(func.count()).select_from(RemediationRun).where(unfinished))
            if active >= MAX_ACTIVE_RUNS:
                raise HTTPException(429, f"{active} fix runs are already waiting on this demo. Try again in a few "
                                         "minutes, or open a scan marked \u201cFix run finished\u201d on the home page to see a "
                                         "finished one.")
        if _has(s, visitor, RemediationRun, unfinished):
            raise HTTPException(429, "Your other fix run is not finished yet. This demo runs one at a time per visitor.")
        if MAX_RUNS_PER_ADDRESS and _from_network(s, network, RemediationRun, unfinished) >= MAX_RUNS_PER_ADDRESS:
            raise HTTPException(429, f"{MAX_RUNS_PER_ADDRESS} fix runs from your network are not finished yet. "
                                     "Try again in a few minutes.")
        run = RemediationRun(scan_id=scan_id, repo_url=repo_url, events=[], stats={})
        s.add(run)
        s.flush()
        out = _run_out(run, with_causes=False)
        _claim(s, run.id, visitor, network)
    try:
        _enqueue(remediate_task, out["id"])
    except HTTPException:
        with session_scope() as s:
            s.delete(s.get(RemediationRun, out["id"]))
        raise
    return out


@app.get("/api/scans/{scan_id}/remediations")
def list_remediations(scan_id: str) -> list[dict]:
    with session_scope() as s:
        runs = s.scalars(
            select(RemediationRun).where(RemediationRun.scan_id == scan_id).order_by(RemediationRun.created_at.desc())
        ).all()
        return [_run_out(r, with_causes=False) for r in runs]


@app.get("/api/remediations/{run_id}")
def get_remediation(run_id: str, visitor: str | None = Visitor) -> dict:
    with session_scope() as s:
        run = s.get(RemediationRun, run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        ahead = s.scalar(select(func.count()).select_from(RemediationRun).where(
            RemediationRun.stage.not_in(("done", "failed")), RemediationRun.created_at < run.created_at,
        )) if run.stage == "queued" else 0
        return {**_run_out(run), "ahead": ahead, "can_change": _can_change(s, run_id, visitor)}


class DecisionIn(BaseModel):
    decision: str = Field(pattern="^(approved|rejected|reset)$")


@app.post("/api/root-causes/{rc_id}/decision")
def decide(rc_id: int, body: DecisionIn, visitor: str | None = Visitor) -> dict:
    with session_scope() as s:
        rc = s.get(RootCause, rc_id)
        if rc is None:
            raise HTTPException(404, "root cause not found")
        if not _can_change(s, rc.run_id, visitor):
            raise HTTPException(403, "Only the visitor who started this fix run can approve or reject its patches.")
        if body.decision == "approved" and rc.status not in ("verified", "partial"):
            raise HTTPException(409, "only verified patches can be approved")
        if (rc.run.stats or {}).get("pull_request"):
            raise HTTPException(409, "The pull request is already open. Change its branch on GitHub, or run the fix again.")
        undecided = "auto" if rc.tier == "safe" and rc.status in ("verified", "partial") else None
        rc.decision = undecided if body.decision == "reset" else body.decision
        return _rc_out(rc)


def accepted(run: RemediationRun) -> list[RootCause]:
    """Patches that go into the export: verified, and either safe or approved by a person."""
    return [
        rc for rc in run.root_causes
        if rc.status in ("verified", "partial") and rc.decision in ("auto", "approved")
    ]


@app.get("/api/remediations/{run_id}/patch", response_class=PlainTextResponse)
def download_patch(run_id: str, include: str = "accepted") -> PlainTextResponse:
    """A unified diff that applies with `git apply` at the repository root."""
    from .agents import overlay, unified
    from . import workspace

    with session_scope() as s:
        run = s.get(RemediationRun, run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        chosen = accepted(run) if include == "accepted" else [
            rc for rc in run.root_causes if rc.status in ("verified", "partial")
        ]
        try:
            ws = workspace.open_existing(run_id, (run.stats or {}).get("source") or {})
        except workspace.WorkspaceError as exc:
            raise HTTPException(410, str(exc)) from exc
        files = {e["file"] for rc in chosen for e in rc.edits}
        sources = {f: ws.read(f) for f in files}
        patched, skipped = overlay(chosen, sources)
        # Built from the files' own line endings, or `git apply` would refuse a CRLF file.
        body = "".join(unified(f, ws.native(f, sources[f]), ws.native(f, patched[f])) for f in sorted(patched))
        header = "".join(f"# {rc.id}: {rc.title}\n" for rc in chosen if rc.id not in skipped)
        header += "".join(f"# left out {rc.id}: {rc.title} (it only applies on top of a patch that is not included)\n"
                          for rc in chosen if rc.id in skipped)
    return PlainTextResponse(
        header + body,
        headers={"Content-Disposition": f'attachment; filename="a11ypilot-{run_id}.patch"'},
    )


@app.post("/api/remediations/{run_id}/pull-request")
def create_pull_request(run_id: str) -> dict:
    """Commit each accepted patch as its own commit on a new branch and open a pull request."""
    import os

    from . import github, workspace

    with session_scope() as s:
        # Locked, so a second click waits for the first and gets the same pull request.
        run = s.get(RemediationRun, run_id, with_for_update=True)
        if run is None:
            raise HTTPException(404, "run not found")
        if run.stage != "done":
            raise HTTPException(409, "wait for the run to finish")
        if PUBLIC_DEMO:
            raise HTTPException(403, "Pull requests are turned off on the public demo.")
        existing = (run.stats or {}).get("pull_request")
        if existing:
            return existing
        included = accepted(run)
        left_out = [rc for rc in run.root_causes
                    if rc not in included and rc.decision != "rejected" and rc.status != "merged"]
        try:
            ws = workspace.open_existing(run_id, (run.stats or {}).get("source") or {})
            result = github.open_pull_request(run, included, left_out, ws, os.getenv("GITHUB_TOKEN", ""))
        except (github.GitHubError, workspace.WorkspaceError) as exc:
            raise HTTPException(400, str(exc)) from exc
        run.stats = {**(run.stats or {}), "pull_request": result}
        return result
