# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""The dashboard beside the real controller API, over loopback, with a dummy app."""

from __future__ import annotations

from collections import deque
import http.client
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("zmq")
uvicorn = pytest.importorskip("uvicorn")

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "controller_components"))
sys.path.insert(0, str(ROOT))

from ai_nn_controller import registry
from ai_nn_controller.AicApp import AicApp
from ai_nn_controller.AicController import AicController
from ai_nn_controller.arbitration import CommandArbitrator
from ai_nn_controller.command_receipts import CommandReceiptStore
from ai_nn_controller.decorators.aic_app import aic_app
from ai_nn_controller.managers.AicManager import AicManager
from ai_nn_controller.mcp.tool_registry import MCPToolRegistry
from ai_nn_controller.safety import SafetyPolicyEngine
from ai_nn_controller.server import create_app
from controller_dashboard.poller import Poller
from controller_dashboard.server import DashboardServer
from controller_dashboard.upstream import ControllerReader

READS = re.compile(r"/apps|/metrics|/apps/Dash(Alpha|/Odd name)/(info|measurements|commands)")


class _Pusher:
    def __init__(self):
        self.sent = []

    def send_string(self, message):
        self.sent.append(message)


class _OfflineController(AicController):
    def _run_controller_only(self):
        pass

    def shutdown(self):
        pass


@pytest.fixture
def controller(monkeypatch):
    monkeypatch.setattr(AicManager, "aic_apps", {})
    monkeypatch.setattr(AicManager, "routers", {})
    MCPToolRegistry.clear()
    registry.register_command("DASH_TEST", lambda node_id, value: {"value": value.get("value")},
                              {"properties": {"node_id": {"type": "integer"}}, "required": ["node_id"]})

    @aic_app(name="DashAlpha")
    class Alpha(AicApp):
        aic_app_id = 81
        command_acknowledgments = True
        read_measurements = {3: ["level"], 8: ["level"]}
        control_functions = {8: ["DASH_TEST"]}

    @aic_app(name="Dash/Odd name")
    class Odd(AicApp):
        aic_app_id = 82
        read_measurements = {3: ["level"]}

    made = _OfflineController.__new__(_OfflineController)
    made.aic_app_instances = {"DashAlpha": Alpha(), "Dash/Odd name": Odd()}
    made.app_states = {"DashAlpha": "running", "Dash/Odd name": "stopped"}
    made.command_ack_timeout = 5
    made.command_receipts = CommandReceiptStore(max_entries=10, terminal_ttl=60)
    made.node_capabilities = {8: {"command_acknowledgments": True}}
    made.policy_engine, made.arbitrator = SafetyPolicyEngine(), CommandArbitrator()
    made.command_pusher, made.stop_event = _Pusher(), threading.Event()
    made.message_queue = {3: {"DashAlpha": deque(), "Dash/Odd name": deque()}, 8: {"DashAlpha": deque()}}
    monkeypatch.setattr(AicManager, "controller_instance", made)
    yield made
    MCPToolRegistry.clear()
    registry._command_handlers.pop("DASH_TEST", None)
    registry._command_schemas.pop("DASH_TEST", None)


@pytest.fixture
def api(controller):
    """The unmodified controller application on a loopback port, recording requests."""
    application, seen = create_app(controller), []

    async def recorded(scope, receive, send):
        if scope["type"] == "http":
            seen.append((scope["method"], scope["path"]))
        await application(scope, receive, send)

    server = uvicorn.Server(uvicorn.Config(recorded, host="127.0.0.1", port=0, log_level="critical"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    end = time.monotonic() + 10
    while not server.started and time.monotonic() < end:
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield "http://127.0.0.1:%d" % port, seen
    server.should_exit = True
    thread.join(10)


def call(port, path="/api/snapshot", method="GET", **headers):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, headers={k.replace("_", "-"): v for k, v in headers.items()})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_real_responses_and_no_writes(controller, api):
    url, seen = api
    poller = Poller(ControllerReader(url), pace=0)
    controller.message_queue[3]["DashAlpha"].append({"level": 1.5})
    controller.send_command(8, {"value": 1}, app_name="DashAlpha", command_name="DASH_TEST")
    sent, states = list(controller.command_pusher.sent), dict(controller.app_states)
    poller.check()
    first = poller.snapshot("DashAlpha")
    assert first["connection"]["state"] == "connected" and first["missing"] == [] == first["unsupported"]
    detail = first["detail"]
    assert detail["info"]["acknowledgments"] is True and detail["info"]["reads"] == {"3": ["level"], "8": ["level"]}
    assert [(s["node"], s["kind"]) for s in detail["samples"]] == [("3", "first"), ("8", "empty")]
    assert [(r["node"], r["status"]) for r in detail["receipts"]] == [("8", "pending")]
    assert len(controller.message_queue[3]["DashAlpha"]) == 1, "reading leaves the sample for the app"

    controller.collect_measurements(controller.aic_app_instances["DashAlpha"])
    controller.command_receipts.complete(detail["receipts"][0]["id"], "nacked", "not supported", {})
    poller.check()
    detail = poller.snapshot("DashAlpha")["detail"]
    assert detail["samples"][0]["kind"] == "empty" and detail["samples"][0]["last_seen"]
    assert (detail["receipts"][0]["status"], detail["receipts"][0]["reason"]) == ("nacked", "not supported")

    controller.message_queue[3]["DashAlpha"].append({"level": 2})
    controller.app_states["DashAlpha"] = "paused"
    poller.check()
    assert poller.snapshot("DashAlpha")["detail"]["samples"][0]["kind"] == "held"
    controller.app_states["DashAlpha"] = "running"

    odd = poller.snapshot("Dash/Odd name")["detail"]
    assert odd["info"]["nodes"] == ["3"] and odd["receipts"] == []
    assert {method for method, _ in seen} == {"GET"}
    assert all(READS.fullmatch(path) for _, path in seen), seen
    assert (controller.command_pusher.sent, controller.app_states) == (sent, states)


def test_apps_the_controller_has_not_started(controller, api):
    controller.app_states.clear()
    poller = Poller(ControllerReader(api[0]), pace=0)
    poller.check()
    snapshot = poller.snapshot("DashAlpha")
    assert {a["state"] for a in snapshot["apps"]} == {"not_initialized"}
    assert snapshot["missing"] == []


def test_controller_answers_are_the_same_with_the_dashboard_running(controller, api):
    url, _ = api
    port = int(url.rsplit(":", 1)[1])
    paths = ("/apps", "/apps/DashAlpha/info", "/apps/DashAlpha/state", "/apps/DashAlpha/measurements", "/openapi.json")
    controller.message_queue[3]["DashAlpha"].append({"level": 1})
    before = [call(port, path)[2] for path in paths]
    poller = Poller(ControllerReader(url), pace=0)
    for _ in range(3):
        poller.check()
        assert [call(port, path)[2] for path in paths] == before
    poller.stop()
    assert [call(port, path)[2] for path in paths] == before


@pytest.fixture
def dashboard(api):
    server = DashboardServer(Poller(ControllerReader(api[0]), interval=0.05, pace=0), 0)
    server.start()
    yield server.port
    server.stop()


def test_page_and_snapshot(dashboard):
    status, headers, body = call(dashboard, "/")
    assert status == 200 and b"<title>Controller dashboard</title>" in body
    policy = headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "unsafe" not in policy and "frame-ancestors 'none'" in policy
    assert headers["Cache-Control"] == "no-store" and headers["X-Content-Type-Options"] == "nosniff"
    for path, kind in (("/app.js", "text/javascript"), ("/style.css", "text/css")):
        status, headers, body = call(dashboard, path)
        assert status == 200 and headers["Content-Type"].startswith(kind) and body
    status, headers, body = call(dashboard, "/", "HEAD")
    assert (status, body) == (200, b"") and int(headers["Content-Length"]) > 0
    end = time.monotonic() + 5
    while time.monotonic() < end:
        got = json.loads(call(dashboard, "/api/snapshot?app=Dash%2FOdd%20name")[2])
        if got["connection"]["state"] == "connected" and got["detail"]:
            break
        time.sleep(0.02)
    assert got["detail"]["name"] == "Dash/Odd name"


def test_only_local_reads_are_accepted(dashboard, api):
    for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
        status, headers, _ = call(dashboard, "/api/snapshot", method)
        assert status == 405 and headers["Allow"] == "GET, HEAD"
    for host in ("attacker.example", "attacker.example:80", "127.0.0.1.attacker.example", "0.0.0.0", ""):
        assert call(dashboard, "/api/snapshot", Host=host)[0] == 403, host
    for host in ("localhost:9999", "127.0.0.1", "[::1]:1"):     # as seen through an SSH tunnel
        assert call(dashboard, "/", Host=host)[0] == 200, host
    assert call(dashboard, Sec_Fetch_Site="cross-site")[0] == 403
    assert call(dashboard, Sec_Fetch_Site="same-origin")[0] == 200
    for path in ("/../server.py", "/static/../server.py", "/%2e%2e/server.py", "/server.py",
                 "/apps", "/docs", "/apps/DashAlpha/state"):
        assert call(dashboard, path)[0] == 404, path
    assert {method for method, _ in api[1]} <= {"GET"}


def test_listens_on_loopback_only():
    server = DashboardServer(Poller(ControllerReader("http://127.0.0.1:9"), pace=0), 0)
    try:
        assert server.address[0] == "127.0.0.1"
    finally:
        server.stop()


def run(*arguments):
    return subprocess.Popen([sys.executable, "-m", "controller_dashboard", *arguments], cwd=ROOT,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"})


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_command_starts_and_stops_cleanly(api, number):
    process = run("--controller", api[0], "--port", "0")
    try:
        line = process.stdout.readline()
        port = int(re.search(r"http://127\.0\.0\.1:(\d+)", line).group(1))
        assert call(port, "/")[0] == 200
        second = run("--port", str(port))
        output = second.communicate(timeout=10)[0]
        assert second.returncode == 1 and "Traceback" not in output and str(port) in output
        process.send_signal(number)
        output = process.communicate(timeout=10)[0]
        assert process.returncode == 0 and "Traceback" not in output
    finally:
        process.kill()
        process.wait()


@pytest.mark.parametrize("arguments", [("--host", "0.0.0.0"), ("--controller", "http://user:pw@host"),
                                       ("--port", "70000")])
def test_unsafe_or_wrong_options_are_refused(arguments):
    process = run(*arguments)
    output = process.communicate(timeout=10)[0]
    assert process.returncode == 2 and "Traceback" not in output and "user:pw" not in output
