"""The build sandbox: project code runs apart from the fix worker, its keys and the network."""

import shutil
import socket
import threading
from pathlib import Path

import pytest

from app import builder, netguard, workspace

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"
needs_node = pytest.mark.skipif(not shutil.which("npm"), reason="needs Node")


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """The real server, on a socket, but in this process and as this user."""
    for name in ("sockets", "build", "work"):
        (tmp_path / name).mkdir()
    server = builder.Server(tmp_path / "sockets" / "builder.sock", tmp_path / "build")
    threading.Thread(target=server.serve, daemon=True).start()
    monkeypatch.setattr(workspace, "BUILDER_SOCKET", str(tmp_path / "sockets" / "builder.sock"))
    monkeypatch.setattr(builder, "_start_egress", lambda folder: None)
    # A copy of the build script, without the Babel that the image installs beside it.
    (tmp_path / "tools").mkdir()
    monkeypatch.setattr(workspace, "BUILD_SCRIPT", Path(shutil.copy(workspace.BUILD_SCRIPT, tmp_path / "tools")))
    yield
    server.sock.close()


def _project(tmp_path, vite: str) -> workspace.Workspace:
    """A project with its own fake Vite, so nothing is downloaded."""
    src = tmp_path / "work" / "0123456789ab" / "src"
    package = src / "node_modules" / "vite"
    package.mkdir(parents=True)
    (src / "package.json").write_text('{"name": "p", "version": "1.0.0"}')
    (package / "package.json").write_text('{"name": "vite", "version": "0.0.0", "type": "module", "main": "index.js"}')
    (package / "index.js").write_text(
        "import fs from 'fs';\nexport const loadConfigFromFile = async () => null, mergeConfig = (a, b) => b;\n"
        "export async function build({ build: { outDir } }) { fs.mkdirSync(outDir);\n" + vite + "\n}")
    return workspace.Workspace(root=src.parent, pristine=src, label="", source={})


@needs_node
def test_a_build_comes_back_without_links_to_this_containers_files(sandbox, tmp_path):
    ws = _project(tmp_path, "fs.mkdirSync(outDir + '/a'); fs.writeFileSync(outDir + '/a/index.html', process.cwd());"
                            "fs.symlinkSync('/etc/passwd', outDir + '/a/secret'); fs.symlinkSync('/etc', outDir + '/etc')")
    workspace.install(ws)
    out, instrumented = workspace.build(ws, workspace.materialise(ws, "verify-1", {}), True)
    assert out == ws.root / "verify-1" / "a11ypilot-dist" and instrumented is False
    assert sorted(str(p.relative_to(out)) for p in out.rglob("*")) == ["a", "a/index.html"]
    # It ran in the sandbox's folder, not in the fix worker's.
    assert (out / "a" / "index.html").read_text() == str(tmp_path / "build" / "run" / "project")


@needs_node
def test_a_project_without_babel_is_tagged_with_ours(sandbox, tmp_path):
    babel = tmp_path / "tools" / "node_modules" / "@babel" / "core"
    babel.mkdir(parents=True)
    (tmp_path / "tools" / "package.json").write_text("{}")
    (babel / "index.js").write_text("module.exports = { types: {} }")
    ws = _project(tmp_path, "")
    workspace.install(ws)
    assert workspace.build(ws, workspace.materialise(ws, "baseline", {}), True)[1] is True
    assert workspace.build(ws, workspace.materialise(ws, "plain", {}), False)[1] is False


@needs_node
@pytest.mark.parametrize("entry, folder", [("/shop", "shop"), ("/shop/cart", "shop"), ("/", ""), ("/shopping", "")])
def test_a_site_scanned_under_its_base_path_is_built_for_it(sandbox, tmp_path, entry, folder):
    ws = _project(tmp_path, "fs.writeFileSync(outDir + '/index.html', base)")
    vite = ws.pristine / "node_modules" / "vite" / "index.js"
    vite.write_text(vite.read_text().replace("async () => null", "async () => ({ config: { base: '/shop/' } })")
                    .replace("build({ build", "build({ base, build").replace("mkdirSync(outDir)", "mkdirSync(outDir, { recursive: true })"))
    workspace.install(ws)
    ws.entry = entry
    out, _ = workspace.build(ws, workspace.materialise(ws, "baseline", {}), True)
    base = f"/{folder}/" if folder else "/"
    assert (out / "index.html").read_text() == base and (out / folder / "index.html").read_text() == base


@needs_node
def test_a_failed_build_reports_its_output_and_the_sandbox_goes_on(sandbox, tmp_path):
    ws = _project(tmp_path, "throw new Error('no such module: x')")
    workspace.install(ws)
    for _ in range(2):
        with pytest.raises(workspace.WorkspaceError, match="failed") as exc:
            workspace.build(ws, workspace.materialise(ws, "verify-1", {}), True)
        assert "no such module: x" in exc.value.output


@needs_node
def test_a_build_never_uses_another_runs_dependencies(sandbox, tmp_path):
    ws = _project(tmp_path, "")
    workspace.install(ws)
    other = workspace.Workspace(root=tmp_path / "work" / "ba9876543210", pristine=ws.pristine, label="", source={})
    with pytest.raises(workspace.WorkspaceError, match="restarted"):
        workspace.build(other, ws.pristine, True)


def test_a_missing_sandbox_fails_the_run_and_never_builds_here(tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "START_WAIT_S", 0)
    monkeypatch.setattr(builder, "_start_egress", lambda folder: None)
    monkeypatch.setattr(workspace, "BUILDER_SOCKET", str(tmp_path / "builder.sock"))
    monkeypatch.setattr(workspace, "_run", lambda *a, **k: pytest.fail("project code ran in the fix worker"))
    ws = _project(tmp_path, "")
    for step in (lambda: workspace.install(ws), lambda: workspace.build(ws, ws.pristine)):
        with pytest.raises(workspace.WorkspaceError, match="not running"):
            step()


def test_the_sandboxs_way_out_refuses_private_hosts_even_the_sample_site(tmp_path, monkeypatch):
    monkeypatch.setattr(netguard, "ALLOWED_PRIVATE_HOSTS", {"127.0.0.1"})
    inside = socket.create_server(("127.0.0.1", 0))
    port = inside.getsockname()[1]

    def ask(guard) -> int:
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(guard.unix_path)
            s.sendall(b"\x05\x01\x00")
            assert s.recv(2) == b"\x05\x00"
            s.sendall(b"\x05\x01\x00\x01\x7f\x00\x00\x01" + port.to_bytes(2, "big"))
            return s.recv(10)[1]

    strict = netguard.NetGuard(unix_path=str(tmp_path / "a.sock"), allowed=())
    scanner = netguard.NetGuard(unix_path=str(tmp_path / "b.sock"))
    assert ask(strict) == netguard.NOT_ALLOWED
    assert ask(scanner) == netguard.OK  # the same request passes where the host is allowed
    for guard in (strict, scanner):
        guard.close()


def test_leftovers_are_only_killed_inside_the_container(monkeypatch):
    killed = []
    monkeypatch.setattr(builder.os, "kill", lambda *a: killed.append(a))
    monkeypatch.setattr(builder.os, "getpid", lambda: 4242)
    assert builder._kill_others() is False and killed == []
    monkeypatch.setattr(builder.os, "getpid", lambda: 1)
    assert builder._kill_others() is True and killed == [(-1, builder.signal.SIGKILL)]


@pytest.mark.skipif(not COMPOSE.exists(), reason="needs the repository")
def test_the_compose_file_keeps_the_sandbox_apart():
    yaml = pytest.importorskip("yaml")
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    box = services["builder"]
    assert box["network_mode"] == "none" and "env_file" not in box and "environment" not in box
    assert box["cap_drop"] == ["ALL"] and box["read_only"] is True
    assert box["volumes"] == ["sandbox:/sandbox", "builds:/build"]
    assert services["remediator"]["environment"]["BUILDER_SOCKET"] == "/sandbox/builder.sock"
    assert [n for n, s in services.items() if "sandbox:/sandbox" in s.get("volumes", [])] == ["remediator", "builder"]
