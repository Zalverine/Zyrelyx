"""End-to-end test of the agent loop on the bundled sample site, with a scripted model.

Needs Postgres (DATABASE_URL), Node and Playwright's Chromium. Run with:
    pytest -m integration
The scripted model returns fixed edits, including one deliberately harmful patch, so the
test checks that good patches verify and the harmful one is rejected. It does not test
model quality.
"""

import re
import shutil

import pytest

pytestmark = pytest.mark.integration

GOOD = {
    "src/components/ProductCard.jsx": [
        ("image-alt", "<img src={product.image} />", "<img src={product.image} alt={product.name} />"),
    ],
    "src/App.jsx": [
        ("landmarks", '<div className="container">\n        <Routes>', '<main className="container">\n        <Routes>'),
        ("landmarks", "</Routes>\n      </div>", "</Routes>\n      </main>"),
    ],
    # Harmful on purpose: "fixes" the social links but adds low-contrast text.
    "src/components/Footer.jsx": [
        ("control-name", '<p>© 2026 BrightCart.', "<p style={{ color: '#c8c8c8' }}>© 2026 BrightCart."),
    ],
}


def scripted_model(system, prompt, images=None, purpose=""):
    from app.llm import LLMResult

    file = re.search(r"^File: (.+)$", prompt, re.M).group(1)
    fixes = []
    for rc_id, family in re.findall(r"- root_cause_id (\d+) \(([\w-]+)\)", prompt):
        edits = [{"find": f, "replace": r} for fam, f, r in GOOD.get(file, []) if fam == family]
        fixes.append({"root_cause_id": int(rc_id), "explanation": "scripted", "confidence": 0.9,
                      "needs_human": not edits, "question": None if edits else "scripted: no fix", "edits": edits})
    return LLMResult({"fixes": fixes}, "scripted", "scripted", False, 1)


@pytest.fixture()
def db():
    from sqlalchemy.exc import OperationalError

    from app.db import init_db

    try:
        init_db()
    except OperationalError:
        pytest.skip("no database")
    if not shutil.which("node"):
        pytest.skip("node not installed")


def test_loop_verifies_good_patches_and_rejects_harmful_one(db, monkeypatch, tmp_path):
    from app import agents, llm, workspace
    from app.db import Page, RemediationRun, RootCause, Scan, session_scope

    monkeypatch.setattr(workspace, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "complete_json", scripted_model)

    paths = ["/", "/products", "/about", "/contact"]
    with session_scope() as s:
        scan = Scan(target_url="http://sample-site:4173/", origin="http://sample-site:4173", status="done")
        s.add(scan)
        s.flush()
        for p in paths:
            s.add(Page(scan_id=scan.id, url=f"http://sample-site:4173{p}", status="done"))
        run = RemediationRun(scan_id=scan.id, events=[], stats={})
        s.add(run)
        s.flush()
        run_id = run.id

    agents.run_remediation(run_id)

    with session_scope() as s:
        run = s.get(RemediationRun, run_id)
        assert run.stage == "done", run.error
        by_title = {rc.title: rc for rc in s.query(RootCause).filter_by(run_id=run_id)}
        card = by_title["Images without a text alternative in src/components/ProductCard.jsx"]
        assert card.status == "verified" and card.tier == "approve"
        main = next(rc for t, rc in by_title.items() if "src/App.jsx" in t)
        assert main.status in ("verified", "partial")
        footer = next(rc for t, rc in by_title.items() if t.startswith("Buttons or links") and "Footer" in t)
        assert footer.status == "rejected", footer.verification
        token = next(rc for t, rc in by_title.items() if "--color-muted" in t)
        assert token.status == "verified" and token.decision == "auto"
        stats = run.stats["verification"]
        assert stats["patches_rejected"] == 1
        assert stats["violations_after"] < stats["violations_before"]
