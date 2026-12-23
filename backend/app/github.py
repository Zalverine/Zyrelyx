"""Open a pull request with the accepted patches: one commit per root cause.

Uses the Git Data API, so no clone or push is needed: each commit is a new tree on top of
the previous one, starting from the exact commit the run analysed.
"""

from __future__ import annotations

import os

import httpx

from .agents import apply_edits

API = os.getenv("GITHUB_API_URL", "https://api.github.com")


class GitHubError(RuntimeError):
    pass


def _client(token: str, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(
        base_url=API,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "A11yPilot",
        },
        timeout=30,
        transport=transport,
    )


def _check(r: httpx.Response, what: str) -> dict:
    if r.status_code >= 400:
        try:
            msg = r.json().get("message", r.text)
        except ValueError:
            msg = r.text
        raise GitHubError(f"{what} failed ({r.status_code}): {msg[:300]}")
    return r.json()


def merged_with(run, rc) -> list:
    """Root causes folded into this one because its patch fixes them too."""
    return [o for o in getattr(run, "root_causes", None) or []
            if o.status == "merged" and (o.verification or {}).get("merged_into") == rc.id]


def commit_message(rc, also=()) -> str:
    v = rc.verification or {}
    lines = [f"fix(a11y): {rc.title}"[:72], ""]
    if rc.explanation:
        lines += [rc.explanation, ""]
    if also:
        lines += ["Also fixes: " + "; ".join(o.title for o in also), ""]
    if "before" in v:
        lines.append(f"Verified by rebuild and re-scan: {v['before']} -> {v['after']} failures "
                     f"({rc.finding_count} on {rc.page_count} pages at scan time).")
    lines.append(f"Rules: {', '.join(rc.rules)}")
    lines.append(f"Tier: {rc.tier}" + (" (approved by a reviewer)" if rc.decision == "approved" else ""))
    return "\n".join(lines)


def pr_body(run, included, left_out) -> str:
    v = (run.stats or {}).get("verification") or {}
    fixed = sum((rc.verification or {}).get("before", 0) - (rc.verification or {}).get("after", 0) for rc in included)
    out = [
        "Accessibility fixes found, written and verified by **A11yPilot**.",
        "",
        f"Each commit fixes one root cause. Every patch was applied to a fresh build of this code and the "
        f"pages were scanned again: the commits below remove **{fixed}** failing elements"
        + (f" (all proposed patches together: {v.get('violations_before')} -> {v.get('violations_after')} "
           f"violations on {v.get('pages')} pages)." if v else "."),
        "",
        "| Root cause | Rules | Before -> after | How |",
        "|---|---|---|---|",
    ]
    for rc in included:
        ver = rc.verification or {}
        how = "computed" if rc.strategy == "computed" else f"model ({(rc.model or {}).get('model', '?')})"
        if rc.decision == "approved":
            how += ", approved"
        also = merged_with(run, rc)
        title = rc.title + (f" (also: {'; '.join(o.title for o in also)})" if also else "")
        out.append(f"| {title} | {', '.join(rc.rules)} | {ver.get('before', '?')} -> {ver.get('after', '?')} | {how} |")
    if left_out:
        out += ["", "### Not included: needs a person", ""]
        for rc in left_out:
            reason = (rc.verification or {}).get("reason") or rc.question or rc.explanation or rc.status
            out.append(f"- **{rc.title}** ({rc.finding_count} failures): {reason[:200]}")
    out += [
        "",
        "Automated checks cover only part of WCAG. Passing them is not a claim of full conformance; "
        "test with a screen reader and keyboard before release.",
    ]
    return "\n".join(out)


def open_pull_request(run, included: list, left_out: list, ws, token: str,
                      transport: httpx.BaseTransport | None = None) -> dict:
    src = (run.stats or {}).get("source") or {}
    if src.get("host") != "github.com":
        raise GitHubError("pull requests need a GitHub repository as the run's source")
    if not included:
        raise GitHubError("no verified, accepted patches to commit")
    if not token:
        raise GitHubError("GITHUB_TOKEN is not set")
    repo = f"/repos/{src['owner']}/{src['repo']}"
    prefix = f"{src['subdir']}/" if src.get("subdir") else ""
    branch = f"a11ypilot/fix-{run.id}"

    with _client(token, transport) as gh:
        base = _check(gh.get(f"{repo}/git/commits/{src['sha']}"), "reading the base commit")
        parent, tree = src["sha"], base["tree"]["sha"]
        contents: dict[str, str] = {}
        commits = []
        for rc in included:
            touched = list(dict.fromkeys(e["file"] for e in rc.edits))
            for f in touched:
                before = contents.get(f, ws.read(f))
                try:
                    contents[f] = apply_edits(before, [e for e in rc.edits if e["file"] == f])
                except ValueError as exc:
                    raise GitHubError(f"the patch for '{rc.title}' only applies on top of a patch that is "
                                      f"not included; approve that one too or leave this one out ({exc})") from exc
            new_tree = _check(gh.post(f"{repo}/git/trees", json={
                "base_tree": tree,
                "tree": [{"path": prefix + f, "mode": "100644", "type": "blob", "content": ws.native(f, contents[f])}
                         for f in touched],
            }), "creating a tree")["sha"]
            commit = _check(gh.post(f"{repo}/git/commits", json={
                "message": commit_message(rc, merged_with(run, rc)), "tree": new_tree, "parents": [parent],
            }), "creating a commit")["sha"]
            commits.append({"root_cause": rc.id, "sha": commit})
            parent, tree = commit, new_tree

        r = gh.post(f"{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": parent})
        if r.status_code == 422:  # branch exists from an earlier attempt: move it
            _check(gh.patch(f"{repo}/git/refs/heads/{branch}", json={"sha": parent, "force": True}),
                   "updating the branch")
        else:
            _check(r, "creating the branch")

        pr = gh.post(f"{repo}/pulls", json={
            "title": f"Fix {len(included)} accessibility root causes (A11yPilot)",
            "head": branch,
            "base": src["branch"],
            "body": pr_body(run, included, left_out),
        })
        if pr.status_code == 422:
            existing = _check(gh.get(f"{repo}/pulls", params={"head": f"{src['owner']}:{branch}", "state": "open"}),
                              "finding the existing pull request")
            if not existing:
                _check(pr, "opening the pull request")
            data = existing[0]
        else:
            data = _check(pr, "opening the pull request")
    return {"url": data["html_url"], "number": data["number"], "branch": branch, "commits": commits}
