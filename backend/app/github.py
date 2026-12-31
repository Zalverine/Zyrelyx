"""Open a pull request with the accepted patches: one commit per root cause.

Uses the Git Data API, so no clone or push is needed: each commit is a new tree on top of
the previous one, starting from the exact commit the run analysed.
"""

from __future__ import annotations

import os

import httpx

from .agents import apply_edits

API = os.getenv("GITHUB_API_URL", "https://api.github.com")


MAX_BODY = 60_000  # GitHub refuses a pull request body over 65,536 characters

HINTS = {
    401: ". GITHUB_TOKEN is wrong or has expired.",
    403: ". GITHUB_TOKEN needs write access to Contents and Pull requests on this repository.",
    404: ". Check that the repository exists and that GITHUB_TOKEN can see it.",
}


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
        follow_redirects=True,  # a renamed repository answers with a redirect
    )


def _check(r: httpx.Response, what: str) -> dict:
    if r.status_code >= 400:
        try:
            data = r.json()
            # "Validation Failed" says nothing by itself; the reason is in the list of errors.
            why = [e.get("message") or f"{e.get('field')}: {e.get('code')}" if isinstance(e, dict) else str(e)
                   for e in data.get("errors") or []]
            msg = "; ".join([str(data.get("message", "")), *why])
        except (ValueError, AttributeError):
            msg = r.text
        raise GitHubError(f"{what} failed ({r.status_code}): {msg[:300]}{HINTS.get(r.status_code, '')}")
    return r.json()


def _find_repo(gh: httpx.Client, src: dict) -> str:
    """The repository's current owner/name, after checking that a pull request is possible."""
    asked = f"{src['owner']}/{src['repo']}"
    data = _check(gh.get(f"/repos/{asked}"), f"opening {asked}")
    if data.get("archived"):
        raise GitHubError(f"{asked} is archived, so it takes no pull requests")
    if (data.get("permissions") or {}).get("push") is False:
        raise GitHubError(f"the account behind GITHUB_TOKEN cannot push to {asked}; use a fork or another token")
    return data.get("full_name") or asked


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


def pr_body(run, included, left_out, dependent=()) -> str:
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
    if left_out or dependent:
        out += ["", "### Not included: needs a person", ""]
        for rc in left_out:
            reason = (rc.verification or {}).get("reason") or rc.question or rc.explanation or rc.status
            out.append(f"- **{rc.title}** ({rc.finding_count} failures): {reason[:200]}")
        for rc in dependent:
            out.append(f"- **{rc.title}** ({rc.finding_count} failures): its patch builds on one that was not accepted")
    out += [
        "",
        "Automated checks cover only part of WCAG. Passing them is not a claim of full conformance; "
        "test with a screen reader and keyboard before release.",
    ]
    text = "\n".join(out)
    return text if len(text) <= MAX_BODY else text[:MAX_BODY].rsplit("\n", 1)[0] + "\n\n(shortened)"


def open_pull_request(run, included: list, left_out: list, ws, token: str,
                      transport: httpx.BaseTransport | None = None) -> dict:
    src = (run.stats or {}).get("source") or {}
    if src.get("host") != "github.com":
        raise GitHubError("pull requests need a GitHub repository as the run's source")
    if not included:
        raise GitHubError("no verified, accepted patches to commit")
    if not token:
        raise GitHubError("GITHUB_TOKEN is not set; add it to .env to open pull requests from here")
    try:
        with _client(token, transport) as gh:
            return _open(gh, run, included, left_out, ws, src)
    except httpx.HTTPError as exc:
        raise GitHubError(f"could not reach GitHub ({type(exc).__name__}); try again in a moment") from exc


def _open(gh: httpx.Client, run, included: list, left_out: list, ws, src: dict) -> dict:
    name = _find_repo(gh, src)
    repo = f"/repos/{name}"
    prefix = f"{src['subdir']}/" if src.get("subdir") else ""
    branch = f"a11ypilot/fix-{run.id}"

    base = _check(gh.get(f"{repo}/git/commits/{src['sha']}"), "reading the base commit")
    parent, tree = src["sha"], base["tree"]["sha"]
    contents: dict[str, str] = {}
    commits, committed, dependent = [], [], []
    for rc in included:
        after: dict[str, str] = {}
        try:
            for e in rc.edits:
                f = e["file"]
                after[f] = apply_edits(after.get(f, contents.get(f, ws.read(f))), [e])
        except ValueError:
            dependent.append(rc)  # written on top of a patch that was not accepted
            continue
        contents.update(after)
        new_tree = _check(gh.post(f"{repo}/git/trees", json={
            "base_tree": tree,
            "tree": [{"path": prefix + f, "mode": ws.mode(f), "type": "blob", "content": ws.native(f, text)}
                     for f, text in after.items()],
        }), "creating a tree")["sha"]
        commit = _check(gh.post(f"{repo}/git/commits", json={
            "message": commit_message(rc, merged_with(run, rc)), "tree": new_tree, "parents": [parent],
        }), "creating a commit")["sha"]
        commits.append({"root_cause": rc.id, "sha": commit})
        committed.append(rc)
        parent, tree = commit, new_tree
    if not commits:
        raise GitHubError("every accepted patch builds on one that is not accepted; approve that one too")

    r = gh.post(f"{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": parent})
    if r.status_code == 422:  # branch exists from an earlier attempt: move it
        _check(gh.patch(f"{repo}/git/refs/heads/{branch}", json={"sha": parent, "force": True}),
               "updating the branch")
    else:
        _check(r, "creating the branch")

    pr = gh.post(f"{repo}/pulls", json={
        "title": f"Fix {len(committed)} accessibility root cause{'' if len(committed) == 1 else 's'} (A11yPilot)",
        "head": branch,
        "base": src["branch"],
        "body": pr_body(run, committed, left_out, dependent),
    })
    if pr.status_code == 422:
        existing = _check(gh.get(f"{repo}/pulls", params={"head": f"{name.split('/')[0]}:{branch}", "state": "open"}),
                          "finding the existing pull request")
        if not existing:
            _check(pr, "opening the pull request")
        data = existing[0]
    else:
        data = _check(pr, "opening the pull request")
    return {"url": data["html_url"], "number": data["number"], "branch": branch, "commits": commits,
            "left_out": [rc.title for rc in dependent]}
