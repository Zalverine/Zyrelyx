"""Public demo limits, through the API with a database (skipped without one)."""

import uuid

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app import main
    from app.db import init_db

    try:
        init_db()
    except OperationalError:
        pytest.skip("no database")
    monkeypatch.setattr(main, "PUBLIC_DEMO", True)
    monkeypatch.setattr(main, "DEMO_REPOS", {"https://github.com/o/allowed"})
    monkeypatch.setattr(main.remediate_task, "delay", lambda *a, **k: None)
    monkeypatch.setattr(main.scan_page_task, "delay", lambda *a, **k: None)
    return TestClient(main.app)


def _done_scan():
    from app.db import Scan, session_scope

    with session_scope() as s:
        scan = Scan(target_url="http://sample-site:4173/", origin="http://sample-site:4173", status="done")
        s.add(scan)
        s.flush()
        return scan.id


def test_demo_fixes_only_the_sample_and_listed_repos(client):
    scan_id = _done_scan()
    assert client.get("/api/health").json()["public_demo"] is True
    assert client.post(f"/api/scans/{scan_id}/remediations", json={}).status_code == 201
    assert client.post(f"/api/scans/{scan_id}/remediations",
                       json={"repo_url": "https://github.com/o/allowed"}).status_code == 201
    r = client.post(f"/api/scans/{scan_id}/remediations", json={"repo_url": "https://github.com/someone/else"})
    assert r.status_code == 403 and "sample site" in r.json()["detail"]


def test_demo_limits_running_scans(client, monkeypatch):
    from app import main
    from app.db import Scan, session_scope

    with session_scope() as s:
        running = s.query(Scan).filter(Scan.status.in_(("queued", "crawling"))).count()
    monkeypatch.setattr(main, "MAX_ACTIVE_SCANS", running + 1)
    assert client.post("/api/scans", json={"url": "http://sample-site:4173/", "max_pages": 5}).status_code == 201
    r = client.post("/api/scans", json={"url": "http://sample-site:4173/", "max_pages": 5})
    assert r.status_code == 429


def _scan_of(url):
    from app.db import Scan, session_scope

    with session_scope() as s:
        scan = Scan(target_url=url, origin=url, status="done")
        s.add(scan)
        s.flush()
        return scan.id


def _finish(*run_ids):
    from app.db import RemediationRun, session_scope

    with session_scope() as s:
        for run_id in run_ids:
            s.get(RemediationRun, run_id).stage = "done"


def test_another_site_is_not_fixed_with_the_shops_code(client, monkeypatch):
    from app import main

    scan_id = _scan_of("https://example.com/")
    r = client.post(f"/api/scans/{scan_id}/remediations", json={})
    assert r.status_code == 403 and "sample site" in r.json()["detail"]
    assert client.get(f"/api/scans/{scan_id}").json()["is_sample"] is False
    monkeypatch.setattr(main, "PUBLIC_DEMO", False)
    for repo in (None, "sample"):
        r = client.post(f"/api/scans/{scan_id}/remediations", json={"repo_url": repo})
        assert r.status_code == 400 and "source code" in r.json()["detail"]
    r = client.post(f"/api/scans/{scan_id}/remediations", json={"repo_url": "https://example.com/x"})
    assert r.status_code == 400 and "github.com/owner/repo" in r.json()["detail"]


def test_demo_limits_fix_runs(client, monkeypatch):
    from app import main

    from app.db import RemediationRun, session_scope

    with session_scope() as s:
        waiting = s.query(RemediationRun).filter(RemediationRun.stage.not_in(("done", "failed"))).count()
    monkeypatch.setattr(main, "MAX_ACTIVE_RUNS", waiting + 2)
    scans = [_done_scan() for _ in range(3)]
    first, again, second = (client.post(f"/api/scans/{i}/remediations", json={}).json()["id"]
                            for i in (scans[0], scans[0], scans[1]))
    assert again == first != second  # a double click does not queue a second run
    assert client.post(f"/api/scans/{scans[2]}/remediations", json={}).status_code == 429
    _finish(first, second)
    third = client.post(f"/api/scans/{scans[0]}/remediations", json={}).json()["id"]
    assert third not in (first, second)
    _finish(third)


def test_queue_down_leaves_nothing_behind(client, monkeypatch):
    from app import main

    def down(*a):
        raise ConnectionError("redis is gone")

    before = len(client.get("/api/scans").json())
    monkeypatch.setattr(main.scan_page_task, "delay", down)
    monkeypatch.setattr(main.remediate_task, "delay", down)
    r = client.post("/api/scans", json={"url": "http://sample-site:4173/", "label": "queue-down"})
    assert r.status_code == 503 and "queue" in r.json()["detail"]
    assert before == 50 or len(client.get("/api/scans").json()) == before
    assert "queue-down" not in [s["label"] for s in client.get("/api/scans").json()]
    scan_id = _done_scan()
    assert client.post(f"/api/scans/{scan_id}/remediations", json={}).status_code == 503
    assert client.get(f"/api/scans/{scan_id}/remediations").json() == []


def test_failed_scan_says_why_and_cancel_ends_its_pages(client, monkeypatch):
    from app import main
    from app.db import Page, Scan, session_scope

    with session_scope() as s:
        failed = Scan(target_url="https://a.example/", origin="https://a.example", status="failed")
        failed.pages = [Page(url="https://a.example/", status="failed", error="the site answered with HTTP 403")]
        running = Scan(target_url="https://a.example/", origin="https://a.example", status="crawling")
        running.pages = [Page(url="https://a.example/"), Page(url="https://a.example/b", status="done")]
        s.add_all([failed, running])
        s.flush()
        ids = failed.id, running.id
    assert client.get(f"/api/scans/{ids[0]}").json()["error"] == "the site answered with HTTP 403"
    monkeypatch.setattr(main, "PUBLIC_DEMO", False)
    assert client.post(f"/api/scans/{ids[1]}/cancel").json()["finished_at"]
    pages = client.get(f"/api/scans/{ids[1]}").json()["pages"]
    assert [p["status"] for p in pages] == ["cancelled", "done"]


def test_health_reports_the_ai_state(client, monkeypatch):
    from app import llm

    monkeypatch.setattr(llm, "_PROVIDERS", [])
    assert client.get("/api/health").json()["ai"] == {"state": "no_key", "providers": []}


def test_visitors_cannot_change_each_others_work(client, monkeypatch):
    from app import main
    from app.db import RemediationRun, RootCause, session_scope

    me, other = {"X-Visitor": "a" * 32}, {"X-Visitor": "b" * 32}
    monkeypatch.setattr(main, "MAX_ACTIVE_SCANS", 0)
    scan_id = client.post("/api/scans", json={"url": "http://sample-site:4173/"}, headers=me).json()["id"]
    for stranger in (other, {}):
        assert client.get(f"/api/scans/{scan_id}", headers=stranger).json()["can_change"] is False
        assert client.post(f"/api/scans/{scan_id}/cancel", headers=stranger).status_code == 403
    assert client.get(f"/api/scans/{scan_id}", headers=me).json()["can_change"] is True
    assert client.post(f"/api/scans/{scan_id}/cancel", headers=me).json()["status"] == "cancelled"

    # Whoever starts a fix run decides on its patches, also on someone else's scan.
    run_id = client.post(f"/api/scans/{_done_scan()}/remediations", json={}, headers=me).json()["id"]
    with session_scope() as s:
        rc = RootCause(run_id=run_id, key="k", family="other", title="t", tier="approve", status="verified")
        s.add(rc)
        s.get(RemediationRun, run_id).stage = "done"
        s.flush()
        rc_id = rc.id
    decide = f"/api/root-causes/{rc_id}/decision"
    assert client.post(decide, json={"decision": "approved"}, headers=other).status_code == 403
    assert client.post(decide, json={"decision": "approved"}, headers=me).json()["decision"] == "approved"
    assert client.get(f"/api/remediations/{run_id}", headers=other).json()["can_change"] is False

    monkeypatch.setattr(main, "PUBLIC_DEMO", False)  # your own installation has no such limit
    assert client.post(decide, json={"decision": "reset"}).status_code == 200


def test_one_pull_request_per_run_and_no_decisions_after_it(client, monkeypatch):
    import threading
    import time

    from app import github, main, workspace
    from app.db import RemediationRun, RootCause, session_scope

    monkeypatch.setattr(main, "PUBLIC_DEMO", False)
    scan_id = _done_scan()
    with session_scope() as s:
        run = RemediationRun(scan_id=scan_id, stage="done", stats={})
        s.add(run)
        s.flush()
        rc = RootCause(run_id=run.id, key="k", family="f", title="t", tier="safe", status="verified", decision="auto")
        s.add(rc)
        s.flush()
        run_id, decide = run.id, f"/api/root-causes/{rc.id}/decision"
    assert client.post(decide, json={"decision": "rejected"}).json()["decision"] == "rejected"
    assert client.post(decide, json={"decision": "reset"}).json()["decision"] == "auto"  # safe again, not undecided

    opened = []

    def slow_open(*_):
        opened.append(1)
        time.sleep(0.3)
        return {"number": len(opened), "url": "u", "commits": []}

    monkeypatch.setattr(github, "open_pull_request", slow_open)
    monkeypatch.setattr(workspace, "open_existing", lambda *_: None)
    got = []
    clicks = [threading.Thread(target=lambda: got.append(client.post(f"/api/remediations/{run_id}/pull-request").json()))
              for _ in range(3)]
    [c.start() for c in clicks]
    [c.join() for c in clicks]
    assert opened == [1] and [g["number"] for g in got] == [1, 1, 1]
    assert client.post(decide, json={"decision": "rejected"}).status_code == 409


def test_one_visitor_cannot_take_every_place(client, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "MAX_ACTIVE_SCANS", 0)
    monkeypatch.setattr(main, "MAX_ACTIVE_RUNS", 0)
    me, other = {"X-Visitor": uuid.uuid4().hex}, {"X-Visitor": uuid.uuid4().hex}

    def scan(who):
        return client.post("/api/scans", json={"url": "http://sample-site:4173/"}, headers=who)

    mine = [scan(me) for _ in range(3)]
    assert [r.status_code for r in mine] == [201, 201, 429] and scan(other).status_code == 201
    client.post(f"/api/scans/{mine[0].json()['id']}/cancel", headers=me)
    assert scan(me).status_code == 201

    def fix(who):
        return client.post(f"/api/scans/{_done_scan()}/remediations", json={}, headers=who)

    first = fix(me).json()["id"]
    assert fix(me).status_code == 429
    theirs = fix(other).json()["id"]
    assert client.get(f"/api/remediations/{theirs}").json()["ahead"] >= 1
    _finish(first)
    listed = {s["id"]: s["fixed"] for s in client.get("/api/scans").json()}
    assert sum(listed.values()) >= 1
    mine_again = fix(me)
    assert mine_again.status_code == 201
    _finish(theirs, mine_again.json()["id"])


def test_worker_ping_is_shared(client, monkeypatch):
    from types import SimpleNamespace

    from app import main

    pings = []
    monkeypatch.setattr(main.celery_app.control, "inspect", lambda timeout: SimpleNamespace(
        active=lambda: pings.append(1) or {"worker@1": [{}]}))
    monkeypatch.setitem(main._workers, "until", 0.0)
    assert [client.get("/api/workers").json() for _ in range(3)] == [[{"name": "worker@1", "active": 1}]] * 3
    assert len(pings) == 1


def _clear():
    from app.db import RemediationRun, Scan, session_scope

    with session_scope() as s:
        for scan in s.query(Scan).filter(Scan.status.in_(("queued", "crawling"))):
            scan.status = "cancelled"
        for run in s.query(RemediationRun).filter(RemediationRun.stage.not_in(("done", "failed"))):
            run.stage = "failed"


def test_changing_the_visitor_id_does_not_get_around_the_limits(client, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "MAX_ACTIVE_SCANS", 20)
    monkeypatch.setattr(main, "MAX_ACTIVE_RUNS", 5)
    _clear()
    ids = iter(range(1000))

    def scan(address):
        headers = {"X-Visitor": f"{next(ids):032d}", **({"X-Real-IP": address} if address else {})}
        return client.post("/api/scans", json={"url": "http://sample-site:4173/"}, headers=headers)

    assert [scan("8.8.8.8").status_code for _ in range(8)] == [201] * 6 + [429] * 2
    assert "your network" in scan("::ffff:8.8.8.8").json()["detail"]
    assert scan("8.8.4.4").status_code == 201  # a judge somewhere else still gets in
    # All addresses of one IPv6 customer count together.
    assert [scan(f"2606:4700:4700::{i}").status_code for i in range(1, 8)] == [201] * 6 + [429]
    # Unknown visitors are not one crowd: a proxy that hides addresses must not lock everyone out.
    _clear()
    for address in (None, "172.18.0.1", "127.0.0.1", "nonsense"):
        assert [scan(address).status_code for _ in range(4)] == [201] * 4

    def run(address):
        return client.post(f"/api/scans/{_done_scan()}/remediations", json={},
                           headers={"X-Visitor": f"{next(ids):032d}", "X-Real-IP": address}).status_code

    assert [run("8.8.8.8") for _ in range(3)] == [201, 201, 429] and run("8.8.4.4") == 201
    _clear()
    assert scan("8.8.8.8").status_code == 201 and run("8.8.8.8") == 201  # finished work no longer counts
    monkeypatch.setattr(main, "PUBLIC_DEMO", False)  # your own installation has no such limit
    assert [scan("8.8.8.8").status_code for _ in range(8)] == [201] * 8
    _clear()


def test_addresses_are_not_stored_readably(client):
    import hashlib

    from app import main
    from app.db import Owner, session_scope

    scan_id = client.post("/api/scans", json={"url": "http://sample-site:4173/"},
                          headers={"X-Real-IP": "9.9.9.9"}).json()["id"]
    with session_scope() as s:
        stored = s.get(Owner, main.NETWORK + scan_id).visitor
    assert stored not in ("9.9.9.9", hashlib.sha256(b"9.9.9.9").hexdigest(), hashlib.sha256(b"9.9.9.9/32").hexdigest())
    # A network row never makes anybody the owner.
    assert client.get(f"/api/scans/{scan_id}").json()["can_change"] is False
    _clear()
