"""The live demo server's protocol on a scripted session (issue #300): handshake, hello, ticks, actions."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from raildss_orchestrator.serve import OP_PING, LiveServer, accept_key, connect, frame


class FakeSession:
    tick_s = 60.0

    def __init__(self) -> None:
        self.speed = 600.0  # a tick every 0.1 s
        self.paused = False
        self.now_s = 8 * 3600.0
        self.seq = 0
        self.actions: list[dict[str, Any]] = []

    @property
    def ended(self) -> bool:
        return self.now_s >= 9 * 3600.0

    def start(self) -> dict[str, Any]:
        return self.tick_message(None)

    def step(self) -> dict[str, Any]:
        self.now_s += self.tick_s
        return self.tick_message(None)

    def tick_message(self, record: Any) -> dict[str, Any]:
        self.seq += 1
        return {"type": "tick", "seq": self.seq, "now_s": self.now_s, "paused": self.paused, "kpis": {}}

    def hello(self) -> dict[str, Any]:
        return {"type": "hello", "schema": 1, "session": {"now_s": self.now_s}, "doc": {"trains": []}}

    def handle(self, msg: dict[str, Any]) -> dict[str, Any]:
        self.actions.append(msg)
        if msg["action"] == "pause":
            self.paused = True
        if msg["action"] == "resume":
            self.paused = False
        ok = msg["action"] in ("pause", "resume", "accept")
        return {"type": "result", "action": msg["action"], "ok": ok, "detail": "done" if ok else "no"}


@pytest.fixture()
def server(tmp_path: Path) -> Iterator[LiveServer]:
    (tmp_path / "index.html").write_text("<html>live</html>", encoding="utf-8")
    (tmp_path.parent / "secret.txt").write_text("no", encoding="utf-8")
    srv = LiveServer(FakeSession(), port=0, static=tmp_path, log=lambda _: None)
    srv.run_in_thread()
    yield srv
    srv.stop()


def _get(srv: LiveServer, path: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}{path}", timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def test_accept_key_is_rfc_6455() -> None:
    """The handshake browsers check: the example of RFC 6455 §1.3."""
    assert accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def test_hello_then_ticks(server: LiveServer) -> None:
    conn = connect(f"ws://127.0.0.1:{server.port}/ws", 10)
    hello = conn.recv()
    assert hello["type"] == "hello" and hello["schema"] == 1
    seqs = [conn.until(lambda m: m["type"] == "tick", 10)["seq"] for _ in range(3)]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    conn.close()


def test_actions_get_a_result_and_the_state_after(server: LiveServer) -> None:
    conn = connect(f"ws://127.0.0.1:{server.port}/ws", 10)
    conn.send({"action": "accept", "rec_id": "REC-0001"})
    result = conn.until(lambda m: m["type"] == "result", 10)
    assert result["ok"] and result["action"] == "accept"
    after = conn.until(lambda m: m["type"] == "tick", 10)
    assert after.get("seq_note") == "after action"
    conn.send({"action": "nonsense"})
    assert not conn.until(lambda m: m["type"] == "result", 10)["ok"]
    conn.send({"no": "action"})  # type: ignore[dict-item]
    assert conn.until(lambda m: m["type"] == "error", 10)["detail"] == "expected {action}"
    conn.close()


def test_pause_stops_the_clock(server: LiveServer) -> None:
    conn = connect(f"ws://127.0.0.1:{server.port}/ws", 10)
    conn.send({"action": "pause"})
    conn.until(lambda m: m["type"] == "result" and m["action"] == "pause", 10)
    seq = conn.until(lambda m: m["type"] == "tick", 10)["seq"]
    with pytest.raises(TimeoutError):
        conn.until(lambda m: m["type"] == "tick" and m["seq"] > seq, 1)
    conn.send({"action": "resume"})
    assert conn.until(lambda m: m["type"] == "tick" and m["seq"] > seq, 10)["paused"] is False
    conn.close()


def test_ping_is_answered(server: LiveServer) -> None:
    conn = connect(f"ws://127.0.0.1:{server.port}/ws", 10)
    conn.recv()  # hello
    conn.sock.sendall(frame(b"hi", OP_PING, mask=True))
    conn.send({"action": "accept"})
    assert conn.until(lambda m: m["type"] == "result", 10)["ok"]  # the connection survived the ping
    conn.close()


def test_http_endpoints_and_static_files(server: LiveServer) -> None:
    assert _get(server, "/health") == (200, b"ok")
    code, body = _get(server, "/state")
    assert code == 200 and json.loads(body)["type"] == "tick"
    code, body = _get(server, "/hello")
    assert code == 200 and json.loads(body)["type"] == "hello"
    assert _get(server, "/") == (200, b"<html>live</html>")
    assert _get(server, "/../secret.txt")[0] == 404  # nothing outside --static
    assert _get(server, "/missing.js")[0] == 404
