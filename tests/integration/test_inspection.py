"""Inspection contracts use the same generator and JSON-RPC router as the fixture."""

import asyncio
from dataclasses import replace
import json

import pytest
from fastapi.testclient import TestClient

from ai_nn_controller.mcp.tool_registry import MCPToolRegistry
from inspection_fixture import fixture


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(MCPToolRegistry, "_tools", {})
    with TestClient(fixture()) as client:
        yield client


READ = {"name": "Synthetic_get_measurements", "arguments": {"node_id": 3}}


@pytest.mark.parametrize("params", [
    dict(READ, arguments={}), dict(READ, arguments={"node_id": 4}),
    dict(READ, arguments={"node_id": 3.0}), dict(READ, arguments={"node_id": 3, "all": True}),
    dict(READ, name="Synthetic_get_measurements_more"), dict(READ, name="Synthetic_set_state"),
])
def test_server_enforces_scope(server, params):
    assert server.post("/mcp/message", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params,
    }).status_code == 403
    assert server.post("/mcp/tools/call", json=params).status_code == 404


@pytest.mark.parametrize("fault", [
    None, "schema", "similar", "duplicate", "id", "server", "error", "all",
    "node", "extra", "stale", "nonfinite", "unavailable", "timeout",
])
def test_scoped_read(server, fault):
    from agentic_orchestrator import inspection, mcp

    calls = []

    async def exchange(message):
        method = message["method"]
        calls.append(method)
        if fault == "timeout":
            await asyncio.sleep(10)
        if fault == "unavailable":
            raise ConnectionRefusedError
        response = server.post("/mcp/message", json=message).json()
        result = response.get("result")
        if method == "initialize":
            if fault == "id":
                response["id"] = True
            if fault == "server":
                result["serverInfo"]["name"] = "other"
        if method == "tools/list":
            tools = result["tools"]
            if fault == "schema":
                tools[0]["inputSchema"]["properties"]["node_id"]["enum"].append(4)
            if fault == "similar":
                tools[0]["name"] += "_more"
            if fault == "duplicate":
                tools.append(tools[0])
        if method == "tools/call":
            assert message["params"] == READ
            part = result["content"][0]
            payload = json.loads(part["text"])
            data = payload["result"]
            if fault == "error":
                data["error"] = "unavailable"
            if fault == "node":
                data["node_id"] = 4
            if fault == "all":
                del data["node_id"]
            if fault == "extra":
                data["measurements"]["secret"] = 1
            if fault == "stale":
                data["measurements"]["observed_at"] = 1
            if fault == "nonfinite":
                data["measurements"]["gain"] = float("nan")
            part["text"] = json.dumps(payload)
        return response

    event = asyncio.run(mcp.read(exchange, timeout=0.1 if fault == "timeout" else 2))
    if fault is None:
        assert event.gain == 4 and event.source == READ["name"]
        assert event.environment == "synthetic" and event.identity == "node:3"
        assert calls == ["initialize", "initialized", "tools/list", "tools/call"]
    elif fault == "stale":
        assert inspection.Intake().offer(event) == "stale"
    else:
        assert event is None
        if fault in {"schema", "similar", "duplicate", "id", "server"}:
            assert "tools/call" not in calls
        assert calls.count("initialize") == (2 if fault in {"unavailable", "timeout"} else 1)


def test_retry_rediscovers_and_cancellation_propagates(server):
    from agentic_orchestrator import mcp

    calls = []

    async def exchange(message):
        method = message["method"]
        calls.append(method)
        if method == "tools/call":
            raise ConnectionResetError
        if method == "tools/list" and calls.count(method) == 2:
            return dict(jsonrpc="2.0", id=message["id"], result={"tools": []})
        return server.post("/mcp/message", json=message).json()

    assert asyncio.run(mcp.read(exchange)) is None
    assert calls.count("tools/list") == 2 and calls.count("tools/call") == 1

    async def cancel(message):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(mcp.read(cancel))


def test_pressure_and_age():
    from agentic_orchestrator.inspection import Event, Intake

    q = Intake(lambda: 100)
    e = Event("telemetry", "app", "synthetic", "node:3", 98, 4)
    for bad in [None, replace(e, kind="command"), replace(e, gain=True),
                replace(e, observed_at=101), replace(e, source="")]:
        with pytest.raises(ValueError):
            q.offer(bad)
    assert q.offer(e) == "queued"
    assert q.offer(e) == "duplicate"
    assert q.offer(replace(e, observed_at=99)) == "coalesced"
    for other in [replace(e, environment="other"), replace(e, source="other"),
                  replace(e, identity="node:4")]:
        assert q.offer(other) == "queued"
    assert q.pending == 4
    for i in range(500):
        q.offer(replace(e, identity=f"id{i}"))
    assert q.pending == 32
    assert q.offer(replace(e, kind="revoked", gain=None)) == "queued"
    assert q.take().kind == "revoked"
    assert q.offer(e) == "withheld"
    q.clock = lambda: 200
    assert q.take() is None and q.pending == 0


def test_critical_overflow_fails_closed():
    from agentic_orchestrator.inspection import Event, Intake

    q = Intake(lambda: 100)
    for i in range(32):
        e = Event("expired", "app", "test", str(i), 1)
        assert q.offer(e) == "queued"
    assert q.offer(replace(e, kind="cancelled")) == "degraded"
    assert q.degraded and q.offer(Event("telemetry", "app", "test", "x", 100, 1)) == "withheld"
    assert q.take().kind == "expired"


def test_goal_projection_never_commits_expiry(tmp_path):
    from datetime import datetime, timedelta, timezone
    from agentic_orchestrator.goals import Proposal
    from agentic_orchestrator.storage import FileStore, PersistentGoalBook
    from agentic_orchestrator.inspection import Intake, snapshot

    now = datetime.now(timezone.utc)
    book = PersistentGoalBook(lambda: now, {"a": ("operator", {("test", "n")})},
                              FileStore(tmp_path))
    goal = Proposal("g", "a", "operator", "test", "n", "Review", ("Hold",),
                    1, 1, 30, now, now + timedelta(seconds=1), "v1", "c", "l", "active")
    book.create("a", goal, "r")
    before = (tmp_path / "goals.json").read_bytes()
    now += timedelta(seconds=2)
    q = Intake(now.timestamp)
    result = snapshot(book, q)
    assert result["goals"][0]["reason"] == "expired"
    assert result["goals"][0]["revision"] == 1
    assert result == snapshot(book, q)
    assert (tmp_path / "goals.json").read_bytes() == before


def test_local_entry_point():
    from pathlib import Path
    import socket
    import subprocess
    import sys

    main = Path(__file__).resolve().parents[2] / "agentic_orchestrator/main.py"
    for enabled in ["false", "true"]:
        with subprocess.Popen(
            [sys.executable, "-I", "-S", str(main)],
            env={"AGENTIC_ORCHESTRATOR_ENABLED": "true", "AGENTIC_INSPECTION": enabled},
            stdout=subprocess.PIPE,
        ) as process:
            try:
                assert b"observe-only" in process.stdout.readline()
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(2)
                    address = f"\0agentic_orchestrator.inspection.{process.pid}"
                    if enabled == "false":
                        with pytest.raises(ConnectionRefusedError):
                            sock.connect(address)
                    else:
                        sock.connect(address)
                        assert json.load(sock.makefile())["mode"] == "observe-only"
            finally:
                process.terminate()
                assert process.wait(timeout=3) == 0


def test_async_intake_prioritizes_terminal_and_limits_history():
    from agentic_orchestrator.inspection import Event, Intake, snapshot

    async def consume():
        q = Intake(lambda: 100)
        event = Event("telemetry", "app", "test", "n", 100, 2)
        waiting = asyncio.create_task(q.receive())
        await asyncio.sleep(0)
        q.offer(event)
        q.offer(replace(event, kind="cancelled", gain=None))
        assert (await asyncio.wait_for(waiting, 1)).kind == "cancelled"
        assert q.pending == 0
        for i in range(100):
            item = replace(event, identity=str(i))
            assert q.offer(item) == "queued"
            assert await q.receive() == item
            assert q.offer(item) == "duplicate"
        assert len(q._latest) == 32
        q.clock = lambda: 106
        assert snapshot(None, q)["reason"] == "stale"

    asyncio.run(consume())


@pytest.mark.parametrize("fault", [None, "missing", "environment_id", "environment_type", "source_id"])
def test_fixture_attribution(server, fault):
    from agentic_orchestrator import mcp

    async def exchange(message):
        reply = server.post("/mcp/message", json=message).json()
        if message["method"] == "tools/call" and fault:
            part = reply["result"]["content"][0]
            payload = json.loads(part["text"])
            values = payload["result"]["measurements"]
            if fault == "missing":
                values.pop("source_ref", None)
            else:
                values[fault] = "physical"
            part["text"] = json.dumps(payload)
        return reply

    event = asyncio.run(mcp.read(exchange))
    if fault:
        assert event is None
    else:
        assert event.evidence.environment_id == "synthetic-fixture"
        assert event.evidence.source_ref and event.evidence.correlation_id is None
