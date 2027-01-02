"""Project workspaces: fetch the source, install dependencies, build, serve locally.

Dependency installs and the project's own build run untrusted code. With BUILDER_SOCKET set, as in
docker-compose.yml, both happen in a separate container without a network (builder.py). Without it
(development) they run in this process's container: project code then gets an emptied environment
and cannot read the worker's (see protect_secrets), but it can reach whatever the worker can.
Install scripts are disabled (`npm ci --ignore-scripts`); a project can still get code to run
during an install, for example with the `git` setting in its .npmrc.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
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
# Where the build sandbox listens; empty means install and build right here.
BUILDER_SOCKET = os.getenv("BUILDER_SOCKET", "")
# User id for project code, set by the sandbox. None means the current user.
RUN_AS: int | None = None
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
    env["GIT_TERMINAL_PROMPT"] = "0"  # a private or missing repository fails instead of asking for a login
    return {**env, **(extra or {})}


def _redact(text: str) -> str:
    """The clone URL can carry a token; keep it out of logs and out of errors shown in the dashboard."""
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1", text)
    return text.replace(GITHUB_TOKEN, "***") if GITHUB_TOKEN else text


def protect_secrets() -> None:
    """Make this process's environment unreadable to the project code it builds.

    That code runs as the same user, which is normally enough to read /proc/<pid>/environ of the
    worker, where the model and GitHub keys are. A non-dumpable process closes that off (and
    ptrace with it). Forked children inherit the setting; it resets on exec.
    """
    try:
        import ctypes

        PR_SET_DUMPABLE = 4
        if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            log.warning("could not protect the worker's environment from project code")
    except (OSError, AttributeError):  # not Linux: development only
        log.warning("could not protect the worker's environment from project code")


def _run(cmd: list[str], cwd: Path, timeout: int = 600, env: dict | None = None) -> str:
    log.info("run %s in %s", _redact(" ".join(cmd)), cwd)
    name = _redact(" ".join(cmd[:3]))
    # Its own process group, so a timeout also ends whatever the project's scripts started.
    user = {} if RUN_AS is None else {"user": RUN_AS, "group": RUN_AS, "extra_groups": []}
    proc = subprocess.Popen(cmd, cwd=cwd, **user, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="replace", env=_clean_env(env), start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        if isinstance(exc, subprocess.TimeoutExpired):
            raise WorkspaceError(f"{name} did not finish within {timeout} s") from None
        raise
    if proc.returncode != 0:
        tail = _redact((stderr or stdout)[-1500:])
        raise WorkspaceError(f"{name} failed: {tail}", _redact(stderr + stdout))
    return stdout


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
    entry: str = "/"  # path of the first scanned page: tells whether the site runs under the project's base path

    def source_files(self) -> list[str]:
        out = []
        for path in self.pristine.rglob("*"):
            if any(part in IGNORED_DIRS for part in path.relative_to(self.pristine).parts):
                continue
            # A link can point outside the project; whatever it points to inside is listed anyway.
            if path.suffix not in SOURCE_SUFFIXES or path.is_symlink() or not path.is_file():
                continue
            try:
                path.read_bytes().decode()
            except UnicodeDecodeError:
                continue  # a patch would re-encode, and so damage, a file that is not UTF-8
            if path.resolve().is_relative_to(self.pristine.resolve()):
                out.append(str(path.relative_to(self.pristine)))
        return sorted(out)

    def _path(self, rel: str) -> Path:
        path = (self.pristine / rel).resolve()
        if not path.is_relative_to(self.pristine.resolve()):
            raise WorkspaceError("path escapes the workspace")
        return path

    def read(self, rel: str) -> str:
        """The file's text with \\n line endings, which is what the agents match against."""
        return self._path(rel).read_text(encoding="utf-8", errors="replace")

    def native(self, rel: str, text: str) -> str:
        """`text` with the line endings the file has in the repository, for patches and commits."""
        return text.replace("\n", "\r\n") if b"\r\n" in self._path(rel).read_bytes() else text

    def mode(self, rel: str) -> str:
        """The file's Git mode, so a commit keeps an executable file executable."""
        return "100755" if self._path(rel).stat().st_mode & 0o100 else "100644"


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
        try:
            _run(cmd + [clone_url, str(checkout)], cwd=root, timeout=300)
        except WorkspaceError as exc:
            if re.search(r"could not read Username|Authentication failed|not found", exc.output):
                branch = f" (or it has no branch {parts['branch']!r})" if parts.get("branch") else ""
                raise WorkspaceError(f"could not clone {url}: the repository does not exist or is private{branch}") from exc
            raise
        sha = _run(["git", "rev-parse", "HEAD"], cwd=checkout).strip()
        branch = parts.get("branch") or _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=checkout).strip()
        shutil.rmtree(checkout / ".git", ignore_errors=True)
        pristine = (checkout / parts["subdir"]) if parts["subdir"] else checkout
        if not pristine.is_dir() or not pristine.resolve().is_relative_to(checkout.resolve()):
            raise WorkspaceError(f"folder {parts['subdir']!r} not found in the repository")
        label = repo_url.strip()
        source = {**parts, "branch": branch, "sha": sha}
    check_supported(pristine, source)
    return Workspace(root=root, pristine=pristine, label=label, source=source)


# Frameworks people are likely to try, by the package that gives them away.
OTHER_FRAMEWORKS = {"next": "Next.js", "react-scripts": "Create React App", "gatsby": "Gatsby", "nuxt": "Nuxt",
                    "@angular/core": "Angular", "astro": "Astro", "@remix-run/react": "Remix", "webpack": "webpack"}


def _other_framework(folder: Path) -> str | None:
    packages = _dependencies(folder)
    return next((name for package, name in OTHER_FRAMEWORKS.items() if package in packages), None)


def _uses_vite(folder: Path) -> bool:
    # A Next.js project can list "vite" for its tests alone, so the package is not enough there.
    return any(folder.glob("vite.config.*")) or "vite" in _dependencies(folder) and not _other_framework(folder)


def _dependencies(folder: Path) -> dict:
    try:
        package = json.loads((folder / "package.json").read_text(encoding="utf-8-sig"))
        return {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def check_supported(project: Path, source: dict) -> None:
    """Say in plain words why a project cannot be fixed, before minutes go into installing it."""
    has_package = (project / "package.json").is_file()
    if has_package and _uses_vite(project):
        pnpm_only = [name for name, version in _dependencies(project).items()
                     if str(version).startswith(("catalog:", "workspace:"))]
        if pnpm_only:
            raise WorkspaceError(f"this project needs pnpm to install ({pnpm_only[0]} is set by its pnpm workspace), "
                                 "and A11yPilot installs with npm")
        return
    other = _other_framework(project)
    what = (f"this project is built with {other}" if other else "this project does not use Vite") if has_package \
        else "there is no package.json in the project folder"
    apps = sorted({p.parent.relative_to(project).as_posix() for depth in ("*", "*/*")
                   for p in project.glob(f"{depth}/package.json")
                   if "node_modules" not in p.parts and _uses_vite(p.parent)})
    if apps and source:
        above = f"{source['subdir']}/" if source["subdir"] else ""
        url = f"https://{source['host']}/{source['owner']}/{source['repo']}/tree/{source['branch']}/{above}{apps[0]}"
        raise WorkspaceError(f"{what}. The repository has a Vite project in {', '.join(apps[:5])}: use {url}")
    raise WorkspaceError(f"{what}. Fixes work only on plain Vite projects; any public site can still be scanned")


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
        target.write_text(content, encoding="utf-8")
    return dest


KEEP_DAYS = 14


def trim(run_id: str) -> None:
    """Delete a finished run's builds and dependencies (about 50 MB for the sample site) and keep
    its source, which exports and pull requests need. Also drops workspaces nobody has used for
    two weeks, so a long-lived demo cannot fill its disk."""
    root = WORK_ROOT / run_id
    if root.is_dir():
        for child in root.iterdir():
            if child.name not in ("src", "repo"):
                shutil.rmtree(child, ignore_errors=True)
        for modules in [p for top in ("src", "repo") for p in (root / top).rglob("node_modules")
                        if "node_modules" not in p.relative_to(root).parts[:-1]]:
            shutil.rmtree(modules, ignore_errors=True)
    cutoff = time.time() - KEEP_DAYS * 86400
    for other in WORK_ROOT.iterdir() if WORK_ROOT.is_dir() else ():
        if other.is_dir() and not other.name.startswith("_") and re.fullmatch(r"[0-9a-f]{12}", other.name) \
                and other.stat().st_mtime < cutoff:
            shutil.rmtree(other, ignore_errors=True)


def install(ws: Workspace) -> None:
    """Install dependencies once per run into the pristine copy; builds share them."""
    if BUILDER_SOCKET:
        from . import builder

        return builder.install(ws)
    return install_here(ws)


def install_here(ws: Workspace) -> None:
    if (ws.pristine / "node_modules").exists():
        return
    lock = ws.pristine / "package-lock.json"
    cmd = ["npm", "ci" if lock.exists() else "install", "--ignore-scripts", "--no-audit", "--no-fund",
           "--prefer-offline", "--cache", NPM_CACHE]
    # devDependencies hold the build tools, so install them despite NODE_ENV=production.
    cmd.append("--include=dev")
    try:
        _run(cmd, cwd=ws.pristine, timeout=900)
    except WorkspaceError as exc:
        # Yarn and pnpm only warn about peer dependencies that disagree, so their projects can have some.
        if "ERESOLVE" not in exc.output:
            raise
        _run(cmd + ["--legacy-peer-deps"], cwd=ws.pristine, timeout=900)


def build(ws: Workspace, project: Path, instrument: bool = True) -> tuple[Path, bool]:
    """Build `project` with the instrumented Vite build. Returns (dist folder, instrumented?)."""
    if BUILDER_SOCKET:
        from . import builder

        return builder.build(ws, project, instrument)
    return build_here(ws, project, instrument)


def build_here(ws: Workspace, project: Path, instrument: bool) -> tuple[Path, bool]:
    nm = project / "node_modules"
    if not nm.exists():
        nm.symlink_to(ws.pristine / "node_modules", target_is_directory=True)
    script = project / "a11ypilot-build.mjs"
    script.unlink(missing_ok=True)  # the project may hold a link by this name
    shutil.copy(BUILD_SCRIPT, script)
    out = project / "a11ypilot-dist"
    args = ["node", str(script.name), str(out)] + ([] if instrument else ["--no-instrument"])
    stdout = _run(args, cwd=project, timeout=300, env={"A11YPILOT_TOOLS": str(BUILD_SCRIPT.parent), "A11YPILOT_ENTRY": ws.entry})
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
