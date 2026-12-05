"""Public demo limits, through the API with a database (skipped without one)."""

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
