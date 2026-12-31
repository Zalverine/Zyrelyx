"""Pull request creation against an in-memory fake of the GitHub Git Data API."""

import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest

from app import github


class FakeGitHub:
    def __init__(self):
        self.trees = {"t0": {"site/src/a.css": ":root { --muted: #aaa; }", "site/index.html": "<html>"}}
        self.commits = {"c0": {"tree": "t0", "parents": [], "message": "base"}}
        self.refs, self.pulls = {}, []
        self.repo, self.modes = {}, {}

    def sha(self, obj):
        return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:10]

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path, body = req.url.path, json.loads(req.content or b"{}")
        if path == "/repos/o/old":  # renamed on GitHub
            return httpx.Response(301, headers={"Location": "https://api.github.com/repositories/1"})
        if path in ("/repos/o/r", "/repositories/1"):
            return httpx.Response(200, json={"full_name": "o/r", **self.repo})
        if not path.startswith("/repos/o/r/"):
            return httpx.Response(404, json={"message": "Not Found"})
        if req.method == "GET" and path.endswith("/git/commits/c0"):
            return httpx.Response(200, json={"sha": "c0", "tree": {"sha": "t0"}})
        if path.endswith("/git/trees"):
            files = dict(self.trees[body["base_tree"]])
            files.update({e["path"]: e["content"] for e in body["tree"]})
            self.modes.update({e["path"]: e["mode"] for e in body["tree"]})
            sha = self.sha(files)
            self.trees[sha] = files
            return httpx.Response(201, json={"sha": sha})
        if path.endswith("/git/commits"):
            sha = self.sha(body)
            self.commits[sha] = body
            return httpx.Response(201, json={"sha": sha})
        if path.endswith("/git/refs"):
            self.refs[body["ref"]] = body["sha"]
            return httpx.Response(201, json={})
        if path.endswith("/pulls") and req.method == "POST":
            self.pulls.append(body)
            return httpx.Response(201, json={"number": 7, "html_url": "https://github.com/o/r/pull/7"})
        return httpx.Response(404, json={"message": f"unexpected {req.method} {path}"})


class FakeWorkspace:
    files = {"src/a.css": ":root { --muted: #aaa; }", "index.html": "<html>"}

    def read(self, rel):
        return self.files[rel]

    def native(self, rel, text):
        return text

    def mode(self, rel):
        return "100755" if rel == "index.html" else "100644"


def rc(i, title, edits):
    return SimpleNamespace(id=i, title=title, explanation="why", verification={"before": 5, "after": 0},
                           finding_count=5, page_count=2, rules=["r"], tier="safe", decision="auto",
                           strategy="computed", model=None, edits=edits, question=None, status="verified")


def test_one_commit_per_root_cause_on_top_of_the_analysed_commit():
    fake = FakeGitHub()
    run = SimpleNamespace(id="run1", stats={"source": {"host": "github.com", "owner": "o", "repo": "r",
                                                       "branch": "main", "sha": "c0", "subdir": "site"},
                                            "verification": {"violations_before": 10, "violations_after": 0, "pages": 2}})
    included = [
        rc(1, "Token", [{"file": "src/a.css", "find": "#aaa", "replace": "#767676"}]),
        rc(2, "Lang", [{"file": "index.html", "find": "<html>", "replace": '<html lang="en">'}]),
    ]
    out = github.open_pull_request(run, included, [], FakeWorkspace(), "tok", transport=httpx.MockTransport(fake))

    assert out["number"] == 7 and out["branch"] == "a11ypilot/fix-run1"
    head = fake.refs["refs/heads/a11ypilot/fix-run1"]
    second = fake.commits[head]
    first = fake.commits[second["parents"][0]]
    assert first["parents"] == ["c0"]
    assert first["message"].startswith("fix(a11y): Token")
    assert fake.trees[first["tree"]]["site/src/a.css"] == ":root { --muted: #767676; }"
    assert fake.trees[first["tree"]]["site/index.html"] == "<html>"  # second fix not in the first commit
    assert fake.trees[second["tree"]]["site/index.html"] == '<html lang="en">'
    assert fake.pulls[0]["base"] == "main" and "10 -> 0" in fake.pulls[0]["body"]


def test_parse_repo_url_with_folder():
    from app.workspace import parse_repo_url

    p = parse_repo_url("https://github.com/Zalverine/Zyrelyx/tree/main/sample-site")
    assert (p["owner"], p["repo"], p["branch"], p["subdir"]) == ("Zalverine", "Zyrelyx", "main", "sample-site")
    assert parse_repo_url("https://github.com/a/b.git")["subdir"] == ""


def source(**kw):
    return {"host": "github.com", "owner": "o", "repo": "r", "branch": "main", "sha": "c0", "subdir": "site", **kw}


def open_pr(fake, included, left_out=(), **kw):
    run = SimpleNamespace(id="run1", stats={"source": source(**kw)})
    return github.open_pull_request(run, included, list(left_out), FakeWorkspace(), "tok",
                                    transport=httpx.MockTransport(fake))


TOKEN = [{"file": "src/a.css", "find": "#aaa", "replace": "#767676"}]
LANG = [{"file": "index.html", "find": "<html>", "replace": '<html lang="en">'}]


def test_renamed_repository_and_file_mode():
    fake = FakeGitHub()
    assert open_pr(fake, [rc(1, "Lang", LANG)], repo="old")["number"] == 7
    assert fake.modes == {"site/index.html": "100755"}
    assert fake.pulls[0]["title"] == "Fix 1 accessibility root cause (A11yPilot)"


def test_patch_built_on_an_unapproved_one_is_left_out_and_named():
    fake = FakeGitHub()
    late = rc(2, "Late", [LANG[0], {"file": "src/a.css", "find": "#767676", "replace": "#111"}])
    out = open_pr(fake, [late, rc(3, "Token", TOKEN)])
    assert [c["root_cause"] for c in out["commits"]] == [3] and out["left_out"] == ["Late"]
    assert "**Late**" in fake.pulls[0]["body"].split("Not included")[1]
    tree = fake.trees[fake.commits[fake.refs["refs/heads/a11ypilot/fix-run1"]]["tree"]]
    assert tree["site/index.html"] == "<html>"  # no half of the skipped patch
    with pytest.raises(github.GitHubError, match="approve that one too"):
        open_pr(FakeGitHub(), [late])


@pytest.mark.parametrize("repo, words", [({"archived": True}, "archived"), ({"permissions": {"push": False}}, "cannot push")])
def test_says_up_front_when_the_repository_takes_no_pull_request(repo, words):
    fake = FakeGitHub()
    fake.repo = repo
    with pytest.raises(github.GitHubError, match=words):
        open_pr(fake, [rc(1, "Token", TOKEN)])
    assert not fake.refs


def test_failures_are_explained():
    def down(_):
        raise httpx.ConnectError("refused")

    with pytest.raises(github.GitHubError, match="could not reach GitHub"):
        open_pr(down, [rc(1, "Token", TOKEN)])
    with pytest.raises(github.GitHubError, match=r"404.*GITHUB_TOKEN can see it"):
        open_pr(FakeGitHub(), [rc(1, "Token", TOKEN)], repo="gone")
    invalid = httpx.Response(422, json={"message": "Validation Failed", "errors": [{"field": "base", "code": "invalid"}]})
    with pytest.raises(github.GitHubError, match="base: invalid"):
        github._check(invalid, "opening the pull request")


def test_long_body_stays_under_githubs_limit():
    fake = FakeGitHub()
    open_pr(fake, [rc(1, "Token", TOKEN)], [rc(i, "T" * 200, []) for i in range(400)])
    assert len(fake.pulls[0]["body"]) < 65_536
