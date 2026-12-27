# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Queued command IDs and the receipt snapshot returned to callers."""

from collections import deque
import json
from pathlib import Path
import sys

import pytest

pytest.importorskip("zmq")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "controller_components"))

from ai_nn_controller import registry
from ai_nn_controller.AicApp import AicApp
from ai_nn_controller.AicController import AicController
from ai_nn_controller.arbitration import CommandArbitrator
from ai_nn_controller.command_receipts import CommandReceiptStore
from ai_nn_controller.managers.AicManager import AicManager
from ai_nn_controller.observability import observer_for
from ai_nn_controller.safety import SafetyPolicyEngine


class _Pusher:
    def __init__(self):
        self.sent = []
        self.on_send = None

    def send_string(self, message):
        self.sent.append(json.loads(message.split(";", 1)[1]))
        if self.on_send:
            self.on_send(self.sent[-1])


@pytest.fixture
def setup(monkeypatch):
    def app(name):
        return type(name, (AicApp,), {
            "u_name": name, "obs": observer_for("app", name), "cell_ids": [91],
            "command_acknowledgments": True, "command_results": deque(), "send_commands": deque(),
        })

    apps = {name: app(name) for name in ("First", "Second")}
    monkeypatch.setattr(AicManager, "aic_apps", apps)
    monkeypatch.setitem(registry._command_handlers, "ID_TEST", lambda node_id, value: value)
    controller = AicController.__new__(AicController)
    controller.aic_app_instances = {name: cls() for name, cls in apps.items()}
    controller.app_states = dict.fromkeys(apps, "running")
    controller.command_ack_timeout = 5
    controller.node_capabilities = {91: {"command_acknowledgments": True}}
    controller.command_receipts = CommandReceiptStore(max_entries=10, terminal_ttl=60)
    controller.policy_engine = SafetyPolicyEngine()
    controller.arbitrator = CommandArbitrator()
    controller.command_pusher = _Pusher()
    return controller, apps


def _command(value, name="ID_TEST"):
    return (name, {"node_id": 91, "value": {"value": value}})


def _dispatch(controller, app):
    controller.process_commands(controller.aic_app_instances[app.u_name])
    return controller.command_pusher.sent


def test_returned_ids_follow_each_command_to_its_result(setup):
    controller, apps = setup
    app = apps["First"]
    expected = {app.add_command(_command(value)): value for value in (1, 2)}
    assert len(expected) == 2 and all(isinstance(key, str) and key for key in expected)

    sent = _dispatch(controller, app)
    assert {item["correlation_id"]: item["payload"]["value"] for item in sent} == expected
    assert all(item["idempotency_key"] == item["correlation_id"] for item in sent)
    for command_id in expected:
        assert controller.get_command_receipt(command_id)["app_name"] == "First"
        controller._queue_command_result(controller.command_receipts.complete(command_id, "acknowledged"))
    assert [result.command_id for result in app.command_results] == list(expected)


def test_untracked_command_also_resolves_by_its_returned_id(setup):
    controller, apps = setup
    controller.node_capabilities = {}
    command_id = apps["First"].add_command(_command(1))
    assert controller.get_command_receipt(command_id) is None
    assert _dispatch(controller, apps["First"])[0]["ack_requested"] is False
    assert controller.get_command_receipt(command_id)["status"] == "sent"


def test_queue_entries_keep_the_tuple_interface(setup):
    app = setup[1]["First"]
    app.add_command(_command(1))
    entry = app.send_commands[0]
    name, payload = entry
    assert isinstance(entry, tuple) and len(entry) == 2 and entry == _command(1)
    assert (name, payload) == (entry[0], entry[1]) and json.dumps(entry) == json.dumps(_command(1))


def test_commands_appended_directly_still_get_distinct_ids(setup):
    controller, apps = setup
    apps["First"].send_commands.extend([_command(1), list(_command(2))])
    ids = [item["correlation_id"] for item in _dispatch(controller, apps["First"])]
    assert len(set(ids)) == 2 and all(ids)


def test_requeued_command_gets_a_new_id_under_the_new_app(setup):
    controller, apps = setup
    original = apps["First"].add_command(_command(1))
    requeued = apps["Second"].add_command(apps["First"].send_commands.popleft())
    assert requeued != original
    assert [item["correlation_id"] for item in _dispatch(controller, apps["Second"])] == [requeued]
    assert controller.get_command_receipt(original) is None
    assert controller.get_command_receipt(requeued)["app_name"] == "Second"


def test_refused_command_has_no_receipt(setup):
    controller, apps = setup
    command_id = apps["First"].add_command(_command(1, name="NOT_REGISTERED"))
    assert _dispatch(controller, apps["First"]) == []
    assert controller.get_command_receipt(command_id) is None


def test_control_response_stays_pending_when_the_result_arrives_first(setup):
    controller, _ = setup
    controller.command_pusher.on_send = lambda item: controller.command_receipts.complete(
        item["correlation_id"], "acknowledged", None, {"applied": 1}
    )
    response = controller.send_manual_control(
        "First", 91, {"command": "ID_TEST", "payload": {"value": 1}}
    )
    receipt = response["receipt"]
    assert (response["status"], receipt["status"], receipt["details"]) == ("pending", "pending", {})
    assert controller.get_command_receipt(receipt["receipt_id"])["status"] == "acknowledged"


def test_changing_a_returned_receipt_does_not_change_the_store(setup):
    controller, _ = setup
    receipt = controller.send_command(91, {"value": 1}, app_name="First", command_name="ID_TEST")
    receipt["status"] = "changed"
    assert controller.get_command_receipt(receipt["receipt_id"])["status"] == "pending"


def test_entry_appended_again_is_sent_as_a_new_command(setup):
    controller, apps = setup
    app = apps["First"]
    command_id = app.add_command(_command(1))
    entry = app.send_commands[0]
    _dispatch(controller, app)
    app.send_commands.append(entry)
    ids = [item["correlation_id"] for item in _dispatch(controller, app)]
    assert ids[0] == command_id and len(set(ids)) == 2
