"""Crawl jobs that must always end, whatever the page holds. Needs a database (skipped without one)."""

from datetime import timedelta

import pytest

from app import scanner, tasks
from app.db import Finding, Page, RemediationRun, Scan, session_scope, utcnow

ORIGIN = "http://site.example"


@pytest.fixture()
def db(monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.db import init_db

    try:
        init_db()
    except OperationalError:
        pytest.skip("no database")
    queued = []
    monkeypatch.setattr(tasks.scan_page_task, "apply_async", lambda args, **k: queued.append(args[0]))
    return queued


def _scan(url=ORIGIN + "/", scan_status="queued", max_pages=10, **page):
    with session_scope() as s:
        scan = Scan(target_url=url, origin=ORIGIN, max_pages=max_pages, status=scan_status)
        s.add(scan)
        s.flush()
        row = Page(scan_id=scan.id, url=url, **page)
        s.add(row)
        s.flush()
        return scan.id, row.id


def _run(page_id, monkeypatch, outcome):
    def fake(url):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(scanner, "scan_page", fake)
    tasks.scan_page_task.run(page_id)


def _result(url=ORIGIN + "/", links=(), title="t", html="<img>"):
    found = scanner.Result("image-alt", "violation", "initial", "critical", "h", None, [], ["img"], html, None,
                           {"k": html})
    return scanner.PageScan(url=url, final_url=url, title=title, links=list(links), results=[found])


def _state(scan_id):
    with session_scope() as s:
        scan = s.get(Scan, scan_id)
        return scan.status, scan.origin, [(p.url, p.status, p.error) for p in sorted(scan.pages, key=lambda p: p.id)]


def test_broken_links_and_odd_characters_do_not_wedge_the_scan(db, monkeypatch):
    scan_id, page_id = _scan()
    links = ["http://[oops", "/q?" + "x" * 9000, "/next"]
    _run(page_id, monkeypatch, _result(links=links, title="a\x00b", html="c\x00\ud800"))
    status, _, pages = _state(scan_id)
    assert [(u, st) for u, st, _ in pages] == [(ORIGIN + "/", "done"), (ORIGIN + "/next", "queued")]
    with session_scope() as s:
        assert "\x00" not in s.query(Finding).filter_by(scan_id=scan_id).one().html


def test_any_error_while_saving_ends_the_page(db, monkeypatch):
    scan_id, page_id = _scan()
    monkeypatch.setattr(tasks, "_record_result", lambda *a: 1 / 0)
    for _ in range(tasks.MAX_ATTEMPTS):
        _run(page_id, monkeypatch, _result())
    status, _, [(_, page_status, error)] = _state(scan_id)
    assert (status, page_status) == ("failed", "failed") and "could not save" in error


def test_a_page_that_kills_its_worker_is_given_up(db, monkeypatch):
    # A killed worker reports nothing: the page is still "running" with all its attempts used.
    scan_id, page_id = _scan(scan_status="crawling", status="running", attempts=tasks.MAX_ATTEMPTS)
    _run(page_id, monkeypatch, AssertionError("must not be scanned again"))
    status, _, [(_, page_status, error)] = _state(scan_id)
    assert (status, page_status) == ("failed", "failed") and "stopped the browser worker" in error


def test_a_scan_that_read_nothing_failed_and_permanent_errors_are_not_retried(db, monkeypatch):
    scan_id, page_id = _scan()
    _run(page_id, monkeypatch, scanner.PageError("the site answered with HTTP 404", retry=False))
    status, _, [(_, page_status, error)] = _state(scan_id)
    assert (status, page_status, error) == ("failed", "failed", "the site answered with HTTP 404")
    assert db == []


def test_first_page_redirect_to_www_moves_the_scan(db, monkeypatch):
    scan_id, page_id = _scan()
    _run(page_id, monkeypatch, _result("https://www.site.example/", links=["/a", "http://site.example/b"]))
    _, origin, pages = _state(scan_id)
    assert origin == "https://www.site.example"
    assert [u for u, *_ in pages] == ["https://www.site.example/", "https://www.site.example/a"]


def test_first_page_redirect_within_the_site_is_not_counted_twice(db, monkeypatch):
    scan_id, page_id = _scan()
    _run(page_id, monkeypatch, _result(ORIGIN + "/en", links=["/en", "/en/about"]))
    _, _, pages = _state(scan_id)
    assert [u for u, *_ in pages] == [ORIGIN + "/en", ORIGIN + "/en/about"]


def test_later_redirects_are_noted_and_not_counted(db, monkeypatch):
    scan_id, first = _scan()
    _run(first, monkeypatch, _result(links=["/login", "/home"]))
    login, home = db
    _run(login, monkeypatch, _result("https://accounts.other.example/"))
    _run(home, monkeypatch, _result(ORIGIN + "/"))
    status, _, pages = _state(scan_id)
    assert status == "done"
    assert "another site" in pages[1][2] and "same page" in pages[2][2]
    with session_scope() as s:
        assert s.query(Finding).filter_by(scan_id=scan_id).count() == 1


def test_reaper_requeues_lost_jobs_only(db, monkeypatch):
    old = utcnow() - timedelta(minutes=10)
    _, lost_running = _scan(scan_status="crawling", status="running", started_at=old, attempts=1)
    _, lost_queued = _scan(scan_status="crawling", queued_at=old)
    monkeypatch.setattr(tasks, "_queue_is_empty", lambda q: False)
    tasks.reap_stale_pages()
    assert lost_running in db and lost_queued not in db  # a long queue is not a lost job
    db.clear()
    monkeypatch.setattr(tasks, "_queue_is_empty", lambda q: True)
    tasks.reap_stale_pages()
    assert lost_queued in db


def test_interrupted_and_overdue_runs_end(db, monkeypatch):
    scan_id, _ = _scan(scan_status="done", status="done")
    with session_scope() as s:
        overdue = RemediationRun(scan_id=scan_id, stage="verifying", events=[],
                                 stats={"started_at": (utcnow() - timedelta(hours=2)).isoformat()})
        fresh = RemediationRun(scan_id=scan_id, stage="verifying", events=[], stats={"started_at": utcnow().isoformat()})
        waiting = RemediationRun(scan_id=scan_id, events=[], stats={})
        s.add_all([overdue, fresh, waiting])
        s.flush()
        ids = [r.id for r in (overdue, fresh, waiting)]

    def stages():
        with session_scope() as s:
            return [s.get(RemediationRun, i).stage for i in ids]

    monkeypatch.setattr(tasks, "_queue_is_empty", lambda q: False)
    again = []
    monkeypatch.setattr(tasks.remediate_task, "delay", again.append)
    tasks.reap_stale_pages()  # the laptop was off for two hours
    assert stages() == ["queued", "verifying", "queued"] and again == [ids[0]]
    with session_scope() as s:
        run = s.get(RemediationRun, ids[0])
        run.stage, run.stats = "verifying", {**run.stats, "started_at": (utcnow() - timedelta(hours=2)).isoformat()}
    tasks.reap_stale_pages()
    assert stages() == ["failed", "verifying", "queued"]
    again.clear()
    tasks.resume_interrupted_runs()  # the server restarted
    assert stages() == ["failed", "queued", "queued"] and again == [ids[1]]
    with session_scope() as s:
        s.get(RemediationRun, ids[1]).stage = "baseline"
    tasks.resume_interrupted_runs()  # and went down with the same run again
    assert stages() == ["failed", "failed", "queued"] and len(again) == 1


def test_a_killed_run_ends_at_once(db):
    from celery.signals import task_failure

    scan_id, _ = _scan(scan_status="done", status="done")
    with session_scope() as s:
        run = RemediationRun(scan_id=scan_id, stage="baseline", events=[], stats={})
        s.add(run)
        s.flush()
        run_id = run.id
    task_failure.send(sender=tasks.remediate_task, task_id="x", exception=RuntimeError("worker lost"), args=(run_id,), kwargs={})
    with session_scope() as s:
        run = s.get(RemediationRun, run_id)
        assert run.stage == "failed" and "memory" in run.error


def test_a_run_delivered_twice_runs_once(db, monkeypatch):
    from app import agents, workspace

    scan_id, _ = _scan(scan_status="done", status="done")
    with session_scope() as s:
        run = RemediationRun(scan_id=scan_id, events=[], stats={})
        s.add(run)
        s.flush()
        run_id = run.id
    ran = []

    def finish(i):
        ran.append(i)
        with session_scope() as s:
            s.get(RemediationRun, i).stage = "done"

    monkeypatch.setattr(agents, "run_remediation", finish)
    monkeypatch.setattr(workspace, "trim", lambda i: None)
    tasks.remediate_task.run(run_id)
    tasks.remediate_task.run(run_id)
    assert ran == [run_id]


def test_reaper_ends_a_run_whose_job_was_lost(db, monkeypatch):
    scan_id, _ = _scan(scan_status="done", status="done")
    with session_scope() as s:
        s.query(RemediationRun).filter(RemediationRun.stage.not_in(("done", "failed"))).update({"stage": "failed"})
        old = utcnow() - timedelta(minutes=10)
        lost, active = (RemediationRun(scan_id=scan_id, events=[], stats={}, created_at=old) for _ in range(2))
        active.stage, active.stats = "verifying", {"started_at": utcnow().isoformat()}
        s.add_all([lost, active])
        s.flush()
        lost_id, active_id = lost.id, active.id

    def stage(i):
        with session_scope() as s:
            return s.get(RemediationRun, i).stage

    monkeypatch.setattr(tasks, "_queue_is_empty", lambda q: True)
    tasks.reap_stale_pages()
    assert stage(lost_id) == "queued"  # the busy worker may be holding it
    with session_scope() as s:
        s.get(RemediationRun, active_id).stage = "done"
    tasks.reap_stale_pages()
    tasks.reap_stale_pages()
    assert stage(lost_id) == "queued"  # the worker may be about to start it
    monkeypatch.setattr(tasks, "utcnow", lambda: utcnow() + timedelta(seconds=30))
    tasks.reap_stale_pages()
    assert stage(lost_id) == "failed"


def test_scans_share_the_queue(db, monkeypatch):
    """A new scan's first page is served before the later pages of a scan that is already going."""
    sent = []
    monkeypatch.setattr(tasks.scan_page_task, "apply_async", lambda args, **k: sent.append((args[0], k["priority"])))
    _, first = _scan(max_pages=100)
    _run(first, monkeypatch, _result(links=[f"/p{i}" for i in range(99)]))
    by_place = [p for _, p in sorted(sent)]
    assert len(sent) == 99 and by_place == sorted(by_place) and by_place[0] == 1 and by_place[-1] == 5
    assert tasks.priority(0) == 0


def test_known_links_do_not_use_up_the_page_limit(db, monkeypatch):
    """A menu of links the scan already has must not hide the new links after it."""
    scan_id, first = _scan(max_pages=8)
    menu = [f"/m{i}" for i in range(5)]
    _run(first, monkeypatch, _result(links=menu))
    _run(db[0], monkeypatch, _result(ORIGIN + "/m0", links=["/", *menu, "/new1", "/new2", "/new3"]))
    urls = [u for u, *_ in _state(scan_id)[2]]
    assert len(urls) == 8 and urls[-2:] == [ORIGIN + "/new1", ORIGIN + "/new2"]


def test_slow_sites_step_back_for_others(db, monkeypatch):
    sent = []
    monkeypatch.setattr(tasks.scan_page_task, "apply_async", lambda args, **k: sent.append((args[0], k["priority"])))
    monkeypatch.setattr(scanner, "scan_page", lambda url: _result(url))
    scan_id, first = _scan(scan_status="crawling")
    with session_scope() as s:
        s.add_all(Page(scan_id=scan_id, url=f"{ORIGIN}/{i}", status="done", duration_ms=26_000) for i in range(2))
    tasks.scan_page_task.apply((first,), priority=1)
    assert sent == [(first, tasks.LAST)] and _state(scan_id)[2][0][1] == "queued"
    tasks.scan_page_task.push_request(delivery_info={"priority": tasks.LAST})  # nobody else is waiting now
    try:
        tasks.scan_page_task.run(first)
    finally:
        tasks.scan_page_task.pop_request()
    assert _state(scan_id)[0] == "done"


def test_a_hanging_site_gets_one_try_per_page(db, monkeypatch):
    scan_id, first = _scan(scan_status="crawling", started_at=utcnow())
    with session_scope() as s:
        s.add_all(Page(scan_id=scan_id, url=f"{ORIGIN}/{i}", status="failed", duration_ms=26_000) for i in range(2))
    _run(first, monkeypatch, RuntimeError("the page did not finish in time"))
    assert db == [] and _state(scan_id)[0] == "failed"
