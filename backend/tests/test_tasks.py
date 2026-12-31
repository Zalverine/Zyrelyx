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
    monkeypatch.setattr(tasks.scan_page_task, "delay", queued.append)
    monkeypatch.setattr(tasks.scan_page_task, "apply_async", lambda args, **k: queued.append(args[0]))
    return queued


def _scan(url=ORIGIN + "/", scan_status="queued", **page):
    with session_scope() as s:
        scan = Scan(target_url=url, origin=ORIGIN, max_pages=10, status=scan_status)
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
    tasks.reap_stale_pages()
    assert stages() == ["failed", "verifying", "queued"]
    tasks.fail_interrupted_runs()
    assert stages() == ["failed", "failed", "queued"]
