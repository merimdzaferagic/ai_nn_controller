"""A node that keeps sending alives stays registered, and one that was dropped comes back.

The register's message thread (alives) and its checker thread (every 2 s) both change a
node's liveness counter in Redis. Done as a read and then a write, a check that read the
counter just before an alive reset it wrote back its old value minus one, so the reset was
lost; with the two threads in phase, a node that never missed an alive was unregistered
(seen after hours on a mock site: "E2 node is not available! UNREGISTERING", then every
alive refused with "E2 Node was not registered", and the node never registered again).
"""

from __future__ import annotations

import fakeredis
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "controller_components" / "register"))

from register_utils.RegisterInterface import ALIVE_CHECKS, RegisterInterface  # noqa: E402

pytest.importorskip("zmq")
from controlled_entity import NodeRunner  # noqa: E402


def _register():
    register = RegisterInterface.__new__(RegisterInterface)  # no config, sockets or Redis server
    register.redis_db = fakeredis.FakeRedis(decode_responses=True)
    register.network_node_namespace, register.network_node_list = "network_nodes", "network_node_list"
    register.network_node_pm_list, register.network_node_ctrl_list = "network_node_pm_list", "network_node_ctrl_list"
    register.network_node_capabilities = "network_node_capabilities"
    return register


def test_an_alive_that_comes_while_a_check_runs_is_never_lost():
    register = _register()
    register.register_network_node(102)
    register.alive_network_node_update(102)
    _, counter, _, _ = register._node_keys(102)
    db = register.redis_db
    db.set(counter, 0)
    pipeline = db.pipeline

    def intercept(*args, **kwargs):
        tx = pipeline(*args, **kwargs)
        execute = tx.execute

        def renew_then_execute():
            db.pipeline = pipeline
            tx.execute = execute
            register.alive_network_node_update(102)
            return execute()

        tx.execute = renew_then_execute
        return tx

    db.pipeline = intercept
    register.check_if_network_node_is_alive(102)
    assert int(db.get(counter)) == ALIVE_CHECKS - 1
    assert register.get_network_nodes() == ["102"]


def test_a_node_that_stops_sending_alives_is_unregistered_and_its_alives_refused():
    register = _register()
    register.register_network_node(102)
    register.alive_network_node_update(102)
    for _ in range(ALIVE_CHECKS):
        register.check_if_network_node_is_alive(102)
    with pytest.raises(Exception, match="UNREGISTERING: 102"):
        register.check_if_network_node_is_alive(102)
    assert register.get_network_nodes() == []
    with pytest.raises(Exception, match="E2 Node was not registered"):
        register.alive_network_node_update(102)
    assert "network_nodes:network_node_list:102" not in register.redis_db  # no counter left behind


def test_only_same_instance_can_repeat_and_expiry_cleans_metadata():
    register = _register()
    register.register_network_node(101, "one")
    register.register_available_pms(101, ["cells"], "one")
    register.register_available_ctrls(101, ["READ"], {"test": True}, "one")
    register.register_network_node(101, "one")
    for other in (None, "two"):
        with pytest.raises(Exception, match="already registered"):
            register.register_network_node(101, other)
        with pytest.raises(Exception, match="was not registered"):
            register.alive_network_node_update(101, other)
    assert register.get_list_of_pm() == {101: ["cells"]}
    register.alive_network_node_update(101, "one")
    for _ in range(ALIVE_CHECKS):
        register.check_if_network_node_is_alive(101)
    with pytest.raises(Exception, match="UNREGISTERING"):
        register.check_if_network_node_is_alive(101)
    assert not register.redis_db.keys("*")
    register.register_network_node(101)
    with pytest.raises(Exception, match="already registered"):
        register.register_network_node(101)


def test_a_node_whose_alive_is_refused_registers_again():
    runner = NodeRunner.__new__(NodeRunner)  # no sockets
    runner._registration_pending = False
    runner.node_id = 102
    sent, replies = [], [{"msg_type": "err_msg", "msg_content": "E2 Node was not registered"}]
    runner._send_msg = sent.append
    runner._read_msg = lambda: replies.pop(0) if replies else {"msg_type": "ack"}
    again = []
    runner._register = lambda: again.append("register")
    runner._register_pms = lambda: again.append("pms")
    runner._register_ctrls = lambda: again.append("ctrls")
    runner._send_alive()
    assert sent[0]["msg_type"] == "alive" and again == ["register", "pms", "ctrls"]
    runner._send_alive()  # accepted: nothing more
    assert again == ["register", "pms", "ctrls"]


def test_incomplete_registration_retries_before_next_alive():
    runner = NodeRunner.__new__(NodeRunner)
    runner._registration_pending = True
    calls = []
    runner._register = lambda: calls.append("register")
    runner._register_pms = lambda: calls.append("pm")
    runner._register_ctrls = lambda: (_ for _ in ()).throw(RuntimeError("lost"))
    runner._send_alive()
    runner._register_ctrls = lambda: calls.append("ctrl")
    runner._send_alive()
    assert calls == ["register", "pm", "register", "pm", "ctrl"]
    assert not runner._registration_pending
