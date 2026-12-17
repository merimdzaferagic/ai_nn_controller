"""A node that keeps sending alives stays registered, and one that was dropped comes back.

The register's message thread (alives) and its checker thread (every 2 s) both change a
node's liveness counter in Redis. Done as a read and then a write, a check that read the
counter just before an alive reset it wrote back its old value minus one, so the reset was
lost; with the two threads in phase, a node that never missed an alive was unregistered
(seen after hours on a mock site: "E2 node is not available! UNREGISTERING", then every
alive refused with "E2 Node was not registered", and the node never registered again).
"""

from __future__ import annotations

import fnmatch
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "controller_components" / "register"))

from register_utils.RegisterInterface import ALIVE_CHECKS, RegisterInterface  # noqa: E402

pytest.importorskip("zmq")
from controlled_entity import NodeRunner  # noqa: E402


class _Redis:
    """The Redis commands the register uses, in memory. ``after`` runs once a command that
    reads a counter (GET, DECR) has run: what another thread may do at that moment."""

    def __init__(self):
        self.data, self.after = {}, None

    def _then(self, value):
        after, self.after = self.after, None  # not again from within it
        if after is not None:
            after()
            self.after = after
        return value

    def exists(self, *keys):
        return sum(k in self.data for k in keys)

    def get(self, key):
        value = self.data.get(key)
        return self._then(None if value is None else str(value))

    def set(self, key, value, xx=False):
        if xx and key not in self.data:
            return None
        self.data[key] = int(value) if str(value).lstrip("-").isdigit() else value
        return True

    def decr(self, key):
        self.data[key] = int(self.data.get(key, 0)) - 1
        return self._then(self.data[key])

    def delete(self, *keys):
        return sum(self.data.pop(k, None) is not None for k in keys)

    def sadd(self, key, *members):
        self.data.setdefault(key, set()).update(str(m) for m in members)

    def srem(self, key, *members):
        self.data.get(key, set()).difference_update(str(m) for m in members)

    def sismember(self, key, member):
        return str(member) in self.data.get(key, set())

    def smembers(self, key):
        return set(self.data.get(key, set()))

    def keys(self, pattern):
        return [k for k in self.data if fnmatch.fnmatchcase(k, pattern)]


def _register():
    register = RegisterInterface.__new__(RegisterInterface)  # no config, sockets or Redis server
    register.redis_db = _Redis()
    register.network_node_namespace, register.network_node_list = "network_nodes", "network_node_list"
    register.network_node_pm_list, register.network_node_ctrl_list = "network_node_pm_list", "network_node_ctrl_list"
    register.network_node_capabilities = "network_node_capabilities"
    return register


def test_an_alive_that_comes_while_a_check_runs_is_never_lost():
    register = _register()
    register.register_network_node(102)
    register.alive_network_node_update(102)
    # The worst phase: every check, the alive comes just after the check read the counter
    register.redis_db.after = lambda: register.alive_network_node_update(102)
    for _ in range(4 * ALIVE_CHECKS):
        register.check_if_network_node_is_alive(102)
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
    assert "network_nodes:network_node_list:102" not in register.redis_db.data  # no counter left behind


def test_a_registered_node_may_register_again_and_sends_its_capabilities_afresh():
    register = _register()
    register.register_network_node(101)
    register.register_available_pms(101, ["cells", "ues"])
    register.register_available_ctrls(101, ["READ"])
    register.register_network_node(101)  # it restarted before its old entry timed out
    assert register.get_network_nodes() == ["101"]
    assert register.get_list_of_pm() == {} and register.get_list_of_ctrl() == {}
    register.register_available_pms(101, ["cells"])
    assert register.get_list_of_pm() == {101: ["cells"]}


def test_a_node_whose_alive_is_refused_registers_again():
    runner = NodeRunner.__new__(NodeRunner)  # no sockets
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
