"""The build sandbox: installs and builds the project under repair in a container with no network.

Installing and building a project runs its code. In the fix worker's container that code could
open the database and the job queue, change files of other runs, and reach machines on the host's
network. So it runs in a separate container (service "builder") that has no network interface, no
keys and none of the stack's data. Two Unix sockets in a shared folder are the only connections:

- builder.sock: the fix worker sends the source as a tar and gets the built site back as a tar.
- egress.sock: downloads from the npm registry go through the fix worker's network guard, which
  refuses private addresses (netguard.py).

The server runs as root with few capabilities so that project code can run as another user, which
can neither open the sockets nor touch the server. Whatever a step leaves running is killed when it
ends, and each new run wipes the last one's files; only the npm download cache is kept.

    python -s -m app.builder        # the container's command
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import socket
import struct
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from . import workspace
from .workspace import Workspace, WorkspaceError

log = logging.getLogger(__name__)

MAX_HEADER = 1 << 20
MAX_TAR = 1 << 30
MAX_OUTPUT = 200_000  # characters of build output sent back with an error
START_WAIT_S = 30
PROXY_PORT = 1080


# ---------------------------------------------------------------- messages: header, then a tar


def _send(sock: socket.socket, header: dict, tar=None) -> None:
    size = tar.seek(0, os.SEEK_END) if tar else 0
    if size > MAX_TAR:
        raise WorkspaceError("the project is too large to build here")
    body = json.dumps(header).encode()
    sock.sendall(struct.pack(">IQ", len(body), size) + body)
    if tar:
        tar.seek(0)
        sock.sendfile(tar)


def _read(sock: socket.socket, size: int, out) -> None:
    while size:
        data = sock.recv(min(size, 1 << 20))
        if not data:
            raise ConnectionError("the connection was closed early")
        out.write(data)
        size -= len(data)


def _receive(sock: socket.socket) -> tuple[dict, object]:
    """Returns (header, tar file). The caller closes the file."""
    with tempfile.SpooledTemporaryFile() as head:
        _read(sock, 12, head)
        head.seek(0)
        length, size = struct.unpack(">IQ", head.read())
    if length > MAX_HEADER or size > MAX_TAR:
        raise WorkspaceError("the build sandbox message is too large")
    with tempfile.SpooledTemporaryFile() as head:
        _read(sock, length, head)
        head.seek(0)
        header = json.loads(head.read())
    tar = tempfile.TemporaryFile()
    try:
        _read(sock, size, tar)
    except BaseException:
        tar.close()
        raise
    tar.seek(0)
    return header, tar


def _pack(folder: Path):
    out = tempfile.TemporaryFile()
    with tarfile.open(fileobj=out, mode="w") as tar:
        tar.add(folder, arcname=".")
    return out


# ---------------------------------------------------------------- the fix worker's side


_egress = None
_egress_lock = threading.Lock()


def _start_egress(folder: Path) -> None:
    global _egress
    from .netguard import NetGuard

    with _egress_lock:
        if _egress is None:
            # Not even the sample site is allowed here: project code has no business on our network.
            _egress = NetGuard(unix_path=str(folder / "egress.sock"), allowed=())


def _call(header: dict, folder: Path, timeout: int) -> tuple[dict, object]:
    path = Path(workspace.BUILDER_SOCKET)
    _start_egress(path.parent)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        deadline = time.monotonic() + START_WAIT_S
        while True:
            try:
                sock.connect(str(path))
                break
            except OSError as exc:
                if time.monotonic() > deadline:
                    raise WorkspaceError("the build sandbox is not running") from exc
                time.sleep(0.5)
        sock.settimeout(timeout)
        try:
            with _pack(folder) as tar:
                _send(sock, header, tar)
            reply, tar = _receive(sock)
        except (OSError, ValueError, struct.error) as exc:
            raise WorkspaceError("the build sandbox stopped answering") from exc
    if "error" in reply:
        tar.close()
        raise WorkspaceError(str(reply["error"]), str(reply.get("output", "")))
    return reply, tar


def _checkout(ws: Workspace) -> Path:
    """The whole source tree: for a project in a repository's subfolder, the repository."""
    return ws.root / ws.pristine.relative_to(ws.root).parts[0]


def install(ws: Workspace) -> None:
    top = _checkout(ws)
    header = {"op": "install", "run": ws.root.name, "project": str(ws.pristine.relative_to(top))}
    _call(header, top, timeout=960)[1].close()


def _plain_files(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
    """Built sites are files and folders. Links could point at this container's own files."""
    if not (member.isdir() or member.isreg()) or member.issparse():
        return None
    return tarfile.data_filter(member, dest)


def build(ws: Workspace, project: Path, instrument: bool) -> tuple[Path, bool]:
    reply, tar = _call({"op": "build", "run": ws.root.name, "instrument": instrument,
                        "entry": ws.entry}, project, timeout=360)
    out = project / "a11ypilot-dist"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    try:
        with tar, tarfile.open(fileobj=tar) as archive:
            archive.extractall(out, filter=_plain_files)
    except (tarfile.TarError, OSError) as exc:
        raise WorkspaceError("the build sandbox returned a site that cannot be unpacked") from exc
    return out, bool(reply.get("instrumented"))


# ---------------------------------------------------------------- the sandbox's side


class Server:
    def __init__(self, path: Path, root: Path):
        self.root = root
        self.ws: Workspace | None = None
        self.lock = threading.Lock()
        path.unlink(missing_ok=True)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(path))
        path.chmod(0o660)
        if os.getuid() == 0:
            os.chown(path, -1, path.parent.stat().st_gid)
        self.sock.listen()

    def serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return  # closed
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            try:
                header, tar = _receive(conn)
                with tar:
                    _kill_others()  # ends a job whose caller has given up
                    with self.lock:
                        reply, result = self._run(header, tar)
                try:
                    _send(conn, reply, result)
                finally:
                    if result:
                        result.close()
            except WorkspaceError as exc:
                _send(conn, {"error": str(exc), "output": exc.output[-MAX_OUTPUT:]})
            except Exception as exc:  # noqa: BLE001 - one bad job must not end the server
                log.exception("sandbox job failed")
                try:
                    _send(conn, {"error": f"the build sandbox failed ({type(exc).__name__})"})
                except OSError:
                    pass

    def _run(self, header: dict, tar) -> tuple[dict, object]:
        run = self.root / "run"
        if header["op"] == "install":
            self.ws = None
            shutil.rmtree(run, ignore_errors=True)
            _unpack(tar, run / "src")
            ws = Workspace(root=run, pristine=run / "src" / header["project"], label=header["run"], source={})
            _project_code(workspace.install_here, ws)
            self.ws = ws
            return {}, None
        if self.ws is None or self.ws.label != header["run"]:
            raise WorkspaceError("the build sandbox was restarted during this run; start the run again")
        project = run / "project"
        shutil.rmtree(project, ignore_errors=True)
        _unpack(tar, project)
        self.ws.entry = header["entry"]
        out, instrumented = _project_code(workspace.build_here, self.ws, project, header["instrument"])
        return {"instrumented": instrumented}, _pack(out)


def _unpack(tar, dest: Path) -> None:
    def owned(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
        member = tarfile.tar_filter(member, path)  # keeps the project's own links
        return member.replace(uid=workspace.RUN_AS, gid=workspace.RUN_AS, uname="", gname="", deep=False) \
            if member and workspace.RUN_AS is not None else member

    dest.mkdir(parents=True)
    with tarfile.open(fileobj=tar) as archive:
        archive.extractall(dest, filter=owned)
    if workspace.RUN_AS is not None:
        os.chown(dest, workspace.RUN_AS, workspace.RUN_AS)


def _project_code(step, *args):
    """Run one step, then end everything it left running: this server handles the project's files
    as root next, and a process still changing them could redirect it."""
    try:
        return step(*args)
    finally:
        if _kill_others():
            try:
                while True:
                    os.wait()  # orphans become children of the first process
            except ChildProcessError:
                pass


def _kill_others() -> bool:
    """Kill every other process. Only as the container's first process: anywhere else, -1 would
    be the whole machine."""
    if os.getpid() != 1:
        return False
    try:
        os.kill(-1, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return True


def _forward(egress: Path) -> None:
    """npm needs a TCP proxy address: 127.0.0.1:1080 here leads to the guard behind egress.sock."""
    import asyncio

    from .netguard import _pipe

    async def handle(reader, writer) -> None:
        try:
            up_reader, up_writer = await asyncio.open_unix_connection(str(egress))
        except OSError:
            writer.close()
            return
        await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
        for w in (writer, up_writer):
            w.close()

    async def main() -> None:
        async with await asyncio.start_server(handle, "127.0.0.1", PROXY_PORT) as server:
            await server.serve_forever()

    asyncio.run(main())


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    root = Path("/build")
    tempfile.tempdir = str(root)  # /tmp is memory
    home, cache = root / "home", root / "_npm-cache"
    workspace.RUN_AS = 65534  # nobody
    for folder in (home, cache):
        folder.mkdir(exist_ok=True)
        os.chown(folder, workspace.RUN_AS, workspace.RUN_AS)
    workspace.NPM_CACHE = str(cache)
    proxy = f"socks5h://127.0.0.1:{PROXY_PORT}"
    os.environ.update(HOME=str(home), HTTPS_PROXY=proxy, HTTP_PROXY=proxy, https_proxy=proxy, http_proxy=proxy)
    path = Path(os.getenv("BUILDER_SOCKET", "/sandbox/builder.sock"))
    threading.Thread(target=_forward, args=(path.parent / "egress.sock",), daemon=True).start()
    log.info("build sandbox ready")
    Server(path, root).serve()


if __name__ == "__main__":
    main()
