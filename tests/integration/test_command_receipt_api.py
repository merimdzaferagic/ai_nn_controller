# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""REST, MCP, and callback views of the same command receipt."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import threading

import pytest


pytest.importorskip("fastapi")
pytest.importorskip("httpx")
pytest.importorskip("zmq")
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "controller_components"))

from ai_nn_controller import registry
from ai_nn_controller.AicApp import AicApp
from ai_nn_controller.AicController import AicController
from ai_nn_controller.arbitration import CommandArbitrator
from ai_nn_controller.command_receipts import CommandReceiptStore
from ai_nn_controller.command_results import CommandResult
from ai_nn_controller.decorators.aic_app import aic_app
from ai_nn_controller.managers.AicManager import AicManager
from ai_nn_controller.mcp.tool_registry import MCPToolRegistry
from ai_nn_controller.protocol import decode_message
from ai_nn_controller.safety import SafetyPolicyEngine
from ai_nn_controller.server import create_app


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
def receipt_app(monkeypatch):
    monkeypatch.setattr(AicManager, "aic_apps", {})
    monkeypatch.setattr(AicManager, "routers", {})
    MCPToolRegistry.clear()
    registry.register_command(
        "RECEIPT_TEST", lambda node_id, value: {"value": value.get("value")},
        {"properties": {"node_id": {"type": "integer"}, "value": {"type": "number"}},
         "required": ["node_id"]},
    )

    @aic_app(name="ReceiptApi")
    class ReceiptApi(AicApp):
        aic_app_id = 77
        read_measurements = {91: ["status"]}
        control_functions = {91: ["RECEIPT_TEST"]}

        @classmethod
        def on_command_result(cls, result):
            pass

    controller = _OfflineController.__new__(_OfflineController)
    controller.aic_app_instances = {"ReceiptApi": ReceiptApi()}
    controller.app_states = {"ReceiptApi": "running"}
    controller.command_ack_timeout = 5
    controller.command_receipts = CommandReceiptStore(max_entries=10, terminal_ttl=60)
    controller.node_capabilities = {91: {"command_acknowledgments": True}}
    controller.policy_engine = SafetyPolicyEngine()
    controller.arbitrator = CommandArbitrator()
    controller.command_pusher = _Pusher()
    controller.stop_event = threading.Event()
    monkeypatch.setattr(AicManager, "controller_instance", controller)
    yield ReceiptApi, controller
    MCPToolRegistry.clear()
    registry._command_handlers.pop("RECEIPT_TEST", None)
    registry._command_schemas.pop("RECEIPT_TEST", None)


def test_receipt_is_queryable_over_rest_and_mcp_and_reaches_callback(receipt_app):
    app_class, controller = receipt_app
    with TestClient(create_app(controller)) as client:
        info = client.get("/apps/ReceiptApi/info").json()
        assert info["command_acknowledgments"] is True

        sent = client.post("/apps/ReceiptApi/control", json={
            "node_id": 91, "command": "RECEIPT_TEST", "payload": {"value": 3},
        }).json()
        assert sent["status"] == "pending"
        receipt_id = sent["receipt"]["receipt_id"]
        assert sent["receipt"]["delivery_mode"] == "acknowledged"
        topic, wire = controller.command_pusher.sent[0].split(";", 1)
        envelope = decode_message(wire)
        assert (topic, envelope["ack_requested"], envelope["correlation_id"]) == ("91", True, receipt_id)

        assert client.get(f"/apps/ReceiptApi/commands/{receipt_id}").json()["status"] == "pending"
        assert client.get("/apps/ReceiptApi/commands/unknown").status_code == 404

        completed = controller.command_receipts.complete(receipt_id, "acknowledged", None, {"applied": 3})
        controller._queue_command_result(completed)

        receipt = client.get(f"/apps/ReceiptApi/commands/{receipt_id}").json()
        assert (receipt["status"], receipt["details"]) == ("acknowledged", {"applied": 3})
        listed = client.get("/apps/ReceiptApi/commands", params={"status": "acknowledged"}).json()
        assert [item["receipt_id"] for item in listed["receipts"]] == [receipt_id]

    tool_names = {tool["name"] for tool in MCPToolRegistry.list_tools_by_app("ReceiptApi")}
    assert {"ReceiptApi_get_command_result", "ReceiptApi_list_command_results"} <= tool_names
    via_mcp = asyncio.run(MCPToolRegistry.call_tool(
        "ReceiptApi_get_command_result", {"receipt_id": receipt_id}
    ))
    assert "acknowledged" in str(via_mcp)

    callback = app_class.command_results.popleft()
    assert isinstance(callback, CommandResult)
    assert (callback.command_id, callback.status, callback["delivery_mode"]) == (
        receipt_id, "acknowledged", "acknowledged"
    )
