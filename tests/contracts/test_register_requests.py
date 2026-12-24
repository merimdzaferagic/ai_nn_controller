"""Registration retries, cancellation and configuration validation."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import zmq

from controlled_entity.NodeRunner import NodeRunner, RegistrationCancelled, _register_timeout


@pytest.fixture
def exchange():
    with zmq.Context() as ctx, ctx.socket(zmq.ROUTER) as server:
        server.setsockopt(zmq.LINGER, 0)
        server.setsockopt(zmq.RCVTIMEO, 2000)
        port = server.bind_to_random_port("tcp://127.0.0.1")
        node = NodeRunner.__new__(NodeRunner)
        node.node_id, node.context = 3, ctx
        node.register_socket = f"tcp://127.0.0.1:{port}"
        node.register_timeout_s = 0.1
        node.stop_event = threading.Event()
        node.registration_instance = "runner"
        node._registration_pending = False
        node._connect_to_register()
        try:
            with ThreadPoolExecutor(1) as pool:
                try:
                    yield node, server, pool
                finally:
                    node.stop_event.set()
        finally:
            node.registration_handle.close(0)


@pytest.mark.parametrize("operation", ["_register", "_send_alive"])
def test_lost_reply(exchange, operation):
    node, server, pool = exchange
    result = pool.submit(getattr(node, operation))
    first, _, request = server.recv_multipart()
    second, _, retry = server.recv_multipart()
    assert first != second and retry == request
    assert json.loads(retry)["registration_instance"] == "runner"
    server.send_multipart([second, b"", b'{"msg_type":"ack"}'])
    result.result(2)


def test_cancel_during_pm(exchange):
    node, server, pool = exchange
    node.node = SimpleNamespace(available_measurements=["x"], available_controls=[])
    node.register_timeout_s = 3600
    result = pool.submit(node._register_pms)
    server.recv_multipart()
    node.stop_event.set()
    with pytest.raises(RegistrationCancelled):
        result.result(1)
    assert not hasattr(node, "databus_ip")


def test_missing_broker(exchange):
    node, server, pool = exchange
    node.node = SimpleNamespace(available_measurements=["x"], available_controls=[])
    result = pool.submit(node._register_pms)
    sender, _, _ = server.recv_multipart()
    server.send_multipart([sender, b"", b'{"msg_type":"ack"}'])
    with pytest.raises(RuntimeError, match="broker"):
        result.result(1)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "0", "-1", "invalid"])
def test_timeout(monkeypatch, value):
    monkeypatch.setenv("NODE_REGISTER_TIMEOUT", value)
    with pytest.raises(ValueError):
        _register_timeout()


def test_startup_restarts_after_registration_expires(exchange):
    node, server, pool = exchange
    node.node = SimpleNamespace(available_measurements=["x"], available_controls=[])
    node.alive_interval = 0.01
    node.shutdown = node.stop_event.set
    node.registration_handle.close(0)
    result = pool.submit(node.run)
    for expected in ["register", "pm_availability", "register"]:
        sender, _, request = server.recv_multipart()
        assert json.loads(request)["msg_type"] == expected
        if expected == "pm_availability":
            reply = {"msg_type": "err_msg", "msg_content": "E2 Node was not registered"}
        else:
            reply = {"msg_type": "ack"}
        server.send_multipart([sender, b"", json.dumps(reply).encode()])
    node.stop_event.set()
    result.result(1)
