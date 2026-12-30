"""The scanner's only way out to the network: a small SOCKS5 proxy that refuses private addresses.

Checking a URL before the browser opens it is not enough. A public page can redirect to
http://10.0.0.5/, open a WebSocket to it, or answer the second DNS lookup differently from the
first, and Playwright's request routing sees none of those. So Chromium gets no direct
connection at all: it sends every connection (pages, redirects, sockets, workers) here with
the host name unresolved, and this proxy resolves the name, checks every address, and connects
to the address it checked.

It runs in a background thread of the process that owns the browser and listens on loopback.
A second one, in the fix worker, is the build sandbox's only way to download packages (builder.py).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import threading
from collections.abc import Collection

from .config import ALLOWED_PRIVATE_HOSTS
from .safety import UnsafeURL, resolve_public

log = logging.getLogger(__name__)

CONNECT_TIMEOUT_S = 10
OK, FAILED, NOT_ALLOWED, UNREACHABLE = 0, 1, 2, 4  # SOCKS5 reply codes


class NetGuard:
    def __init__(self, unix_path: str | None = None, allowed: Collection[str] | None = None) -> None:
        """Listens on a loopback port, or on the Unix socket `unix_path` for the build sandbox.
        `allowed`: private hosts that may be reached; ALLOWED_PRIVATE_HOSTS unless given."""
        self.unix_path = unix_path
        self.allowed = ALLOWED_PRIVATE_HOSTS if allowed is None else allowed
        # Private hosts the current scan may reach (the verifier's own local server).
        self.extra_hosts: tuple[str, ...] = ()
        # host -> why its last connection failed, so a page error can say what happened.
        self.failures: dict[str, str] = {}
        self.port = 0
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        threading.Thread(target=self._run, name="netguard", daemon=True).start()
        if not self._ready.wait(10):
            raise RuntimeError("the scanner's network guard did not start")

    @property
    def url(self) -> str:
        return f"socks5://127.0.0.1:{self.port}"

    def close(self) -> None:
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        if self.unix_path:
            self._loop.run_until_complete(asyncio.start_unix_server(self._serve, self.unix_path))
        else:
            server = self._loop.run_until_complete(asyncio.start_server(self._serve, "127.0.0.1", 0))
            self.port = server.sockets[0].getsockname()[1]
        self._ready.set()
        self._loop.run_forever()

    async def _connect(self, host: str, port: int):
        if host in self.allowed or host in self.extra_hosts:
            targets = [host]
        else:
            targets = await asyncio.to_thread(resolve_public, host, port)
        error: Exception | None = None
        for target in targets:
            try:
                return await asyncio.wait_for(asyncio.open_connection(target, port), CONNECT_TIMEOUT_S)
            except (OSError, asyncio.TimeoutError) as exc:
                error = exc
        raise error or OSError("no address")

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream = None
        try:
            _, count = await reader.readexactly(2)
            await reader.readexactly(count)
            writer.write(b"\x05\x00")  # no authentication; loopback only
            _, command, _, kind = await reader.readexactly(4)
            if kind == 3:
                host = (await reader.readexactly((await reader.readexactly(1))[0])).decode("ascii", "replace")
            else:
                host = str(ipaddress.ip_address(await reader.readexactly(4 if kind == 1 else 16)))
            port = int.from_bytes(await reader.readexactly(2), "big")
            host = host.lower()

            if len(self.failures) > 1000:
                self.failures.clear()
            code = FAILED
            if command == 1:  # CONNECT is all a browser needs; UDP and BIND are refused
                try:
                    upstream = await self._connect(host, port)
                    code = OK
                except UnsafeURL as exc:
                    code, self.failures[host] = NOT_ALLOWED, str(exc)
                    log.info("refused %s:%s: %s", host, port, exc)
                except (OSError, asyncio.TimeoutError) as exc:
                    code = UNREACHABLE
                    why = ("it refused the connection" if isinstance(exc, ConnectionRefusedError)
                           else "it did not answer in time" if isinstance(exc, TimeoutError)
                           else "the connection failed")
                    self.failures[host] = f"could not connect to {host}: {why}"
            writer.write(bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0]))
            await writer.drain()
            if upstream:
                await asyncio.gather(_pipe(reader, upstream[1]), _pipe(upstream[0], writer))
        except (OSError, EOFError, ValueError, asyncio.IncompleteReadError):
            pass  # the browser went away mid-handshake
        finally:
            for w in (writer, upstream[1] if upstream else None):
                if w is not None:
                    w.close()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (OSError, RuntimeError):
        writer.close()
