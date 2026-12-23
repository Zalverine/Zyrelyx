"""Verification decisions, with builds and scans replaced by a small model of a page."""

from collections import Counter

import pytest

from app import agents
from app.agents import F, Render, damage
from app.db import RemediationRun, RootCause, Scan, session_scope
from app.workspace import WorkspaceError

OK = Render(text=100, images=4, controls=10, script_errors=0)


@pytest.mark.parametrize("now, word", [
    (None, "no longer loads"),
    (Render(100, 4, 10, 1), "script error"),
    (Render(100, 3, 10, 0), "1 of 4 images"),
    (Render(100, 4, 8, 0), "2 of 10 links"),
    (Render(50, 4, 10, 0), "text shrank"),
])
def test_damage_names_what_a_visitor_lost(now, word):
    assert word in damage({"/": OK}, {"/": now} if now else {})["/"]


def test_renaming_wrapping_and_adding_is_not_damage():
    assert damage({"/": OK}, {"/": OK}) == {}
    assert damage({"/": OK}, {"/": Render(140, 5, 12, 0), "/new": OK}) == {}


def _at(loc):
    return F("/", "region", "violation", "initial", "moderate", "h", ["p"], "<p>", None, {"src": loc, "src_chain": [loc]})


def test_failures_moved_by_a_patch_are_neither_fixed_nor_new():
    before = "<div>\n  <a><svg/></a> <b/>\n  <p>one</p>\n</div>\n"
    after = '<footer>\n  <a\n    aria-label="Cart"><svg/></a> <b/>\n  <p>one</p>\n</footer>\n'
    baseline = [_at("F.jsx:1:1"), _at("F.jsx:2:17"), _at("F.jsx:3:3"), _at("G.jsx:3:3")]
    moved = [_at("F.jsx:1:1"), _at("F.jsx:3:34"), _at("F.jsx:4:3"), _at("G.jsx:3:3")]
    found = agents.to_original_positions(moved, {"F.jsx": before, "G.jsx": "x"}, {"F.jsx": after})
    assert [f.data["src"] for f in found] == [f.data["src"] for f in baseline]
    per_rc, new = agents.compare(baseline, found, {1: baseline})
    assert new == [] and per_rc[1] == {"before": 4, "after": 4}


def test_code_a_patch_wrote_never_takes_an_old_position():
    found = agents.to_original_positions([_at("F.jsx:2:1")], {"F.jsx": "<a/>\n<b/>\n"}, {"F.jsx": "<a/>\n<p>new</p>\n<b/>\n"})
    assert found[0].data["src"] == "F.jsx:+2:1"


@pytest.fixture()
def page_model(monkeypatch):
    """Root cause i fixes failure "f<i>" by replacing "<i>" in the source, unless told to misbehave."""
    from sqlalchemy.exc import OperationalError

    from app.db import init_db

    try:
        init_db()
    except OperationalError:
        pytest.skip("no database")

    class Model:
        builds = 0
        behaviour: dict = {}  # root cause number -> "crash" | "useless" | "new" | "no build"
        flaky = False  # the page differs from scan to scan, with or without patches

        def finding(self, name):
            return F("/", name, "violation", "initial", "serious", "h", [name], f"<{name}>", None, {})

        def scan_build(self, ws, name, files, paths, capture_images=False):
            self.builds += 1
            text = files.get("a.jsx", self.source)
            on = {i for i in range(self.n) if f"fixed{i};" in text}
            does = Counter(self.behaviour.get(i) for i in on)
            if does["syntax error"]:
                raise WorkspaceError("build failed", f"/work/r/{name}/a.jsx: Expected corresponding JSX closing tag. (3:1)")
            if does["no build"]:
                raise WorkspaceError("build failed", "a message that names no file")
            found = [self.finding(f"f{i}") for i in range(self.n) if i not in on or self.behaviour.get(i) == "useless"]
            found += [self.finding("fresh")] * does["new"]
            render = Render(0, 0, 0, 1) if does["crash"] else OK
            if self.flaky and self.builds % 2:
                render = Render(100, 3, 10, 0)
            if does["crash"]:
                found = []  # a blank page has no failures
            return found, {}, {p: render for p in paths}

        def verify(self, n, paths=("/",), **behaviour):
            self.n, self.behaviour = n, {int(k[1:]): v for k, v in behaviour.items()}
            self.source = "".join(f"todo{i};" for i in range(n))
            with session_scope() as s:
                scan = Scan(target_url="x", origin="x", status="done")
                s.add(scan)
                s.flush()
                run = RemediationRun(scan_id=scan.id, events=[], stats={})
                run.root_causes = [RootCause(key=str(i), family="other", title=str(i), status="proposed", decision="auto",
                                             edits=[{"file": "a.jsx", "find": f"todo{i};", "replace": f"fixed{i};"}])
                                   for i in range(n)]
                s.add(run)
                s.flush()
                run_id, ids = run.id, [rc.id for rc in run.root_causes]
            baseline = [self.finding(f"f{i}") for i in range(n)]
            agents.verify(agents.Run(run_id), None, {"a.jsx": self.source}, list(paths), baseline,
                          {p: OK for p in paths}, {rc: [baseline[i]] for i, rc in enumerate(ids)})
            with session_scope() as s:
                run = s.get(RemediationRun, run_id)
                assert run.stage == "done"
                return ([rc.status for rc in run.root_causes], [(rc.verification or {}).get("reason") for rc in run.root_causes],
                        run.stats["verification"])

    m = Model()
    monkeypatch.setattr(agents, "scan_build", m.scan_build)
    return m


def test_a_crashing_patch_is_found_among_many(page_model):
    status, reasons, stats = page_model.verify(16, _11="crash")
    assert status == ["verified"] * 11 + ["rejected"] + ["verified"] * 4
    assert "script error" in reasons[11]
    assert (stats["violations_before"], stats["violations_after"]) == (16, 1)
    assert page_model.builds <= 7  # binary search, not one build per patch


def test_several_bad_patches_of_every_kind(page_model):
    status, reasons, stats = page_model.verify(8, _1="crash", _3="new", _4="useless", _6="no build")
    assert [i for i, st in enumerate(status) if st == "rejected"] == [1, 3, 4, 6]
    assert "new failures" in reasons[3] and "did not remove" in reasons[4] and "no longer builds" in reasons[6]
    # The reported count is a scan of exactly the accepted patches.
    assert (stats["violations_after"], stats["patches_rejected"]) == (4, 4)


def test_one_broken_patch_does_not_take_down_its_files_other_patches(page_model):
    status, reasons, _ = page_model.verify(5, _2="syntax error")
    assert status == ["verified", "verified", "rejected", "verified", "verified"]
    assert "closing tag" in reasons[2]


def test_all_bad_patches_leave_the_count_alone(page_model):
    status, _, stats = page_model.verify(2, _0="crash", _1="crash")
    assert status == ["rejected"] * 2 and stats["violations_after"] == stats["violations_before"] == 2


def test_running_out_of_time_verifies_nothing(page_model, monkeypatch):
    monkeypatch.setattr(agents, "VERIFY_BUDGET_S", 0)
    status, reasons, stats = page_model.verify(2)
    assert status == ["rejected"] * 2 and "could not be verified" in reasons[0]
    assert stats["violations_after"] == 2
