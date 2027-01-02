"""Fast unit tests: no browser, no database."""

import pytest

from app import colors
from app.agents import F, apply_edits, cluster, compare, fingerprint


def test_adjust_to_contrast_meets_target_and_keeps_hue():
    muted = colors.parse_color("#a3a3a3")
    white = colors.parse_color("#ffffff")
    new = colors.adjust_to_contrast(muted, [(white, 4.5)])
    assert colors.contrast(new, white) >= 4.5
    assert new[0] == new[1] == new[2]  # grey stays grey


def test_adjust_to_contrast_refuses_conflicting_directions():
    mid = colors.parse_color("#777777")
    assert colors.adjust_to_contrast(mid, [((255, 255, 255), 7), ((0, 0, 0), 7)]) is None


def test_apply_edits_requires_exactly_one_match():
    assert apply_edits("a b c", [{"file": "x", "find": "b", "replace": "B"}]) == "a B c"
    with pytest.raises(ValueError):
        apply_edits("a b b", [{"file": "x", "find": "b", "replace": "B"}])
    with pytest.raises(ValueError):
        apply_edits("a b c", [{"file": "x", "find": "z", "replace": "Z"}])


def _f(page="/", rule="color-contrast", src=None, **data):
    return F(page, rule, "violation", "initial", "serious", "help", ["p"], "<p class='muted'>x</p>", None,
             {"src": src, **data})


def test_contrast_findings_group_by_design_token():
    sources = {"src/styles.css": ":root { --muted: #a3a3a3; --bg: #ffffff; }"}
    fs = [
        _f("/", src="src/A.jsx:1:1", fgColor="#a3a3a3", bgColor="#ffffff", expectedContrastRatio="4.5:1"),
        _f("/b", src="src/B.jsx:9:3", fgColor="#a3a3a3", bgColor="#ffffff", expectedContrastRatio="4.5:1"),
    ]
    [c] = cluster(fs, sources)
    assert c.strategy == "token-contrast" and c.meta["token"] == "--muted" and len(c.findings) == 2


def test_white_and_tailwind_variables_are_not_design_tokens_to_change():
    sources = {"src/a.css": ":root { --surface: #ffffff; } * { --tw-ring-color: #6366f1; }"}
    [c] = cluster([_f(src="src/A.jsx:1:1", fgColor="#6366f1", bgColor="#ffffff")], sources)
    assert c.strategy == "model" and c.file == "src/A.jsx"


def test_other_findings_group_by_source_file():
    fs = [_f("/", "image-alt", "src/Card.jsx:9:9"), _f("/x", "image-alt", "src/Card.jsx:9:9"),
          _f("/", "image-alt", "src/Hero.jsx:3:1")]
    keys = sorted(c.key for c in cluster(fs, {}))
    assert keys == ["image-alt:src/Card.jsx", "image-alt:src/Hero.jsx"]


def test_fingerprint_ignores_position():
    a = F("/", "image-alt", "violation", "initial", None, "", ["ul > li:nth-child(2) > img"], '<img src="/a.png" class="b a">', None, {})
    b = F("/", "image-alt", "violation", "initial", None, "", ["ul > li:nth-child(5) > img"], '<img class="a b" src="/a.png">', None, {})
    assert fingerprint(a) == fingerprint(b)


def test_compare_counts_repeats_and_new_failures():
    base = [_f("/", "image-alt", "src/Card.jsx:9:9")] * 3
    after = [_f("/", "image-alt", "src/Card.jsx:9:9"), _f("/", "label", "src/Form.jsx:2:2")]
    per_rc, new = compare(base, after, {1: base})
    assert per_rc[1] == {"before": 3, "after": 1}
    assert [f.rule for f in new] == ["label"]


# ---- patches that touch the same element under two root causes

from collections import defaultdict  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import httpx  # noqa: E402

from app import llm  # noqa: E402
from app.agents import apply_root_cause, overlay, style_notes, undefined_classes  # noqa: E402

HEADER = '<a href="/cart"><img src="/i.svg" /></a>\n<button><svg /></button>\n'
LINK = '<a href="/cart"><img src="/i.svg" /></a>'
IMG = '<img src="/i.svg" />'


def _apply(rc_id, edits, working, applied, src):
    after, own, covered, bases = apply_root_cause(edits, working, applied, src)
    working.update(after)
    applied["H.jsx"] += [(rc_id, e) for e in own]
    return own, covered, bases


def _e(find, replace):
    return {"file": "H.jsx", "find": find, "replace": replace}


def test_same_change_made_twice_counts_as_covered():
    src, working, applied = {"H.jsx": HEADER}, {}, defaultdict(list)
    _apply(1, [_e(LINK, '<a href="/cart" aria-label="Cart"><img src="/i.svg" alt="" /></a>')], working, applied, src)
    own, covered, _ = _apply(2, [_e(IMG, '<img src="/i.svg" alt="" />')], working, applied, src)
    assert own == [] and covered == [1]


def test_edit_around_an_earlier_change_is_rebased_onto_it():
    src, working, applied = {"H.jsx": HEADER}, {}, defaultdict(list)
    _apply(1, [_e(IMG, '<img src="/i.svg" alt="" />')], working, applied, src)
    own, covered, bases = _apply(2, [_e(LINK, '<a href="/cart" aria-label="Cart"><img src="/i.svg" /></a>')],
                                 working, applied, src)
    assert bases == [1] and not covered
    assert '<a href="/cart" aria-label="Cart"><img src="/i.svg" alt="" /></a>' in working["H.jsx"]


def test_different_change_inside_an_earlier_patch_is_covered_by_it():
    src, working, applied = {"H.jsx": HEADER}, {}, defaultdict(list)
    _apply(1, [_e(LINK, '<a href="/cart" aria-label="Cart"><img src="/i.svg" alt="" /></a>')], working, applied, src)
    own, covered, _ = _apply(2, [_e(IMG, '<img src="/i.svg" alt="Cart icon" />')], working, applied, src)
    assert own == [] and covered == [1]


def test_unrelated_missing_target_still_fails():
    src, working, applied = {"H.jsx": HEADER}, {}, defaultdict(list)
    with pytest.raises(ValueError):
        _apply(1, [_e("<nav>", "<nav aria-label='x'>")], working, applied, src)


def test_overlay_leaves_out_a_patch_that_needs_a_missing_one():
    src = {"H.jsx": HEADER}
    first = SimpleNamespace(id=1, edits=[_e(IMG, '<img src="/i.svg" alt="" />')])
    second = SimpleNamespace(id=2, edits=[_e('<a href="/cart"><img src="/i.svg" alt="" /></a>',
                                             '<a href="/cart" aria-label="Cart"><img src="/i.svg" alt="" /></a>')])
    files, skipped = overlay([first, second], src)
    assert skipped == [] and 'aria-label="Cart"' in files["H.jsx"]
    files, skipped = overlay([second], src)
    assert skipped == [2] and files == {}


def test_patch_using_an_undefined_class_is_flagged():
    src = {"src/styles.css": ".btn { color: red } .muted { margin: .5rem }", "index.html": "<html></html>"}
    edits = [{"file": "a.jsx", "find": "<select>",
              "replace": '<label className="sr-only">Sort</label><select className="btn">'}]
    assert undefined_classes(edits, src) == ["sr-only"]
    assert "no visually hidden class" in style_notes(src)
    assert undefined_classes(edits, {**src, "src/index.css": "@tailwind base;"}) == []
    assert 'class "sr-only"' in style_notes({"src/styles.css": ".sr-only { position: absolute }"})


def test_gemini_moves_busy_models_back_and_skips_missing_ones(monkeypatch):
    monkeypatch.setattr(llm.Gemini, "skip_until", {})
    monkeypatch.setattr(llm.Gemini, "demoted_until", {})
    calls = []

    def fake(self, model, system, prompt, images):
        calls.append(model)
        if model == "a":
            raise llm.RateLimited("a 503: high demand")
        if model == "b":
            raise httpx.ReadTimeout("timed out")
        if model == "c":
            raise llm.NotFound("c not available (404)")
        return {"ok": True}

    monkeypatch.setattr(llm.Gemini, "_call_model", fake)
    g = llm.Gemini("gemini", "a,b,c,d", "key", True, llm._Pacer(0))
    assert g.call("s", "p", []) == {"ok": True} and g.last_model == "d"
    assert calls == ["a", "b", "c", "d"]
    assert g.order() == ["d", "a", "b"]  # busy ones last, the missing one gone


def test_fingerprint_ignores_attributes_a_fix_adds():
    def html_finding(html):
        return F("/", "landmark-one-main", "violation", "initial", "moderate", "help", ["html"], html, None, {})

    assert fingerprint(html_finding("<html>")) == fingerprint(html_finding('<html lang="en">'))
    assert fingerprint(html_finding("<html>")) != fingerprint(html_finding('<html class="dark">'))


def test_build_error_rejects_the_patches_that_edit_the_named_file():
    from types import SimpleNamespace

    from app.agents import build_culprit
    from app.workspace import WorkspaceError

    # Real output from a model patch that opened <label> without closing it.
    out = ("x Build failed in 243ms\n"
           "[a11ypilot-source-tags] /work/r1/verify-2/src/pages/Contact.jsx: Expected corresponding JSX "
           "closing tag for <label>. (17:6)\n"
           "file: /work/r1/verify-2/src/pages/Contact.jsx:17:6\n"
           "  watchFiles: [\n    '/work/r1/verify-2/src/App.jsx',\n")
    exc = WorkspaceError("node a11ypilot-build.mjs failed: tail", out)
    contact = SimpleNamespace(id=1, edits=[{"file": "src/pages/Contact.jsx", "find": "<select>", "replace": "<label>Subject<select>"}])
    app = SimpleNamespace(id=2, edits=[{"file": "src/App.jsx", "find": "a", "replace": "b"}])
    broken, why = build_culprit(exc, 2, [contact, app])
    assert broken == {1}
    assert why.startswith("src/pages/Contact.jsx: Expected corresponding JSX closing tag")
    assert build_culprit(WorkspaceError("x", "no file named"), 2, [contact, app]) == (set(), "")
