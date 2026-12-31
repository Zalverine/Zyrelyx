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
    # The same image changed under two root causes, as real model answers do: the link-name
    # fix also adds the image's alt, and the image-alt fix repeats it.
    "src/components/Header.jsx": [
        ("control-name", '<button className="icon-btn"><svg', '<button className="icon-btn" aria-label="Search"><svg'),
        ("control-name", '<button className="icon-btn" aria-expanded={open}',
         '<button className="icon-btn" aria-label="Menu" aria-expanded={open}'),
        ("control-name", '<a href="/cart"><img src="/img/product-1.svg" width="24" height="16" /></a>',
         '<a href="/cart" aria-label="Cart"><img src="/img/product-1.svg" width="24" height="16" alt="" /></a>'),
        ("image-alt", '<img src="/img/product-1.svg" width="24" height="16" />',
         '<img src="/img/product-1.svg" width="24" height="16" alt="" />'),
    ],
    # Harmful on purpose: "fixes" the social links but adds low-contrast text.
    "src/components/Footer.jsx": [
        ("control-name", '<p>© 2026 BrightCart.', "<p style={{ color: '#c8c8c8' }}>© 2026 BrightCart."),
    ],
}


def scripted_model(system, prompt, images=None, purpose="", check=None):
    from app.llm import LLMResult

    file = re.search(r"^File: (.+)$", prompt, re.M).group(1)
    fixes = []
    ids = {family: int(rc_id) for rc_id, family in re.findall(r"- root_cause_id (\d+) \(([\w-]+)\)", prompt)}
    for family, rc_id in ids.items():
        edits = [{"find": f, "replace": r} for fam, f, r in GOOD.get(file, []) if fam == family]
        # The product card's link gets its name from the image's new alt: the model says so.
        fixed_by = ids.get("image-alt") if file.endswith("ProductCard.jsx") and family == "control-name" else None
        fixes.append({"root_cause_id": rc_id, "explanation": "scripted", "confidence": 0.9, "fixed_by": fixed_by,
                      "needs_human": not edits and not fixed_by,
                      "question": None if edits or fixed_by else "scripted: no fix", "edits": edits})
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


def _run_loop(monkeypatch, tmp_path, paths):
    from app import agents, llm, workspace
    from app.db import Page, RemediationRun, Scan, session_scope

    monkeypatch.setattr(workspace, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "complete_json", scripted_model)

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
    return run_id


def _line(src):
    from app.workspace import SAMPLE_SITE_DIR

    name, line, _ = src.rsplit(":", 2)
    return (SAMPLE_SITE_DIR / name).read_text().splitlines()[int(line) - 1]


def test_patches_that_empty_the_page_are_not_fixes(db, monkeypatch, tmp_path):
    """Crashing the app or deleting an image also makes its failures go away."""
    from app.db import RemediationRun, RootCause, session_scope

    monkeypatch.setitem(GOOD, "src/App.jsx", [
        ("landmarks", '<div className="container">\n        <Routes>',
         '<main className="container">{notDefined.x}\n        <Routes>'),
        ("landmarks", "</Routes>\n      </div>", "</Routes>\n      </main>")])
    monkeypatch.setitem(GOOD, "src/components/ProductCard.jsx", [("image-alt", "<img src={product.image} />", "")])
    run_id = _run_loop(monkeypatch, tmp_path, ["/", "/products"])
    with session_scope() as s:
        run = s.get(RemediationRun, run_id)
        assert run.stage == "done", run.error
        causes = {(rc.family, rc.file): rc for rc in s.query(RootCause).filter_by(run_id=run_id)}
        crash = causes["landmarks", "src/App.jsx"]
        assert crash.status == "rejected" and "script error" in crash.verification["reason"]
        deleted = causes["image-alt", "src/components/ProductCard.jsx"]
        assert deleted.status == "rejected" and "images are gone" in deleted.verification["reason"]
        # The honest patches of the same run survive.
        assert causes["page-lang", "index.html"].status == "verified"
        assert run.stats["verification"]["violations_after"] < run.stats["verification"]["violations_before"]


def test_loop_verifies_good_patches_and_rejects_harmful_one(db, monkeypatch, tmp_path):
    from app.db import RemediationRun, RootCause, session_scope

    run_id = _run_loop(monkeypatch, tmp_path, ["/", "/products", "/about", "/contact"])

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
        # React Router's Link makes these <a> elements; they are traced to the line that uses it.
        made = [f for f in footer.evidence["samples"] + by_title[
            "Buttons or links with no accessible name in src/components/ProductCard.jsx"].evidence["samples"]
            if "data-a11y-src" not in f["html"].split(">")[0]]
        assert made and all("<Link" in _line(f["src"]) for f in made)
        token = next(rc for t, rc in by_title.items() if "--color-muted" in t)
        assert token.status == "verified" and token.decision == "auto"
        # Overlapping answers: both Header root causes end up fixed, one folded into the other or rebased onto it.
        h_names = by_title["Buttons or links with no accessible name in src/components/Header.jsx"]
        h_img = by_title["Images without a text alternative in src/components/Header.jsx"]
        assert h_names.status in ("verified", "partial"), (h_names.status, h_names.explanation)
        assert h_img.status in ("verified", "merged"), (h_img.status, h_img.explanation)
        # fixed_by: the product card's link-name root cause is checked under the image-alt patch.
        link = by_title["Buttons or links with no accessible name in src/components/ProductCard.jsx"]
        assert link.status == "merged" and link.verification == {"merged_into": card.id}
        assert set(link.rules) <= set(card.rules) and card.verification["after"] == 0
        stats = run.stats["verification"]
        assert stats["patches_rejected"] == 1
        assert stats["violations_after"] < stats["violations_before"]
