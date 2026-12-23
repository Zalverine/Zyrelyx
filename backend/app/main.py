"""HTTP API for starting scans and reading results."""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from .celery_app import celery_app
from .config import CORS_ORIGINS, DEMO_REPOS, MAX_ACTIVE_SCANS, MAX_PAGES_LIMIT, PUBLIC_DEMO
from fastapi.responses import PlainTextResponse

from .db import Finding, Page, RemediationRun, RootCause, Scan, init_db, session_scope
from .safety import UnsafeURL, check_url, origin_of
from .tasks import remediate_task, scan_page_task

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
    url: str
    repo_url: str | None = None
    max_pages: int = Field(default=50, ge=1)
    label: str | None = None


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
    return {"ok": True, "public_demo": PUBLIC_DEMO, "max_pages": MAX_PAGES_LIMIT}


@app.post("/api/scans", status_code=201)
def create_scan(body: ScanIn) -> dict:
    try:
        url = check_url(body.url)
    except UnsafeURL as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    with session_scope() as s:
        if MAX_ACTIVE_SCANS:
            active = s.scalar(select(func.count()).select_from(Scan).where(Scan.status.in_(("queued", "crawling"))))
            if active >= MAX_ACTIVE_SCANS:
                raise HTTPException(429, f"{active} scans are already running on this demo. Try again in a minute.")
        scan = Scan(
            target_url=url,
            origin=origin_of(url),
            repo_url=body.repo_url,
            max_pages=min(body.max_pages, MAX_PAGES_LIMIT),
            label=body.label,
        )
        s.add(scan)
        s.flush()
        page = Page(scan_id=scan.id, url=url, depth=0)
        s.add(page)
        s.flush()
        page_id, summary = page.id, _scan_summary(scan)
    scan_page_task.delay(page_id)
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
        out = []
        for scan in scans:
            item = _scan_summary(scan)
            counts = Counter(p.status for p in scan.pages)
            item["pages"] = dict(counts)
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
def get_scan(scan_id: str) -> dict:
    with session_scope() as s:
        scan = s.get(Scan, scan_id)
        if scan is None:
            raise HTTPException(404, "scan not found")
        pages = s.scalars(select(Page).where(Page.scan_id == scan_id).order_by(Page.id)).all()
        findings = s.scalars(select(Finding).where(Finding.scan_id == scan_id)).all()
        by_kind = Counter(f.kind for f in findings)
        by_impact = Counter(f.impact for f in findings if f.kind == "violation")
        interaction_only = sum(1 for f in findings if f.state == "interaction")
        return {
            **_scan_summary(scan),
            "metrics": _metrics(scan, pages),
            "findings": {
                "violations": by_kind.get("violation", 0),
                "needs_review": by_kind.get("review", 0),
                "interaction_only": interaction_only,
                "by_impact": dict(by_impact),
                "rules": len({f.rule_id for f in findings if f.kind == "violation"}),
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
    """Findings grouped by rule. Root-cause grouping (step 2) builds on this."""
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
def cancel_scan(scan_id: str) -> dict:
    with session_scope() as s:
        scan = s.get(Scan, scan_id)
        if scan is None:
            raise HTTPException(404, "scan not found")
        if scan.status in ("queued", "crawling"):
            scan.status = "cancelled"
        return _scan_summary(scan)


@app.get("/api/workers")
def workers() -> list[dict]:
    """Live Celery workers, from a broadcast ping (1 second timeout)."""
    try:
        replies = celery_app.control.inspect(timeout=1.0).active() or {}
    except Exception:  # noqa: BLE001 - broker down shows as no workers
        return []
    return [{"name": name, "active": len(tasks)} for name, tasks in sorted(replies.items())]


# ---------------------------------------------------------------- remediation


class RemediationIn(BaseModel):
    repo_url: str | None = None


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
def start_remediation(scan_id: str, body: RemediationIn) -> dict:
    from . import workspace

    with session_scope() as s:
        scan = s.get(Scan, scan_id)
        if scan is None:
            raise HTTPException(404, "scan not found")
        if scan.status != "done":
            raise HTTPException(409, "wait for the scan to finish")
        repo_url = body.repo_url or scan.repo_url
        if PUBLIC_DEMO and not workspace.is_sample(repo_url) and repo_url.strip() not in DEMO_REPOS:
            raise HTTPException(403, "This public demo fixes only the bundled sample site, because building a "
                                     "repository runs its code. Run A11yPilot yourself to fix your own repository.")
        run = RemediationRun(scan_id=scan_id, repo_url=repo_url, events=[], stats={})
        s.add(run)
        s.flush()
        out = _run_out(run, with_causes=False)
    remediate_task.delay(out["id"])
    return out


@app.get("/api/scans/{scan_id}/remediations")
def list_remediations(scan_id: str) -> list[dict]:
    with session_scope() as s:
        runs = s.scalars(
            select(RemediationRun).where(RemediationRun.scan_id == scan_id).order_by(RemediationRun.created_at.desc())
        ).all()
        return [_run_out(r, with_causes=False) for r in runs]


@app.get("/api/remediations/{run_id}")
def get_remediation(run_id: str) -> dict:
    with session_scope() as s:
        run = s.get(RemediationRun, run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        return _run_out(run)


class DecisionIn(BaseModel):
    decision: str = Field(pattern="^(approved|rejected|reset)$")


@app.post("/api/root-causes/{rc_id}/decision")
def decide(rc_id: int, body: DecisionIn) -> dict:
    with session_scope() as s:
        rc = s.get(RootCause, rc_id)
        if rc is None:
            raise HTTPException(404, "root cause not found")
        if body.decision == "approved" and rc.status not in ("verified", "partial"):
            raise HTTPException(409, "only verified patches can be approved")
        rc.decision = None if body.decision == "reset" else body.decision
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
        body = "".join(unified(f, sources[f], patched[f]) for f in sorted(patched))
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
        run = s.get(RemediationRun, run_id)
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
