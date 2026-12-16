"""A scripted live demo session on a real day (issue #300): start, a card appears, accept, the order is
executed (issued and acknowledged by the station master), the KPIs update; reject, inject, the server."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from typing import Any

import pytest

from raildss_hitl.lifecycle import Status
from raildss_orchestrator.live import LiveSession
from raildss_orchestrator.serve import LiveServer, connect
from raildss_twin import run

DAY = dt.date(2025, 8, 20)
FROM_S = 8 * 3600.0
TO_S = 9 * 3600.0
MAX_TICKS = 30
TIMEOUT_S = 900.0


def _open(msg: dict[str, Any]) -> list[dict[str, Any]]:
    return [o for c in msg["cards"] for o in c["options"] if o["live"]["status"] == "PRESENTED"]


def _status(msg: dict[str, Any], rec_id: str) -> str | None:
    return next((o["live"]["status"] for c in msg["cards"] for o in c["options"] if o["id"] == rec_id), None)


@pytest.fixture(scope="module")
def session() -> LiveSession:
    return LiveSession(run.load_world(), DAY, from_s=FROM_S, to_s=TO_S)


def test_session_accept_executes_and_kpis_update(session: LiveSession) -> None:
    msg = session.start()
    assert msg["type"] == "tick" and msg["now_s"] == FROM_S
    assert msg["positions"], "trains are running at the start"
    assert any(msg["points"].values()), "the actual lines so far are sent"
    for _ in range(MAX_TICKS):
        if _open(msg):
            break
        msg = session.step()
    assert _open(msg), "the DSS presents a recommendation"
    assert session.paused and msg["paused_for"], "the clock waits for the controller on a new decision"
    msg = session.step()  # the controller takes a while: the state moves on before the accept
    options = _open(msg)
    assert options, "the recommendation stays open"
    option = options[0]
    assert option["verification"]["status"] == "PASS"
    assert option["orders"] and option["order_groups"]
    before = msg["kpis"]

    result = session.handle({"action": "accept", "rec_id": option["id"]})
    assert result["ok"], result
    assert result["status"] == str(Status.ORDER_ISSUED) and result["orders"]
    waiting = session.waiting
    assert session.paused == bool(waiting), "the clock waits for the next new decision, or runs on"
    session.handle({"action": "resume"})
    assert not session.paused and not session.waiting

    for _ in range(MAX_TICKS):
        msg = session.step()
        if _status(msg, option["id"]) in (Status.ACKNOWLEDGED, Status.EXECUTING, Status.COMPLETED):
            break
    assert _status(msg, option["id"]) in (Status.ACKNOWLEDGED, Status.EXECUTING, Status.COMPLETED)
    kpis = msg["kpis"]
    assert kpis["accepted"] == before["accepted"] + 1
    assert kpis["orders_issued"] >= len(result["orders"]) > before["orders_issued"]
    assert kpis["orders_acknowledged"] >= len(result["orders"])
    assert kpis["now_s"] > before["now_s"]
    texts = [e["text"] for e in msg["events"]]
    assert texts == [] or all(isinstance(t, str) for t in texts)
    card = next(c for c in msg["cards"] if any(o["id"] == option["id"] for o in c["options"]))
    assert card["live"]["status"] in ("acknowledged", "executing", "completed")


def test_session_reject_inject_and_refusals(session: LiveSession) -> None:
    msg = session.tick_message(None)
    for _ in range(MAX_TICKS):
        if _open(msg):
            break
        msg = session.step()
    rec_id = _open(msg)[0]["id"]
    assert not session.handle({"action": "reject", "rec_id": rec_id, "reason_code": "NOPE"})["ok"]
    rejected = session.handle({"action": "reject", "rec_id": rec_id, "reason_code": "PRIORITY_INSTRUCTION"})
    assert rejected["ok"] and rejected["rec_ids"] == [rec_id]
    assert _status(session.tick_message(None), rec_id) == str(Status.REJECTED)
    assert not session.handle({"action": "accept", "rec_id": rec_id})["ok"]  # rejected: not accepted

    options = session.inject_options()
    block = options["blocks"][0]
    injected = session.handle(
        {"action": "inject", "kind": "tsr", "block_id": block["id"], "duration_min": 30}
    )
    assert injected["ok"], injected
    assert injected["incident"]["type"] == "tsr" and injected["incident"]["km_from"] is not None
    assert not session.handle({"action": "inject", "kind": "tsr", "block_id": "NOWHERE"})["ok"]
    assert not session.handle({"action": "inject", "kind": "flood"})["ok"]
    msg = session.step()
    assert [d["id"] for d in msg["disruptions"]] == [injected["incident"]["id"]]
    assert msg["kpis"]["incidents"] == 1

    assert session.handle({"action": "speed", "speed": 120})["speed"] == 120
    assert not session.handle({"action": "speed", "speed": -1})["ok"]
    doc = session.hello()["doc"]
    assert doc["format"] == "raildss-chart" and doc["trains"] and doc["stations"] and doc["mimic"]
    assert doc["disruptions"] and doc["live"] is True


@pytest.fixture(scope="module")
def served() -> Iterator[LiveServer]:
    s = LiveSession(run.load_world(), DAY, from_s=FROM_S, to_s=TO_S, speed=600)
    srv = LiveServer(s, port=0, log=lambda _: None)
    srv.run_in_thread()
    yield srv
    srv.stop()


def test_server_end_to_end(served: LiveServer) -> None:
    conn = connect(f"ws://127.0.0.1:{served.port}/ws", TIMEOUT_S)
    hello = conn.until(lambda m: m["type"] == "hello", TIMEOUT_S)
    assert hello["session"]["day"] == DAY.isoformat() and hello["doc"]["trains"]
    tick = conn.until(lambda m: m["type"] == "tick" and bool(_open(m)), TIMEOUT_S)
    rec_id = _open(tick)[0]["id"]
    conn.send({"action": "accept", "rec_id": rec_id})
    result = conn.until(lambda m: m["type"] == "result" and m["action"] == "accept", TIMEOUT_S)
    assert result["ok"], result
    conn.send({"action": "resume"})  # the clock may still wait for the other new decisions' cards
    done = conn.until(
        lambda m: m["type"] == "tick" and _status(m, rec_id) in (Status.ACKNOWLEDGED, Status.EXECUTING),
        TIMEOUT_S,
    )
    assert done["kpis"]["orders_acknowledged"] >= 1
    conn.close()
