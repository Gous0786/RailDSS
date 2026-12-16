"""The live demo server (issue #300): a :class:`~raildss_orchestrator.live.LiveSession` over a WebSocket.

    python -m raildss_orchestrator serve --day 2025-08-20 --from 08:00 --speed 60 [--static web/dist]

The standard library only (asyncio streams and RFC 6455 framing), no new dependency. One worker thread owns
the session: it steps the simulated clock (one tick every ``tick_s / speed`` wall seconds, or as fast as the
planning cycles allow), and between ticks it applies the clients' actions in arrival order, so the session is
never touched by two threads. The event loop only moves messages: every client gets ``hello`` on connect, then
every ``tick`` and every ``result``; see :mod:`raildss_orchestrator.live` for the schema.

* ``GET /ws``: the WebSocket.
* ``GET /state``: the last tick as JSON (``curl`` checks); ``GET /hello``: the ``hello`` message.
* ``GET /health``: ``ok``.
* anything else: a file of ``--static`` (the built web UI), ``index.html`` for a directory.

:func:`connect` is a minimal client (the tests and ``live-check`` use it).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import mimetypes
import os
import queue
import socket
import struct
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # RFC 6455 §1.3
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
FIN = 0x80
MASKED = 0x80
LEN_16, LEN_64 = 126, 127
MAX_HEADER = 65536
POLL_S = 0.05  # how often the worker looks for actions while it waits for the next tick


class Session(Protocol):
    """What the server needs of a session (:class:`~raildss_orchestrator.live.LiveSession`)."""

    tick_s: float
    speed: float
    paused: bool

    @property
    def ended(self) -> bool: ...

    def start(self) -> dict[str, Any]: ...

    def step(self) -> dict[str, Any]: ...

    def hello(self) -> dict[str, Any]: ...

    def handle(self, msg: dict[str, Any]) -> dict[str, Any]: ...

    def tick_message(self, record: Any) -> dict[str, Any]: ...


# --------------------------------------------------------------------------- framing (RFC 6455)
def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def frame(payload: bytes, opcode: int = OP_TEXT, mask: bool = False) -> bytes:
    """One final frame; a client masks (RFC 6455 §5.3), a server does not."""
    n = len(payload)
    head = bytes([FIN | opcode])
    bit = MASKED if mask else 0
    if n < LEN_16:
        head += bytes([bit | n])
    elif n < 1 << 16:
        head += bytes([bit | LEN_16]) + struct.pack("!H", n)
    else:
        head += bytes([bit | LEN_64]) + struct.pack("!Q", n)
    if not mask:
        return head + payload
    key = os.urandom(4)
    return head + key + bytes(b ^ key[i % 4] for i, b in enumerate(payload))


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    """The next message: (opcode, payload), continuation frames joined."""
    data = b""
    opcode = OP_CONT
    while True:
        b0, b1 = await reader.readexactly(2)
        n = b1 & 0x7F
        if n == LEN_16:
            (n,) = struct.unpack("!H", await reader.readexactly(2))
        elif n == LEN_64:
            (n,) = struct.unpack("!Q", await reader.readexactly(8))
        key = await reader.readexactly(4) if b1 & MASKED else b""
        payload = await reader.readexactly(n)
        if key:
            payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        op = b0 & 0x0F
        if op >= OP_CLOSE:  # control frames are never fragmented and may come between fragments
            return op, payload
        if op != OP_CONT:
            opcode = op
        data += payload
        if b0 & FIN:
            return opcode, data


# --------------------------------------------------------------------------- the server
class Client:
    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def pump(self) -> None:
        while (data := await self.queue.get()) is not None:
            self.writer.write(data)
            await self.writer.drain()


class LiveServer:
    def __init__(
        self,
        session: Session,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        static: Path | None = None,
        log: Callable[[str], None] = print,
    ) -> None:
        self.session, self.host, self.port, self.static, self.log = session, host, port, static, log
        self.clients: set[Client] = set()
        self.actions: queue.Queue[tuple[dict[str, Any], Client | None]] = queue.Queue()
        self.last: dict[str, Any] | None = None  # the last tick message
        self.hello_doc: dict[str, Any] | None = None
        self.hello_seq = -1
        self.stopping = threading.Event()
        self.ready = threading.Event()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.server: asyncio.Server | None = None
        self._lock = threading.Lock()  # the session's hello is built under it, between ticks

    # ------------------------------------------------------------------ the worker
    def worker(self) -> None:
        """Owns the session: ticks on the clock, applies actions between ticks."""
        s = self.session
        with self._lock:
            self._publish(s.start())
        self.ready.set()
        due = time.monotonic()
        while not self.stopping.is_set():
            self._drain()
            if s.paused or s.ended:
                due = time.monotonic()
                self._wait(POLL_S)
                continue
            if time.monotonic() < due:
                self._wait(min(POLL_S, due - time.monotonic()))
                continue
            with self._lock:
                msg = s.step()
            self._publish(msg)
            # the next tick a clock interval after this one was due; a long cycle is not caught up in a burst
            due = max(due + s.tick_s / s.speed, time.monotonic() - s.tick_s / s.speed)

    def _wait(self, seconds: float) -> None:
        try:
            msg, client = self.actions.get(timeout=max(0.0, seconds))
        except queue.Empty:
            return
        self._apply(msg, client)

    def _drain(self) -> None:
        while True:
            try:
                msg, client = self.actions.get_nowait()
            except queue.Empty:
                return
            self._apply(msg, client)

    def _apply(self, msg: dict[str, Any], client: Client | None) -> None:
        with self._lock:
            result = self.session.handle(msg)
            state = self.session.tick_message(None) if result.get("ok") else None
        self.log(
            f"action {msg.get('action')}: {'ok' if result.get('ok') else 'refused'} "
            f"{result.get('detail', '')}"
        )
        self._publish(result)
        if state is not None:  # the cards, alerts and KPIs as the action left them
            state["seq_note"] = "after action"
            self._publish(state)

    def _publish(self, msg: dict[str, Any]) -> None:
        if msg.get("type") == "tick":
            self.last = msg
        data = frame(json.dumps(msg, separators=(",", ":")).encode())
        if self.loop is not None and not self.loop.is_closed():
            with contextlib.suppress(RuntimeError):  # the loop closed meanwhile: the server has stopped
                self.loop.call_soon_threadsafe(self._broadcast, data)

    def _broadcast(self, data: bytes) -> None:
        for c in list(self.clients):
            c.queue.put_nowait(data)

    def _hello(self) -> dict[str, Any]:
        with self._lock:
            seq = self.last["seq"] if self.last else 0
            if self.hello_doc is None or self.hello_seq != seq:
                self.hello_doc, self.hello_seq = self.session.hello(), seq
            return self.hello_doc

    # ------------------------------------------------------------------ connections
    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            writer.close()
            return
        lines = head.decode("latin-1").split("\r\n")
        request = lines[0].split(" ")
        method, target = (request[0], request[1]) if len(request) > 1 else ("", "/")
        headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)}
        path = urlsplit(target).path
        try:
            if path == "/ws" and headers.get("upgrade", "").lower() == "websocket":
                await self._websocket(reader, writer, headers)
            else:
                await self._http(writer, method, path)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def _http(self, writer: asyncio.StreamWriter, method: str, path: str) -> None:
        if method not in ("GET", "HEAD"):
            return self._respond(writer, 405, b"method not allowed", "text/plain")
        if path == "/health":
            return self._respond(writer, 200, b"ok", "text/plain")
        if path in ("/state", "/hello"):
            loop = asyncio.get_running_loop()
            doc = self.last if path == "/state" else await loop.run_in_executor(None, self._hello)
            return self._respond(writer, 200, json.dumps(doc).encode(), "application/json")
        if self.static is not None:
            root = self.static.resolve()
            file = (root / path.lstrip("/")).resolve()
            if file.is_dir():
                file = file / "index.html"
            if file.is_file() and file.is_relative_to(root):
                kind = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
                return self._respond(writer, 200, file.read_bytes(), kind)
        self._respond(writer, 404, b"not found", "text/plain")

    @staticmethod
    def _respond(writer: asyncio.StreamWriter, code: int, body: bytes, kind: str) -> None:
        reason = {200: "OK", 404: "Not Found", 405: "Method Not Allowed"}.get(code, "")
        writer.write(
            f"HTTP/1.1 {code} {reason}\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n"
            f"Cache-Control: no-store\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n".encode()
            + body
        )

    async def _websocket(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, headers: dict[str, str]
    ) -> None:
        key = headers.get("sec-websocket-key", "")
        writer.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept_key(key)}\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        client = Client(writer)
        hello = await asyncio.get_running_loop().run_in_executor(None, self._hello)
        client.queue.put_nowait(frame(json.dumps(hello, separators=(",", ":")).encode()))
        if self.last is not None:
            client.queue.put_nowait(frame(json.dumps(self.last, separators=(",", ":")).encode()))
        self.clients.add(client)
        pump = asyncio.create_task(client.pump())
        self.log(f"client connected ({len(self.clients)})")
        try:
            while True:
                op, payload = await read_frame(reader)
                if op == OP_CLOSE:
                    writer.write(frame(payload[:2], OP_CLOSE))
                    break
                if op == OP_PING:
                    client.queue.put_nowait(frame(payload, OP_PONG))
                    continue
                if op != OP_TEXT:
                    continue
                try:
                    msg = json.loads(payload)
                except json.JSONDecodeError:
                    client.queue.put_nowait(
                        frame(json.dumps({"type": "error", "detail": "not JSON"}).encode())
                    )
                    continue
                self._client_action(msg, client)
        finally:
            self.clients.discard(client)
            client.queue.put_nowait(None)
            with contextlib.suppress(Exception):
                await pump
            self.log(f"client left ({len(self.clients)})")

    def _client_action(self, msg: Any, client: Client) -> None:
        if not isinstance(msg, dict) or "action" not in msg:
            client.queue.put_nowait(
                frame(json.dumps({"type": "error", "detail": "expected {action}"}).encode())
            )
            return
        self.actions.put((msg, client))

    # ------------------------------------------------------------------ running
    async def serve(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.server = await asyncio.start_server(self.handle, self.host, self.port, limit=MAX_HEADER)
        self.port = self.server.sockets[0].getsockname()[1]
        self.log(f"live demo on http://{self.host}:{self.port}/ (WebSocket /ws)")
        thread = threading.Thread(target=self._guarded_worker, name="live-session", daemon=True)
        thread.start()
        async with self.server:
            while not self.stopping.is_set():
                await asyncio.sleep(POLL_S)

    def _guarded_worker(self) -> None:
        try:
            self.worker()
        except Exception as e:  # the session failed: say so to every client, keep serving the last state
            self.log(f"session failed: {type(e).__name__}: {e}")
            self._publish({"type": "error", "detail": f"session failed: {type(e).__name__}: {e}"})
            self.ready.set()
            raise

    def run_in_thread(self) -> threading.Thread:
        """Serve from a background thread (tests); returns once the port is bound and the session started."""
        bound = threading.Event()

        def main() -> None:
            async def go() -> None:
                task = asyncio.create_task(self.serve())
                while self.server is None and not task.done():
                    await asyncio.sleep(POLL_S)
                bound.set()
                await task

            asyncio.run(go())

        t = threading.Thread(target=main, name="live-server", daemon=True)
        t.start()
        bound.wait()
        self.ready.wait()
        return t

    def stop(self) -> None:
        self.stopping.set()


# --------------------------------------------------------------------------- a minimal client
class Connection:
    """A blocking WebSocket client (tests and ``live-check``)."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = b""

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self) -> dict[str, Any]:
        data = b""
        while True:
            b0, b1 = self._read(2)
            n = b1 & 0x7F
            if n == LEN_16:
                (n,) = struct.unpack("!H", self._read(2))
            elif n == LEN_64:
                (n,) = struct.unpack("!Q", self._read(8))
            payload = self._read(n)
            op = b0 & 0x0F
            if op == OP_CLOSE:
                raise ConnectionError("closed by the server")
            if op >= OP_CLOSE:
                continue
            data += payload
            if b0 & FIN:
                msg: dict[str, Any] = json.loads(data)
                return msg

    def send(self, msg: dict[str, Any]) -> None:
        self.sock.sendall(frame(json.dumps(msg).encode(), mask=True))

    def until(self, test: Callable[[dict[str, Any]], bool], timeout_s: float) -> dict[str, Any]:
        """The first message that passes ``test`` within ``timeout_s``."""
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            self.sock.settimeout(max(POLL_S, end - time.monotonic()))
            try:
                msg = self.recv()
            except TimeoutError:
                break
            if test(msg):
                return msg
        raise TimeoutError("no such message in time")

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.sendall(frame(b"", OP_CLOSE, mask=True))
            self.sock.close()


def connect(url: str, timeout_s: float) -> Connection:
    """Open ``ws://host:port/path``."""
    parts = urlsplit(url)
    sock = socket.create_connection((parts.hostname or "127.0.0.1", parts.port or 80), timeout=timeout_s)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(
        (
            f"GET {parts.path or '/ws'} HTTP/1.1\r\nHost: {parts.netloc}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
    )
    conn = Connection(sock)
    head = b""
    while b"\r\n\r\n" not in head:
        head += conn._read(1)
    status = head.split(b"\r\n", 1)[0]
    if b" 101 " not in status + b" " or accept_key(key).encode() not in head:
        raise ConnectionError(f"no WebSocket: {status.decode('latin-1')}")
    return conn
