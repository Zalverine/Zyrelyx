"""Project workspaces: fetch the source, install dependencies, build, serve locally.

Untrusted code runs here (dependency installs and the project's own build), so this
only happens inside the remediation worker container, which runs as a non-root user,
has CPU and memory limits and holds no secrets except an optional GitHub token.
Install scripts are disabled (`npm ci --ignore-scripts`).
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger(__name__)

WORK_ROOT = Path(os.getenv("WORK_ROOT", "/tmp/a11ypilot-work"))
SAMPLE_SITE_DIR = Path(
    os.getenv("SAMPLE_SITE_DIR", str(Path(__file__).resolve().parents[2] / "sample-site"))
)
NPM_CACHE = os.getenv("NPM_CACHE_DIR", str(WORK_ROOT / "_npm-cache"))
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
BUILD_SCRIPT = Path(__file__).parent / "buildtools" / "instrumented-build.mjs"

IGNORED_DIRS = {"node_modules", ".git", "dist", "build", "a11ypilot-dist", ".next", ".cache"}
SOURCE_SUFFIXES = {".js", ".jsx", ".ts", ".tsx", ".css", ".scss", ".html", ".vue", ".svelte"}


class WorkspaceError(RuntimeError):
    def __init__(self, msg: str, output: str = ""):
        super().__init__(msg)
        self.output = output  # full stderr and stdout, for callers that need more than the tail


# The project's install and build run its own code. They get an emptied environment, so
# a malicious repository cannot read the model or GitHub keys this worker holds.
_SAFE_ENV_KEYS = ("PATH", "HOME", "LANG", "TMPDIR", "NODE_EXTRA_CA_CERTS", "HTTPS_PROXY", "HTTP_PROXY",
                  "NO_PROXY", "https_proxy", "http_proxy", "no_proxy")


def _clean_env(extra: dict | None = None) -> dict:
    env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("HOME", str(WORK_ROOT))
    env["NODE_ENV"] = env.get("NODE_ENV", "production")
    env["npm_config_update_notifier"] = "false"
    return {**env, **(extra or {})}


def _run(cmd: list[str], cwd: Path, timeout: int = 600, env: dict | None = None) -> str:
    log.info("run %s in %s", " ".join(cmd), cwd)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_clean_env(env),
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout)[-1500:]
        raise WorkspaceError(f"{' '.join(cmd[:3])} failed: {tail}", (proc.stderr or "") + (proc.stdout or ""))
    return proc.stdout


def is_sample(repo_url: str | None) -> bool:
    return not repo_url or repo_url.strip().lower() in ("sample", "sample-site", "bundled")


REPO_URL = re.compile(
    r"^https://(?P<host>github\.com|gitlab\.com|bitbucket\.org)/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+?)(?:\.git)?"
    r"(?:/tree/(?P<branch>[\w.-]+)(?:/(?P<subdir>[\w./-]+?))?)?/?$"
)


def parse_repo_url(url: str) -> dict:
    """https://github.com/owner/repo[/tree/branch[/sub/dir]] -> parts. Raises WorkspaceError."""
    m = REPO_URL.match(url.strip())
    if not m:
        raise WorkspaceError(
            "repository must look like https://github.com/owner/repo, optionally /tree/<branch>/<folder>"
        )
    parts = m.groupdict()
    subdir = (parts.get("subdir") or "").strip("/")
    if ".." in subdir.split("/"):
        raise WorkspaceError("folder must not contain '..'")
    parts["subdir"] = subdir
    return parts


@dataclass
class Workspace:
    root: Path  # the run's folder
    pristine: Path  # untouched project source (the repo's subfolder, if one was given)
    label: str
    source: dict  # {host, owner, repo, branch, sha, subdir} for git sources; {} for the sample

    def source_files(self) -> list[str]:
        out = []
        for path in self.pristine.rglob("*"):
            if any(part in IGNORED_DIRS for part in path.relative_to(self.pristine).parts):
                continue
            if path.is_file() and path.suffix in SOURCE_SUFFIXES:
                out.append(str(path.relative_to(self.pristine)))
        return sorted(out)

    def read(self, rel: str) -> str:
        path = (self.pristine / rel).resolve()
        if not str(path).startswith(str(self.pristine.resolve())):
            raise WorkspaceError("path escapes the workspace")
        return path.read_text(errors="replace")


def prepare(run_id: str, repo_url: str | None) -> Workspace:
    """Copy or clone the project into a fresh folder for this run."""
    root = WORK_ROOT / run_id
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    if is_sample(repo_url):
        pristine = root / "src"
        shutil.copytree(
            SAMPLE_SITE_DIR,
            pristine,
            ignore=shutil.ignore_patterns("node_modules", "dist", "a11ypilot-dist"),
        )
        label, source = "bundled sample site", {}
    else:
        parts = parse_repo_url(repo_url)
        url = f"https://{parts['host']}/{parts['owner']}/{parts['repo']}.git"
        clone_url = url
        if GITHUB_TOKEN and parts["host"] == "github.com":
            clone_url = url.replace("https://", f"https://x-access-token:{GITHUB_TOKEN}@", 1)
        checkout = root / "repo"
        cmd = ["git", "clone", "--depth", "1"]
        if parts.get("branch"):
            cmd += ["--branch", parts["branch"]]
        _run(cmd + [clone_url, str(checkout)], cwd=root, timeout=300)
        sha = _run(["git", "rev-parse", "HEAD"], cwd=checkout).strip()
        branch = parts.get("branch") or _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=checkout).strip()
        shutil.rmtree(checkout / ".git", ignore_errors=True)
        pristine = (checkout / parts["subdir"]) if parts["subdir"] else checkout
        if not pristine.is_dir():
            raise WorkspaceError(f"folder {parts['subdir']!r} not found in the repository")
        label = repo_url.strip()
        source = {**parts, "branch": branch, "sha": sha}
    if not (pristine / "package.json").exists():
        raise WorkspaceError("no package.json in the project folder; only Vite projects are supported for fixes")
    return Workspace(root=root, pristine=pristine, label=label, source=source)


def open_existing(run_id: str, source: dict) -> Workspace:
    """Re-open a finished run's workspace (for exports and pull requests)."""
    root = WORK_ROOT / run_id
    if source:
        pristine = root / "repo" / source["subdir"] if source.get("subdir") else root / "repo"
    else:
        pristine = root / "src"
    if not pristine.is_dir():
        raise WorkspaceError("the run's workspace has been cleaned up; start a new run")
    return Workspace(root=root, pristine=pristine, label="", source=source)


def materialise(ws: Workspace, name: str, files: dict[str, str]) -> Path:
    """Create a build folder named `name`: the pristine source with `files` overwritten."""
    dest = ws.root / name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(ws.pristine, dest, ignore=shutil.ignore_patterns("node_modules"), symlinks=True)
    for rel, content in files.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    return dest


def install(ws: Workspace) -> None:
    """Install dependencies once per run into the pristine copy; builds share them."""
    if (ws.pristine / "node_modules").exists():
        return
    lock = ws.pristine / "package-lock.json"
    cmd = ["npm", "ci" if lock.exists() else "install", "--ignore-scripts", "--no-audit", "--no-fund",
           "--prefer-offline", "--cache", NPM_CACHE]
    # devDependencies hold the build tools, so install them despite NODE_ENV=production.
    _run(cmd + ["--include=dev"], cwd=ws.pristine, timeout=900)


def build(ws: Workspace, project: Path, instrument: bool = True) -> tuple[Path, bool]:
    """Build `project` with the instrumented Vite build. Returns (dist folder, instrumented?)."""
    nm = project / "node_modules"
    if not nm.exists():
        nm.symlink_to(ws.pristine / "node_modules", target_is_directory=True)
    script = project / "a11ypilot-build.mjs"
    shutil.copy(BUILD_SCRIPT, script)
    out = project / "a11ypilot-dist"
    args = ["node", str(script.name), str(out)] + ([] if instrument else ["--no-instrument"])
    stdout = _run(args, cwd=project, timeout=300)
    script.unlink(missing_ok=True)
    info = {}
    for line in stdout.splitlines()[::-1]:
        if line.startswith("{"):
            info = json.loads(line)
            break
    return out, bool(info.get("instrumented"))


class _SpaHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):  # keep worker logs quiet
        pass

    def send_head(self):
        path = self.translate_path(self.path)
        if not os.path.exists(path) or (os.path.isdir(path) and not os.path.exists(os.path.join(path, "index.html"))):
            self.path = "/index.html"
        return super().send_head()


class StaticServer:
    """Serves a built single-page app on 127.0.0.1 with index.html fallback."""

    def __init__(self, directory: Path):
        handler = functools.partial(_SpaHandler, directory=str(directory))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def content_hash(files: dict[str, str]) -> str:
    h = hashlib.sha256()
    for k in sorted(files):
        h.update(k.encode())
        h.update(files[k].encode())
    return h.hexdigest()[:16]
