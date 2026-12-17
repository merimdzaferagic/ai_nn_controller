"""A node's requests to the register (registration, alives) end, even when the register doesn't
answer them.

A ZeroMQ REQ socket waits for its reply forever. If the register restarts after a request
reached it, the reply never comes: the node stops sending alives and is unregistered. A
node also couldn't stop while it waited.
"""

from __future__ import annotations

import json
import socket
import threading

import pytest

zmq = pytest.importorskip("zmq")

from controlled_entity import NodeRunner  # noqa: E402


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _register(context, port):
    """A register's REP socket, which gives up after 2 s instead of hanging the test."""
    rep = context.socket(zmq.REP)
    rep.setsockopt(zmq.RCVTIMEO, 2000)
    rep.setsockopt(zmq.LINGER, 0)
    rep.bind(f"tcp://127.0.0.1:{port}")
    return rep


def _node(context, port):
    runner = NodeRunner.__new__(NodeRunner)  # no config, no registration
    runner.node_id, runner.context = 3, context
    runner.register_socket = f"tcp://127.0.0.1:{port}"
    runner.register_timeout_s = 0.2
    runner.stop_event = threading.Event()
    runner._connect_to_register()
    return runner


@pytest.fixture
def context():
    ctx = zmq.Context()
    yield ctx
    # Not while a node is still blocked on one of its sockets (the failure these tests catch):
    # terminating the context would wait for it forever.
    if threading.active_count() == 1:
        ctx.destroy(linger=0)


def test_a_request_the_register_restarted_before_answering_is_sent_again(context):
    port = _free_port()
    first = _register(context, port)
    node = _node(context, port)
    alive = threading.Thread(target=node._send_alive, daemon=True)
    alive.start()
    assert json.loads(first.recv())["msg_type"] == "alive"
    first.close(0)  # the register restarts before answering

    second = _register(context, port)
    assert json.loads(second.recv())["msg_type"] == "alive"  # sent again, to the new register
    second.send(json.dumps({"msg_type": "ack"}).encode("utf-8"))
    alive.join(2)
    assert not alive.is_alive()


def test_a_node_waiting_for_the_register_can_stop(context):
    node = _node(context, _free_port())  # no register there
    alive = threading.Thread(target=node._send_alive, daemon=True)
    alive.start()
    node.stop_event.set()
    alive.join(2)
    assert not alive.is_alive()
