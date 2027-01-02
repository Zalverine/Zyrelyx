"""Running project code, exports and clean-up."""

import json
import os
import subprocess
import sys
import time

import pytest

from app import workspace
from app.agents import unified


def _ws(tmp_path):
    src = tmp_path / "run" / "src"
    src.mkdir(parents=True)
    return workspace.Workspace(root=tmp_path / "run", pristine=src, label="", source={})


@pytest.mark.parametrize("before, after", [
    (b"a\nb\nc\n", "a\nB\nc\n"), (b"a\r\nb\r\nc\r\n", "a\nB\nc\n"), (b"a\nb", "a\nB"), (b"a\nb\x0cx\nc\n", "a\nB\x0cx\nc\n"),
])
def test_exported_patches_apply_to_any_line_endings(tmp_path, before, after):
    ws = _ws(tmp_path)
    (ws.pristine / "f.css").write_bytes(before)
    text = ws.read("f.css")
    diff = unified("f.css", ws.native("f.css", text), ws.native("f.css", after))
    r = subprocess.run(["git", "apply", "-"], cwd=ws.pristine, input=diff.encode(), capture_output=True)
    assert r.returncode == 0, r.stderr
    assert (ws.pristine / "f.css").read_bytes().count(b"\r") == before.count(b"\r")
    assert ws.read("f.css") == after


def test_links_out_of_the_project_and_binary_text_are_not_sources(tmp_path):
    ws = _ws(tmp_path)
    (tmp_path / "secret.css").write_text("x")
    (tmp_path / "run" / "src-other").mkdir()
    (tmp_path / "run" / "src-other" / "x.css").write_text("x")
    (ws.pristine / "a.css").write_text("a")
    (ws.pristine / "latin.css").write_bytes(b"/* \xe9 */")
    (ws.pristine / "link.css").symlink_to(tmp_path / "secret.css")
    assert ws.source_files() == ["a.css"]
    for path in ("link.css", "../src-other/x.css"):
        with pytest.raises(workspace.WorkspaceError):
            ws.read(path)


def test_a_failed_or_endless_command_reports_without_the_token(tmp_path):
    url = "https://x-access-token:SECRET@github.com/o/r.git"
    with pytest.raises(workspace.WorkspaceError) as exc:
        workspace._run([sys.executable, "-c", f"import sys; sys.exit('cannot read {url}')"], cwd=tmp_path)
    assert "SECRET" not in str(exc.value) + exc.value.output and "github.com/o/r.git" in str(exc.value)

    t0 = time.monotonic()
    with pytest.raises(workspace.WorkspaceError, match="did not finish within 1 s"):
        workspace._run(["sh", "-c", "sleep 30 & sleep 30"], cwd=tmp_path, timeout=1)
    assert time.monotonic() - t0 < 5


@pytest.mark.skipif(not os.path.exists("/proc/self/environ") or os.getuid() == 0 and not os.path.exists("/usr/bin/setpriv"),
                    reason="needs Linux")
def test_project_code_cannot_read_the_workers_environment(tmp_path):
    # A worker that holds a key and runs project code as the same, unprivileged user.
    worker = ("import subprocess, sys; from app.workspace import protect_secrets; sys.argv[1] == 'on' and protect_secrets(); "
              "print(subprocess.run(['sh', '-c', 'cat /proc/$PPID/environ'], env={'PATH': '/usr/bin:/bin'}, "
              "capture_output=True).stdout.count(b'TOPSECRET'))")
    drop = ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups"] if os.getuid() == 0 else []
    backend = str(workspace.Path(__file__).resolve().parents[1])

    def leaked(mode):
        return subprocess.run([*drop, sys.executable, "-c", worker, mode], capture_output=True, text=True, cwd=backend,
                              env={"PATH": os.environ["PATH"], "KEY": "TOPSECRET", "PYTHONPATH": backend}).stdout.strip()

    assert leaked("off") == "1"  # the attack works without protection, so the test means something
    assert leaked("on") == "0"


def test_trim_keeps_only_the_source_and_drops_old_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "WORK_ROOT", tmp_path)
    run, old, cache = tmp_path / "0123456789ab", tmp_path / "ba9876543210", tmp_path / "_npm-cache"
    for d in (run / "src" / "node_modules" / "x", run / "src" / "app", run / "verify-1", old / "src", cache):
        d.mkdir(parents=True)
    long_ago = time.time() - 30 * 86400
    for d in (old, cache):
        os.utime(d, (long_ago, long_ago))
    workspace.trim(run.name)
    assert [p.name for p in (run / "src").iterdir()] == ["app"] and [p.name for p in run.iterdir()] == ["src"]
    assert not old.exists() and cache.exists()


def _package(folder, **deps):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "package.json").write_text(json.dumps({"dependencies": deps}))


@pytest.mark.parametrize("deps, message", [
    ({"next": "1", "vite": "1"}, "built with Next.js"), ({"react-scripts": "1"}, "built with Create React App"),
    ({"left-pad": "1"}, "does not use Vite"), ({"vite": "catalog:build"}, "needs pnpm"),
])
def test_unsupported_projects_are_refused_in_plain_words(tmp_path, deps, message):
    _package(tmp_path, **deps)
    with pytest.raises(workspace.WorkspaceError, match=message):
        workspace.check_supported(tmp_path, {})


def test_a_repository_with_its_vite_project_in_a_folder_says_which(tmp_path):
    source = {"host": "github.com", "owner": "o", "repo": "r", "branch": "main", "subdir": ""}
    _package(tmp_path / "apps" / "web", vite="1")
    _package(tmp_path / "docs", next="1")
    with pytest.raises(workspace.WorkspaceError, match="use https://github.com/o/r/tree/main/apps/web$"):
        workspace.check_supported(tmp_path, source)
    workspace.check_supported(tmp_path / "apps" / "web", {**source, "subdir": "apps/web"})


def test_an_install_with_disagreeing_peer_dependencies_is_tried_again(tmp_path, monkeypatch):
    calls = []

    def run(cmd, **_):
        calls.append(cmd)
        if len(calls) == 1:
            raise workspace.WorkspaceError("npm install failed", "npm error code ERESOLVE")

    monkeypatch.setattr(workspace, "_run", run)
    workspace.install_here(_ws(tmp_path))
    assert "--legacy-peer-deps" not in calls[0] and calls[1] == calls[0] + ["--legacy-peer-deps"]
