# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""ZeroMQ topics match exactly: node 3 never gets node 30's or 301's messages.

ZeroMQ subscriptions match by prefix, so subscribing to "3" would also receive
"30;..." and "301;...". Subscriptions include the ";" that ends the topic on
the wire, and a node also drops any command whose topic is not its own id.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

zmq = pytest.importorskip("zmq")

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "controller_components"))

from ai_nn_controller.AicController import AicController
from controlled_entity import NodeRunner


def _command(target, key, value):
    return f"{target};" + json.dumps(
        {
            "schema": "urn:ai-nnc:envelope:1",
            "version": "1.0",
            "message_type": "command",
            "source": "aic_controller",
            "target": str(target),
            "correlation_id": key,
            "lineage_id": key,
            "idempotency_key": key,
            "ack_requested": False,
            "payload": {"value": value},
        }
    )


class _Node:
    available_controls = ["SET"]
    command_acknowledgments = False

    def __init__(self):
        self.applied = []

    def handle_command(self, payload):
        self.applied.append(payload["value"])
        return True


def _node_runner(context, port, node_id=3):
    runner = NodeRunner.__new__(NodeRunner)  # no registration
    runner.node, runner.node_id = _Node(), node_id
    runner.context, runner.databus_ip, runner.command_port = context, "127.0.0.1", port
    runner.command_result_port, runner.command_result_pusher = None, None
    runner.max_pending_commands = 200
    runner.seen_idempotency, runner.idempotency_lock = {}, threading.Lock()
    runner.stop_event = threading.Event()
    return runner


def _run_commands(runner, publisher, messages):
    """Send ``messages`` to a running command loop; return what the node applied."""
    runner.command_subscriber.setsockopt(zmq.RCVTIMEO, 200)
    thread = threading.Thread(target=runner._command_loop, daemon=True)
    thread.start()
    time.sleep(0.3)  # let the subscription reach the publisher
    for message in messages:
        publisher.send_string(message)
    time.sleep(0.5)
    runner.stop_event.set()
    thread.join(timeout=2)
    runner.command_subscriber.close(0)
    return runner.node.applied


@pytest.fixture
def context():
    context = zmq.Context()
    yield context
    context.term()


@pytest.fixture
def publisher(context):
    socket = context.socket(zmq.PUB)
    socket.setsockopt(zmq.LINGER, 0)
    port = socket.bind_to_random_port("tcp://127.0.0.1")
    yield socket, port
    socket.close(0)


def test_node_receives_only_its_own_commands(context, publisher):
    socket, port = publisher
    runner = _node_runner(context, port)
    runner._setup_command_listener()

    applied = _run_commands(
        runner,
        socket,
        [
            _command(301, "k301", "for 301"),
            _command(30, "k30", "for 30"),
            _command(3, "k3", "for 3"),
        ],
    )

    assert applied == ["for 3"]


def test_node_drops_a_command_for_another_node_even_if_delivered(context, publisher):
    socket, port = publisher
    runner = _node_runner(context, port)
    runner.command_subscriber = context.socket(zmq.SUB)
    runner.command_subscriber.connect(f"tcp://127.0.0.1:{port}")
    runner.command_subscriber.setsockopt_string(
        zmq.SUBSCRIBE, ""
    )  # receives everything

    applied = _run_commands(
        runner,
        socket,
        [
            _command(301, "k301", "for 301"),
            _command(3, "k3", "for 3"),
        ],
    )

    assert applied == ["for 3"]
    assert "k301" not in runner.seen_idempotency  # dropped before any bookkeeping


def test_controller_subscribes_to_exact_node_topics(context, publisher):
    measurements, measurements_port = publisher
    results = context.socket(zmq.PUB)
    results.setsockopt(zmq.LINGER, 0)
    results_port = results.bind_to_random_port("tcp://127.0.0.1")

    controller = AicController.__new__(AicController)  # no register or broker
    controller.consumer = context.socket(zmq.SUB)
    controller.consumer.connect(f"tcp://127.0.0.1:{measurements_port}")
    controller.command_result_subscriber = context.socket(zmq.SUB)
    controller.command_result_subscriber.connect(f"tcp://127.0.0.1:{results_port}")
    for socket in (controller.consumer, controller.command_result_subscriber):
        socket.setsockopt(zmq.LINGER, 0)
        socket.setsockopt(zmq.RCVTIMEO, 500)
    controller.max_queue_size, controller.message_queue = 10, {}
    controller.topics = [3]
    controller.aic_apps = [types.SimpleNamespace(u_name="App", cell_ids=[3])]
    controller._AicController__aic_app_setup = lambda: None
    controller.read_message = lambda: None
    controller._monitor_command_receipts = lambda: None
    controller.read_command_results = lambda: None
    controller.stop_event = threading.Event()
    controller.stop_event.set()  # subscribe, start nothing, return

    controller._run_controller_only()
    time.sleep(0.3)  # let the subscriptions reach the publishers
    for socket in (measurements, results):
        socket.send_string("301;for 301")
        socket.send_string("30;for 30")
        socket.send_string("3;for 3")

    try:
        for socket in (controller.consumer, controller.command_result_subscriber):
            assert socket.recv_string() == "3;for 3"
            with pytest.raises(zmq.Again):
                socket.recv_string()
    finally:
        controller.consumer.close(0)
        controller.command_result_subscriber.close(0)
        results.close(0)
