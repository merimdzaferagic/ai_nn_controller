# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

import time
from collections import OrderedDict, deque
from pathlib import Path
import sys
import threading
import types

import pytest

from command_receipts import CommandReceiptStore
from protocol.envelope import MessageEnvelope, decode_message, encode_message

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "controller_components"))
try:
    import zmq  # noqa: F401
except ImportError:
    # The node runtime contracts do not need a real pyzmq installation.
    sys.modules.setdefault("zmq", types.ModuleType("zmq"))
from controlled_entity import NodeRunner

from ai_nn_controller.command_results import CommandResult, app_consumes_command_results


def test_ack_requested_is_optional_and_roundtrips():
    legacy = decode_message(encode_message(MessageEnvelope(message_type="command", payload={})))
    requested = decode_message(encode_message(MessageEnvelope(
        message_type="command", payload={}, ack_requested=True,
    )))
    assert legacy["ack_requested"] is False
    assert requested["ack_requested"] is True


def test_receipt_store_completes_once_and_expires_pending():
    store = CommandReceiptStore(max_entries=2, terminal_ttl=60)
    pending = {
        "receipt_id": "pending", "status": "pending", "updated_at": time.time(),
        "deadline": time.time() - 1, "reason": None, "details": {},
    }
    store.create(pending)
    expired = store.expire_pending()
    assert expired[0]["status"] == "timed_out"
    assert store.complete("pending", "acknowledged") is None


def test_receipt_store_rejects_when_all_entries_pending():
    store = CommandReceiptStore(max_entries=1, terminal_ttl=60)
    store.create({"receipt_id": "one", "status": "pending", "updated_at": time.time(),
                  "deadline": time.time() + 10, "reason": None, "details": {}})
    try:
        store.create({"receipt_id": "two", "status": "pending", "updated_at": time.time(),
                      "deadline": time.time() + 10, "reason": None, "details": {}})
    except RuntimeError as exc:
        assert "capacity" in str(exc)
    else:
        raise AssertionError("pending receipts must not be silently evicted")


def test_receipt_store_filters_by_app_before_limit():
    store = CommandReceiptStore(max_entries=4, terminal_ttl=60)
    now = time.time()
    for receipt_id, app_name in [("a1", "app-a"), ("b1", "app-b"), ("b2", "app-b")]:
        store.create({
            "receipt_id": receipt_id, "app_name": app_name, "status": "sent",
            "updated_at": now, "deadline": now, "reason": None, "details": {},
        })

    assert [item["receipt_id"] for item in store.list(limit=1, app_name="app-a")] == ["a1"]


def test_node_runner_reserves_idempotency_keys_before_command_execution():
    runner = NodeRunner.__new__(NodeRunner)
    runner.seen_idempotency = OrderedDict()
    runner.idempotency_lock = threading.Lock()
    runner.max_pending_commands = 2
    first = {"ack_requested": True, "correlation_id": "first"}
    duplicate = {"ack_requested": True, "correlation_id": "duplicate"}

    assert runner._reserve_idempotency_key("same-command", first) == (True, None)
    assert runner._reserve_idempotency_key("same-command", duplicate) == (False, None)

    outcome = {"status": "acknowledged"}
    assert runner._complete_idempotency_key("same-command", outcome) == [duplicate]
    assert runner._reserve_idempotency_key("same-command", duplicate) == (False, outcome)


def test_command_result_has_callback_context_and_terminal_status():
    result = CommandResult("id", 8, "SET_GAIN", "nacked", "busy", {"retry": True})
    assert result.command_id == "id"
    assert result.node_id == 8
    assert result.status == "nacked"
    assert result.details == {"retry": True}


def test_command_result_exposes_the_full_receipt_by_key():
    receipt = {
        "receipt_id": "r1", "correlation_id": "r1", "idempotency_key": "r1", "app_name": "App",
        "node_id": 91, "command_name": "DEMO_APPLY", "status": "acknowledged",
        "delivery_mode": "acknowledged", "reason": None, "details": {"applied_value": 7},
    }
    result = CommandResult.from_receipt(receipt)
    assert (result.command_id, result.node_id, result.status) == ("r1", 91, "acknowledged")
    assert result["receipt_id"] == "r1"
    assert result["details"] == {"applied_value": 7}
    assert result.get("missing", "default") == "default"


def test_flag_or_own_callback_opts_an_application_in():
    class Base:
        @classmethod
        def on_command_result(cls, result):
            pass

    class Unchanged(Base):
        pass

    class Participating(Base):
        @classmethod
        def on_command_result(cls, result):
            pass

    class Flagged:
        command_acknowledgments = True

    assert app_consumes_command_results(None) is False
    assert app_consumes_command_results(Unchanged) is False
    assert app_consumes_command_results(Participating) is True
    assert app_consumes_command_results(Flagged) is True


def _receipt_controller(app_class, state):
    from ai_nn_controller.AicController import AicController

    controller = AicController.__new__(AicController)
    controller.app_states = {app_class.u_name: state}
    controller.command_receipts = CommandReceiptStore(max_entries=10, terminal_ttl=60)
    return controller


def test_terminal_receipt_reaches_running_app_callback_queue(monkeypatch):
    from ai_nn_controller.managers.AicManager import AicManager
    from ai_nn_controller.observability import observer_for

    class App:
        u_name = "ReceiptApp"
        obs = observer_for("app", u_name)
        command_acknowledgments = True
        command_results = deque()

    monkeypatch.setattr(AicManager, "aic_apps", {App.u_name: App})
    controller = _receipt_controller(App, "running")
    now = time.time()
    controller.command_receipts.create({
        "receipt_id": "r1", "app_name": App.u_name, "node_id": 91, "command_name": "DEMO_APPLY",
        "status": "pending", "reason": None, "details": {}, "updated_at": now, "deadline": now - 1,
    })

    for receipt in controller.command_receipts.expire_pending():
        controller._queue_command_result(receipt)

    queued = App.command_results.popleft()
    assert isinstance(queued, CommandResult)
    assert (queued.command_id, queued.status) == ("r1", "timed_out")
    assert controller.get_command_receipt("r1")["status"] == "timed_out"


def test_stopped_app_keeps_queryable_receipt_without_stale_callback(monkeypatch):
    from ai_nn_controller.managers.AicManager import AicManager
    from ai_nn_controller.observability import observer_for

    class App:
        u_name = "StoppedReceiptApp"
        obs = observer_for("app", u_name)
        command_results = deque()

        @classmethod
        def on_command_result(cls, result):
            pass

    monkeypatch.setattr(AicManager, "aic_apps", {App.u_name: App})
    controller = _receipt_controller(App, "stopped")
    now = time.time()
    controller.command_receipts.create({
        "receipt_id": "late", "app_name": App.u_name, "node_id": 91, "command_name": "DEMO_APPLY",
        "status": "pending", "reason": None, "details": {}, "updated_at": now, "deadline": now + 10,
    })

    completed = controller.command_receipts.complete("late", "acknowledged")
    controller._queue_command_result(completed)

    assert not App.command_results
    assert controller.list_command_receipts(app_name=App.u_name)[0]["status"] == "acknowledged"


class _Pusher:
    def __init__(self):
        self.sent = []

    def send_string(self, message):
        self.sent.append(message)


def _timeout_controller(monkeypatch, **app_attributes):
    from ai_nn_controller.managers.AicManager import AicManager
    from ai_nn_controller.observability import observer_for

    app_class = type("TimeoutApp", (), {
        "u_name": "TimeoutApp", "obs": observer_for("app", "TimeoutApp"),
        "command_acknowledgments": True, "command_results": deque(), **app_attributes,
    })
    monkeypatch.setattr(AicManager, "aic_apps", {app_class.u_name: app_class})
    controller = _receipt_controller(app_class, "running")
    controller.command_ack_timeout = 5.0
    controller.node_capabilities = {91: {"command_acknowledgments": True}}
    controller.command_pusher = _Pusher()
    return controller


def _deadline_offset(controller):
    receipt = controller.send_command(91, {"value": 1}, app_name="TimeoutApp", command_name="SET")
    return receipt["deadline"] - receipt["created_at"]


def test_unset_app_timeout_uses_controller_default(monkeypatch):
    controller = _timeout_controller(monkeypatch)
    assert _deadline_offset(controller) == pytest.approx(5.0)


def test_positive_app_timeout_overrides_controller_default(monkeypatch):
    controller = _timeout_controller(monkeypatch, command_ack_timeout_seconds=12)
    assert _deadline_offset(controller) == pytest.approx(12.0)


@pytest.mark.parametrize("timeout", [0, 0.0, -1])
def test_non_positive_app_timeout_is_rejected_not_replaced(monkeypatch, timeout):
    controller = _timeout_controller(monkeypatch, command_ack_timeout_seconds=timeout)
    with pytest.raises(ValueError, match="command_ack_timeout_seconds"):
        controller.send_command(91, {"value": 1}, app_name="TimeoutApp", command_name="SET")
    assert controller.command_pusher.sent == []
    assert controller.list_command_receipts() == []
