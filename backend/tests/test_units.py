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
