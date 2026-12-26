"""Shutdown must not close ZeroMQ sockets under active workers."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
import zmq

from ai_nn_controller.AicController import AicController
from ai_nn_controller.command_receipts import CommandReceiptStore
from ai_nn_controller.managers.AicManager import AicManager
from controlled_entity import NodeRunner


class Receiver:
    def __init__(self, stop):
        self.stop = stop
        self.entered = threading.Event()
        self.returned = threading.Event()
        self.safe = False

    def recv(self):
        self.entered.set()
        self.stop.wait(2)
        time.sleep(0.05)  # emulate a receive timeout after cancellation
        self.returned.set()
        raise zmq.Again()

    recv_string = recv

    def close(self, linger):
        self.safe = self.returned.is_set()


def test_controller_joins_both_receivers_before_close(monkeypatch):
    monkeypatch.setattr(AicManager, "aic_apps", {})
    c = AicController.__new__(AicController)
    c.stop_event = threading.Event()
    c.topics = []
    c.app_threads = {}
    c.consumer = Receiver(c.stop_event)
    c.command_result_subscriber = Receiver(c.stop_event)
    thread = threading.Thread(target=c._run_controller_only, daemon=True)
    thread.start()
    try:
        assert c.consumer.entered.wait(2) and c.command_result_subscriber.entered.wait(2)
    finally:
        c.shutdown()
        thread.join(2)
    assert c.consumer.safe and c.command_result_subscriber.safe
    assert not thread.is_alive()


def test_node_waits_for_command_loop_and_interrupts_long_sleep():
    n = NodeRunner.__new__(NodeRunner)
    n.stop_event = threading.Event()
    n.command_subscriber = Receiver(n.stop_event)
    n.command_port = 1
    n.alive_interval = 30
    n.context = SimpleNamespace(term=lambda: None)
    n.node = SimpleNamespace(available_controls=["set"], setup=lambda: None,
                             measurement_interval=60, poll_measurements=lambda: None)
    n._connect_to_register = n._register_all = lambda: None
    n._connect_to_databus = n._setup_command_listener = lambda: None
    thread = threading.Thread(target=n.run, daemon=True)
    thread.start()
    assert n.command_subscriber.entered.wait(2)
    n.stop_event.set()
    thread.join(2)
    assert not thread.is_alive() and n.command_subscriber.safe


def test_concurrent_commands_do_not_overlap():
    c = AicController.__new__(AicController)
    c.stop_event = threading.Event()
    c.command_ack_timeout = 5
    c.command_receipts = CommandReceiptStore(10, 60)
    busy = threading.Lock()
    start = threading.Barrier(2)

    def send(message):
        assert busy.acquire(blocking=False)
        time.sleep(0.05)
        busy.release()

    def dispatch(i):
        start.wait(2)
        return c.send_command(i, {})

    c.command_pusher = SimpleNamespace(send_string=send)
    with ThreadPoolExecutor(2) as pool:
        assert len(list(pool.map(dispatch, [1, 2]))) == 2


@pytest.mark.parametrize("service", ["register", "node_msg_broker"])
def test_idle_services_accept_sigterm(service):
    # Avoid Redis and public listeners. Redirect the actual ZMQ binds to inproc.
    path = Path(__file__).resolve().parents[2] / "controller_components" / service
    code = """
import runpy, sys, threading, zmq, redis
bind = zmq.Socket.bind
zmq.Socket.bind = lambda sock, addr: bind(sock, 'inproc://' + addr.split(':')[-1])
redis.Redis.smembers = lambda *args: set()
start = threading.Thread.start
def ready(thread):
    start(thread)
    print('worker started', flush=True)
threading.Thread.start = ready
runpy.run_path(sys.argv[1], run_name='__main__')
"""
    with subprocess.Popen([sys.executable, "-u", "-c", code, service + ".py"],
                          cwd=path, stdout=subprocess.PIPE, bufsize=0) as child:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    assert selector.select(8)
                    line = child.stdout.readline()
                    assert line
                    if b"worker started" in line:
                        break
                else:
                    pytest.fail("service did not start")
            child.send_signal(signal.SIGTERM)
            assert child.wait(timeout=4) == 0
        finally:
            child.kill()


def test_shutdown_cancels_backpressure_without_a_sent_receipt():
    c = AicController.__new__(AicController)
    c.stop_event = threading.Event()
    c.command_ack_timeout = 5
    c.command_receipts = CommandReceiptStore(10, 60)

    def blocked(timeout, events):
        assert events == zmq.POLLOUT and 0 < timeout <= 100
        c.stop_event.set()
        return 0

    c.command_pusher = SimpleNamespace(poll=blocked, send_string=lambda _: pytest.fail("sent"))
    with pytest.raises(RuntimeError, match="stopping"):
        c.send_command(3, {})
    assert not c.command_receipts.list()


def test_idle_node_receiver_can_stop_without_a_message():
    n = NodeRunner.__new__(NodeRunner)
    n.stop_event = threading.Event()
    n.node = SimpleNamespace(available_controls=["set"])
    n.command_port, n.databus_ip, n.node_id = 12345, "127.0.0.1", 3
    n.max_pending_commands = 20
    with zmq.Context() as n.context:
        try:
            n._setup_command_listener()
            assert 0 < n.command_subscriber.getsockopt(zmq.RCVTIMEO) <= 100
        finally:
            n.command_subscriber.close(0)


def test_stock_shell_hands_pid_one_to_python():
    import shlex
    import yaml

    root = Path(__file__).resolve().parents[2]
    services = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]
    for name in ("amp1_node", "amp2_node", "amp3_node", "roadm1_node",
                 "roadm2_node", "roadm3_node", "aic_server"):
        shell, flag, script = shlex.split(services[name]["command"])
        assert (shell, flag) == ("sh", "-c")
        assert shlex.split(script.split("&&")[-1])[:2] == ["exec", "python3"]


def test_register_shutdown_interrupts_redis_backoff():
    path = Path(__file__).resolve().parents[2] / "controller_components" / "register"
    code = """
import os, runpy, signal, zmq, redis
from redis.backoff import ConstantBackoff
from redis.retry import Retry
bind = zmq.Socket.bind
zmq.Socket.bind = lambda sock, addr: bind(sock, 'inproc://register')
init = redis.Redis.__init__
def configure(client, *args, **kwargs):
    init(client, *args, retry=Retry(ConstantBackoff(10), 2), **kwargs)
redis.Redis.__init__ = configure
def unavailable(client, *args):
    def fail():
        os.kill(os.getpid(), signal.SIGTERM)
        raise redis.ConnectionError('offline')
    return client.get_retry().call_with_retry(fail, lambda error: None)
redis.Redis.smembers = unavailable
runpy.run_path('register.py', run_name='__main__')
"""
    subprocess.run([sys.executable, "-u", "-c", code], cwd=path, timeout=6, check=True)
