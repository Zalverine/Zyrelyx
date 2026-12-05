"""Crawl jobs. One Celery task scans one page and enqueues the new links it finds."""

from __future__ import annotations

import logging
import time

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.dialects.postgresql import insert

from .celery_app import celery_app
from .db import Finding, Page, Scan, session_scope, utcnow
from .safety import same_site_link

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3


@celery_app.task(name="scan_page", bind=True, max_retries=None)
def scan_page_task(self, page_id: int) -> None:
    worker = self.request.hostname or "unknown"

    with session_scope() as s:
        page = s.get(Page, page_id)
        if page is None or page.status == "done":
            return  # duplicate delivery after a worker died mid-ack; nothing to do
        scan = s.get(Scan, page.scan_id)
        if scan.status in ("done", "failed", "cancelled"):
            return
        page.status = "running"
        page.attempts += 1
        page.worker = worker
        page.started_at = utcnow()
        page.error = None
        attempts = page.attempts
        url, scan_id, depth, origin = page.url, page.scan_id, page.depth, scan.origin
        if scan.status == "queued":
            scan.status = "crawling"
            scan.started_at = scan.started_at or utcnow()
        # Remove findings from a previous, interrupted attempt so retries never double count.
        s.query(Finding).filter(Finding.page_id == page_id).delete()

    try:
        from .scanner import scan_page  # imported lazily so the API never loads Playwright

        result = scan_page(url)
    except SoftTimeLimitExceeded as exc:
        _fail_or_retry(page_id, scan_id, attempts, f"timed out: {exc}")
        return
    except Exception as exc:  # noqa: BLE001 - any page error is recorded, not raised
        log.warning("scan of %s failed: %s", url, exc)
        _fail_or_retry(page_id, scan_id, attempts, str(exc)[:500])
        return

    new_page_ids: list[int] = []
    for attempt in range(3):
        try:
            new_page_ids = _record_result(page_id, scan_id, depth, origin, result)
            break
        except OperationalError as exc:  # deadlock or lost connection: the transaction rolled back
            log.warning("recording %s failed (attempt %s): %s", url, attempt + 1, exc)
            if attempt == 2:
                _fail_or_retry(page_id, scan_id, attempts, f"could not save results: {exc}"[:500])
                return
            time.sleep(0.2 * (attempt + 1))

    for pid in new_page_ids:
        scan_page_task.delay(pid)
    _maybe_finish(scan_id)


def _record_result(page_id: int, scan_id: str, depth: int, origin: str, result) -> list[int]:
    """Save one page's results and enqueue its new links, in one transaction.

    The scan row is locked first, with FOR NO KEY UPDATE, so every worker takes its locks
    in the same order. (Inserting findings takes a KEY SHARE lock on the scan through the
    foreign key; a later plain FOR UPDATE would conflict with other workers' KEY SHARE
    locks and deadlock.)
    """
    new_page_ids: list[int] = []
    with session_scope() as s:
        scan = s.execute(select(Scan).where(Scan.id == scan_id).with_for_update(key_share=True)).scalar_one()
        page = s.get(Page, page_id)
        finished = utcnow()
        page.status = "done"
        page.title = (result.title or "")[:300]
        page.finished_at = finished
        page.duration_ms = int((finished - page.started_at).total_seconds() * 1000)
        page.violation_count = sum(1 for r in result.results if r.kind == "violation")
        page.interactions = result.interactions
        s.add_all(
            Finding(
                scan_id=scan_id,
                page_id=page_id,
                rule_id=r.rule_id,
                kind=r.kind,
                state=r.state,
                impact=r.impact,
                help=r.help,
                help_url=r.help_url,
                tags=r.tags,
                target=r.target,
                html=r.html,
                summary=r.summary,
                data=r.data,
            )
            for r in result.results
        )

        # The lock taken above also keeps concurrent workers from overshooting max_pages.
        links = []
        for href in result.links:
            link = same_site_link(result.final_url, href, origin)
            if link and link not in links:
                links.append(link)
        if links:
            existing = s.scalar(select(func.count()).select_from(Page).where(Page.scan_id == scan_id))
            room = max(scan.max_pages - existing, 0)
            for link in links[: room * 2]:  # some links already exist; insert ignores them
                if room <= 0:
                    break
                stmt = (
                    insert(Page)
                    .values(scan_id=scan_id, url=link, depth=depth + 1, queued_at=utcnow())
                    .on_conflict_do_nothing(constraint="uq_page_scan_url")
                    .returning(Page.id)
                )
                new_id = s.execute(stmt).scalar()
                if new_id is not None:
                    new_page_ids.append(new_id)
                    room -= 1
    return new_page_ids


def _fail_or_retry(page_id: int, scan_id: str, attempts: int, error: str) -> None:
    with session_scope() as s:
        page = s.get(Page, page_id)
        page.error = error
        if attempts < MAX_ATTEMPTS:
            page.status = "queued"
            page.queued_at = utcnow()
        else:
            page.status = "failed"
            page.finished_at = utcnow()
    if attempts < MAX_ATTEMPTS:
        scan_page_task.apply_async((page_id,), countdown=2 * attempts)
    else:
        _maybe_finish(scan_id)


def _maybe_finish(scan_id: str) -> None:
    with session_scope() as s:
        open_pages = s.scalar(
            select(func.count())
            .select_from(Page)
            .where(Page.scan_id == scan_id, Page.status.in_(("queued", "running")))
        )
        if open_pages == 0:
            s.execute(
                update(Scan)
                .where(Scan.id == scan_id, Scan.status.in_(("queued", "crawling")))
                .values(status="done", finished_at=utcnow())
            )


# acks_late is off here on purpose: Redis re-delivers any message left unacknowledged past the
# 40 s visibility timeout, and a remediation run takes minutes.
@celery_app.task(name="remediate", bind=True, acks_late=False, soft_time_limit=1700, time_limit=1800)
def remediate_task(self, run_id: str) -> None:
    """Runs the four-agent loop for one remediation run (queue: remediate)."""
    from .agents import run_remediation

    try:
        run_remediation(run_id)
    except Exception as exc:  # noqa: BLE001 - record any failure on the run for the dashboard
        log.exception("remediation %s failed", run_id)
        with session_scope() as s:
            from .db import RemediationRun

            run = s.get(RemediationRun, run_id)
            run.stage = "failed"
            run.error = str(exc)[:2000]
            run.finished_at = utcnow()
            run.events = [*run.events, {"t": None, "stage": "failed", "msg": str(exc)[:300]}]


STALE_RUNNING_S = 90


@celery_app.task(name="reap_stale_pages")
def reap_stale_pages() -> int:
    """Safety net behind acks_late: requeue pages whose worker vanished mid-scan.

    A page job has a hard limit of 35 s, so a page still 'running' after 90 s belongs to
    a dead worker. Requeueing is safe because the task is idempotent per attempt.
    """
    from datetime import timedelta

    cutoff = utcnow() - timedelta(seconds=STALE_RUNNING_S)
    with session_scope() as s:
        stale = s.scalars(
            select(Page).join(Scan, Scan.id == Page.scan_id)
            .where(Page.status == "running", Page.started_at < cutoff, Scan.status == "crawling")
        ).all()
        ids = []
        for page in stale:
            page.status = "queued"
            page.queued_at = utcnow()
            page.error = "worker lost; requeued by reaper"
            ids.append(page.id)
    for pid in ids:
        scan_page_task.delay(pid)
    return len(ids)
