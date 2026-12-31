"""Crawl jobs. One Celery task scans one page and enqueues the new links it finds."""

from __future__ import annotations

import logging
import time
from bisect import bisect

from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import task_failure, worker_ready
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import aliased
from sqlalchemy.dialects.postgresql import insert

from .celery_app import PRIORITIES, celery_app
from .db import Finding, Page, RemediationRun, Scan, session_scope, utcnow
from .safety import normalise, origin_of, same_site, same_site_link

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
LAST = PRIORITIES[-1]  # queue priority served when nothing else waits
SLOW_PAGE_MS = 10_000
RUN_LIMIT_S = 1800  # hard limit of one remediation run


def _clean(value):
    """Page content as Postgres can store it: no NUL characters, no unpaired surrogates."""
    if isinstance(value, str):
        return value.replace("\x00", "\ufffd").encode("utf-8", "replace").decode()
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


@celery_app.task(name="scan_page", bind=True, max_retries=None)
def scan_page_task(self, page_id: int) -> None:
    worker = self.request.hostname or "unknown"

    with session_scope() as s:
        page = s.get(Page, page_id)
        if page is None or page.status == "done":
            return  # duplicate delivery after a worker died mid-ack; nothing to do
        scan = s.get(Scan, page.scan_id)
        if page.status == "failed" or scan.status in ("done", "failed", "cancelled"):
            return
        if page.attempts >= MAX_ATTEMPTS:
            # Earlier attempts killed their worker (time limit or memory) before they could
            # report back. Without this the page would be handed out for ever.
            page.status = "failed"
            page.error = page.error or "the page stopped the browser worker each time it was tried"
            page.finished_at = utcnow()
            given_up = page.scan_id
        else:
            given_up = None
        # A site whose pages hang would hold every worker, so it waits until nobody else needs one.
        first_in_line = (self.request.delivery_info or {}).get("priority", LAST) < LAST
        step_back = given_up is None and first_in_line and _is_slow(s, scan.id)
    if given_up:
        _maybe_finish(given_up)
        return
    if step_back:
        scan_page_task.apply_async((page_id,), priority=LAST)
        return

    with session_scope() as s:
        page = s.get(Page, page_id)
        scan = s.get(Scan, page.scan_id)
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
    except SoftTimeLimitExceeded:
        _fail_or_retry(page_id, scan_id, attempts, "the page did not finish in time")
        return
    except Exception as exc:  # noqa: BLE001 - any page error is recorded, not raised
        log.warning("scan of %s failed: %s", url, exc)
        # A missing page or a file download will be the same next time; don't ask again.
        _fail_or_retry(page_id, scan_id, attempts if getattr(exc, "retry", True) else MAX_ATTEMPTS, str(exc)[:500])
        return

    new_page_ids: list[int] = []
    for attempt in range(3):
        try:
            new_page_ids = _record_result(page_id, scan_id, depth, origin, result)
            break
        except OperationalError as exc:  # deadlock or lost connection: the transaction rolled back
            log.warning("recording %s failed (attempt %s): %s", url, attempt + 1, exc)
            if attempt == 2:
                _fail_or_retry(page_id, scan_id, attempts, f"could not save results: {type(exc).__name__}")
                return
            time.sleep(0.2 * (attempt + 1))
        except Exception as exc:  # noqa: BLE001 - a page whose results can't be stored must still end
            log.exception("recording %s failed", url)
            _fail_or_retry(page_id, scan_id, attempts, f"could not save results: {type(exc).__name__}")
            return

    enqueue_pages(new_page_ids)
    _maybe_finish(scan_id)


def priority(place: int) -> int:
    """Queue priority of the page at this place (0 = first) in its own scan; 0 is served first.

    Everybody's first pages come before anybody's later ones, so each scan shows results at once.
    The steps after that are wide on purpose: scans in the same step finish in the order they
    started, where strict turn-taking would make all of them finish last.
    """
    return bisect((1, 5, 25, 50, 75, 100, 150, 200, 250), place)


def _is_slow(s, scan_id: str) -> bool:
    """Whether two pages of this scan already took very long, loaded or not."""
    return s.scalar(select(func.count()).select_from(Page)
                    .where(Page.scan_id == scan_id, Page.duration_ms > SLOW_PAGE_MS)) >= 2


def enqueue_pages(page_ids: list[int]) -> None:
    if not page_ids:
        return
    earlier = aliased(Page)
    place = (select(func.count()).select_from(earlier)
             .where(earlier.scan_id == Page.scan_id, earlier.id < Page.id).scalar_subquery())
    with session_scope() as s:
        jobs = s.execute(select(Page.id, place).where(Page.id.in_(page_ids)).order_by(Page.id)).all()
    for page_id, n in jobs:
        scan_page_task.apply_async((page_id,), priority=priority(n))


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
        if page.status == "done":
            return []  # another worker finished a re-delivered copy of this job first
        finished = utcnow()
        page.status = "done"
        page.title = _clean(result.title or "")[:300]
        page.finished_at = finished
        page.duration_ms = int((finished - page.started_at).total_seconds() * 1000)
        origin, elsewhere = _follow_redirect(s, scan, page, depth, origin, result.final_url)
        if elsewhere:
            page.error = elsewhere
            return []
        page.violation_count = sum(1 for r in result.results if r.kind == "violation")
        page.interactions = _clean(result.interactions)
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
                target=_clean(r.target),
                html=_clean(r.html),
                summary=_clean(r.summary),
                data=_clean(r.data),
            )
            for r in result.results
        )

        # The lock taken above also keeps concurrent workers from overshooting max_pages.
        links = []
        for href in result.links if scan.status != "cancelled" else ():
            link = same_site_link(result.final_url, href, origin)
            if link and link not in links:
                links.append(link)
        if links:
            known = set(s.scalars(select(Page.url).where(Page.scan_id == scan_id)))
            room = max(scan.max_pages - len(known), 0)
            for link in [x for x in links if x not in known][:room]:
                stmt = (
                    insert(Page)
                    .values(scan_id=scan_id, url=link, depth=depth + 1, queued_at=utcnow())
                    .on_conflict_do_nothing(constraint="uq_page_scan_url")
                    .returning(Page.id)
                )
                new_id = s.execute(stmt).scalar()
                if new_id is not None:
                    new_page_ids.append(new_id)
    return new_page_ids


def _follow_redirect(s, scan: Scan, page: Page, depth: int, origin: str, final_url: str) -> tuple[str, str | None]:
    """Decide what a redirected page counts as. Returns (origin to crawl, why it is not counted).

    The first page may move the scan: someone who types http://example.com means the site at
    https://www.example.com. Any other page that lands on a different site, or on a page the scan
    already has, is noted and not counted, so its failures are neither misattributed nor doubled.
    """
    final = normalise(final_url)
    if final == page.url or len(final) > 2000:
        return origin, None
    landed = origin_of(final)
    if depth == 0:
        # Also within one site ("/" to "/en"): under its old address the page would be counted twice.
        if landed == origin or same_site(landed, origin):
            scan.origin = origin = landed
            page.url = final
        return origin, None  # the page the person asked for is always counted
    if landed != origin:
        return origin, f"not counted: redirects to another site, {landed}"[:500]
    twin = s.scalar(select(Page.id).where(Page.scan_id == scan.id, Page.url == final, Page.id != page.id))
    if twin is not None:
        return origin, f"not counted: same page as {final}"[:500]
    return origin, None


def _fail_or_retry(page_id: int, scan_id: str, attempts: int, error: str) -> None:
    with session_scope() as s:
        page = s.get(Page, page_id)
        page.error = error
        page.duration_ms = int((utcnow() - page.started_at).total_seconds() * 1000)
        s.flush()
        # Trying again rarely helps on a site that hangs, and costs the whole time limit each time.
        retry = attempts < MAX_ATTEMPTS and not _is_slow(s, scan_id)
        if retry:
            page.status = "queued"
            page.queued_at = utcnow()
        else:
            page.status = "failed"
            page.finished_at = utcnow()
    if retry:
        scan_page_task.apply_async((page_id,), priority=LAST, countdown=2 * attempts)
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
            # A scan that could not read a single page has no result: "0 violations" would be a lie.
            read = s.scalar(select(func.count()).select_from(Page).where(Page.scan_id == scan_id, Page.status == "done"))
            s.execute(
                update(Scan)
                .where(Scan.id == scan_id, Scan.status.in_(("queued", "crawling")))
                .values(status="done" if read else "failed", finished_at=utcnow())
            )


# acks_late is off here on purpose: Redis re-delivers any message left unacknowledged past the
# 40 s visibility timeout, and a remediation run takes minutes.
@celery_app.task(name="remediate", bind=True, acks_late=False, soft_time_limit=1700, time_limit=RUN_LIMIT_S)
def remediate_task(self, run_id: str) -> None:
    """Runs the four-agent loop for one remediation run (queue: remediate)."""
    from . import workspace
    from .agents import run_remediation

    with session_scope() as s:
        # A run that waited behind another one was delivered more than once (Redis repeats a job
        # that a busy worker holds for longer than the visibility timeout). Run it once.
        run = s.get(RemediationRun, run_id, with_for_update=True)
        if run is None or run.stage != "queued":
            return
        run.stage = "preparing"
    try:
        run_remediation(run_id)
    except SoftTimeLimitExceeded:
        log.warning("remediation %s ran out of time", run_id)
        _fail_run(run_id, "The run took longer than its time limit and was stopped.")
    except Exception as exc:  # noqa: BLE001 - record any failure on the run for the dashboard
        log.exception("remediation %s failed", run_id)
        _fail_run(run_id, str(exc) or type(exc).__name__)
    finally:
        workspace.trim(run_id)


def _fail_run(run_id: str, why: str, only_waiting: bool = False) -> None:
    with session_scope() as s:
        run = s.get(RemediationRun, run_id, with_for_update=True)
        if run is None or run.stage in ("done", "failed") or (only_waiting and run.stage != "queued"):
            return
        run.stage = "failed"
        run.error = _clean(why)[:2000]
        run.finished_at = utcnow()
        run.events = [*run.events, {"t": None, "stage": "failed", "msg": _clean(why)[:300]}]


def _restart_run(run_id: str) -> bool:
    """Queue an interrupted run again, once: a run that brings its worker down must not loop."""
    with session_scope() as s:
        run = s.get(RemediationRun, run_id, with_for_update=True)
        if run is None or run.stage in ("queued", "done", "failed"):
            return False
        if (run.stats or {}).get("restarted"):
            return False
        run.stage = "queued"
        run.stats = {"restarted": True}
        run.events = [{"t": 0.0, "stage": "queued", "msg": "The server restarted during this run, so it starts again"}]
    remediate_task.delay(run_id)
    return True


def resume_interrupted_runs() -> int:
    """Called when the remediation worker starts. It is the only one and runs one task at a time,
    so a run that already left the queue belonged to a process that is gone."""
    with session_scope() as s:
        ids = list(s.scalars(select(RemediationRun.id).where(RemediationRun.stage.not_in(("queued", "done", "failed")))))
    for run_id in ids:
        if not _restart_run(run_id):
            _fail_run(run_id, "The fix worker restarted twice during this run. Start it again.")
    return len(ids)


@task_failure.connect(sender=remediate_task)
def _on_run_killed(args=None, **_) -> None:
    """The run's process was killed (out of memory, or the hard time limit) and could not say so itself."""
    if args:
        _fail_run(args[0], "The fix worker ran out of memory or time during this run and was stopped.")


@worker_ready.connect
def _on_worker_ready(sender=None, **_) -> None:
    if str(getattr(sender, "hostname", "")).startswith("remediator@"):
        n = resume_interrupted_runs()
        if n:
            log.warning("%s fix runs were interrupted by a restart", n)


STALE_RUNNING_S = 90
STALE_QUEUED_S = 120


def _queue_is_empty(queue: str) -> bool:
    """Whether the broker holds no waiting job on this queue, at any priority."""
    with celery_app.connection_for_read() as conn:
        channel = conn.default_channel
        return not any(channel.client.llen(channel._q_for_pri(queue, p)) for p in PRIORITIES)


@celery_app.task(name="reap_stale_pages")
def reap_stale_pages() -> int:
    """Safety net behind acks_late: requeue pages whose job was lost, and end what cannot end itself.

    - 'running' for 90 s: a page job has a hard limit of 35 s, so its worker is dead.
    - 'queued' for 2 minutes while the broker's queue is empty: the worker died after saving the
      page and before enqueueing its job (or the broker lost it).
    - remediation runs past their time limit: the worker was killed. They start again, once.
    - remediation runs that wait although nothing is running and nothing is queued.
    Requeueing is safe because the task is idempotent per attempt, and scan_page gives a page up
    after MAX_ATTEMPTS.
    """
    from datetime import timedelta

    now = utcnow()
    lost = (Page.status == "running") & (Page.started_at < now - timedelta(seconds=STALE_RUNNING_S))
    if _queue_is_empty("pages"):
        lost |= (Page.status == "queued") & (Page.queued_at < now - timedelta(seconds=STALE_QUEUED_S))
    with session_scope() as s:
        stale = s.scalars(
            select(Page).join(Scan, Scan.id == Page.scan_id)
            .where(lost, Scan.status.in_(("queued", "crawling"))).with_for_update(of=Page, skip_locked=True)
        ).all()
        ids = []
        for page in stale:
            if page.status == "running":
                page.error = "the page stopped the browser worker" if page.attempts >= MAX_ATTEMPTS else \
                    "worker lost; requeued by reaper"
            page.status = "queued"
            page.queued_at = now
            ids.append(page.id)
        limit = (now - timedelta(seconds=RUN_LIMIT_S + 60)).isoformat()
        overdue = [
            run.id for run in s.scalars(select(RemediationRun).where(
                RemediationRun.stage.not_in(("queued", "done", "failed"))))
            if (run.stats or {}).get("started_at", limit) < limit
        ]
        # Waiting for two minutes with an idle fix worker and an empty queue: the job itself is gone.
        # (While a run is going, the worker holds the next job itself, so the queue looks empty.)
        busy = s.scalar(select(func.count()).select_from(RemediationRun).where(
            RemediationRun.stage.not_in(("queued", "done", "failed"))))
        # It looks the same in the moment between the worker taking a job and starting it, so a run is
        # lost only when it is still there on a later look.
        lost_runs = []
        for run in [] if busy or not _queue_is_empty("remediate") else s.scalars(
                select(RemediationRun).where(RemediationRun.stage == "queued",
                                             RemediationRun.created_at < now - timedelta(seconds=STALE_QUEUED_S))):
            seen = (run.stats or {}).get("missing_since")
            if not seen:
                run.stats = {**(run.stats or {}), "missing_since": now.isoformat()}
            elif seen < (now - timedelta(seconds=20)).isoformat():
                lost_runs.append(run.id)
    enqueue_pages(ids)
    for run_id in overdue:  # after a long outage this can come before the fix worker's own check
        if not _restart_run(run_id):
            _fail_run(run_id, "The fix worker stopped twice during this run. Start it again.")
    for run_id in lost_runs:
        _fail_run(run_id, "The job queue lost this run before it started. Start it again.",
                  only_waiting=True)
    return len(ids)
