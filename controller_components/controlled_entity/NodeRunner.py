# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

import json
import math
import os
import signal
import threading
import time
import uuid
from collections import OrderedDict

import zmq

from . import messages
from .config import NodeConfig, vprint
from .CommandOutcome import CommandOutcome
from .decorators.node import get_registered_node
from .parse_config import parse_config


class RegistrationExpired(RuntimeError):
    """The register lost the node between registration steps."""


class RegistrationCancelled(Exception):
    """Stop the registration exchange without treating cancellation as an ACK."""


def _register_timeout():
    seconds = float(os.getenv("NODE_REGISTER_TIMEOUT", "3"))
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("NODE_REGISTER_TIMEOUT must be finite and positive")
    return seconds


class NodeRunner:
    def __init__(self, config_file="./node.conf", verbose=False):
        NodeConfig.set_verbose(verbose)

        node_cls = get_registered_node()
        if node_cls is None:
            raise RuntimeError("No node class registered. Use @node decorator.")

        self.config = parse_config(config_file)
        self.node_id = int(self.config["node_id"])
        self.register_socket = f"tcp://{self.config['ip_address']}:{self.config['register_port']}"
        self.node = node_cls()
        self.node.config = self.config

        self.max_pending_commands = max(1, int(os.getenv("NODE_MAX_PENDING_COMMANDS", "200")))
        self.register_timeout_s = _register_timeout()
        self._registration_pending = False
        self.registration_instance = uuid.uuid4().hex
        self.seen_idempotency = OrderedDict()
        self.idempotency_lock = threading.Lock()
        self.stop_event = threading.Event()
        self._workers = []

        self.databus_ip = None
        self.send_pm_port = None
        self.command_port = None
        self.command_result_port = None
        self.context = zmq.Context()
        self.alive_interval = 2

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

    def _handle_signal(self, signum, frame):
        self.stop_event.set()

    def _connect_to_register(self):
        self.registration_handle = self.context.socket(zmq.REQ)
        self.registration_handle.setsockopt(zmq.LINGER, 0)
        self.registration_handle.connect(self.register_socket)

    def _send_msg(self, msg):
        if self.stop_event.is_set():
            raise RegistrationCancelled
        msg["registration_instance"] = self.registration_instance
        self.last_request = json.dumps(msg).encode("utf-8")
        self.registration_handle.send(self.last_request)

    def _read_msg(self):
        """Retry the same request on a fresh REQ socket until stopped."""
        deadline = time.monotonic() + max(0.001, self.register_timeout_s)
        while not self.stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.registration_handle.close(0)
                self._connect_to_register()
                self.registration_handle.send(self.last_request)
                deadline = time.monotonic() + max(0.001, self.register_timeout_s)
                continue
            if self.registration_handle.poll(math.ceil(min(remaining, 0.1) * 1000), zmq.POLLIN):
                reply = self.registration_handle.recv_json()
                if self.stop_event.is_set():
                    break
                if not isinstance(reply, dict) or reply.get("msg_type") not in ("ack", "err_msg"):
                    raise RuntimeError("Invalid register response")
                return reply
        raise RegistrationCancelled

    def _register(self):
        msg = messages.register_node.copy()
        msg["node_id"] = self.node_id
        self._send_msg(msg)
        response = self._read_msg()
        if response.get("msg_type") == "err_msg":
            raise RuntimeError(f"Registration failed: {response.get('msg_content')}")

    def _register_pms(self):
        msg = messages.pm_availability.copy()
        msg["node_id"] = self.node_id
        msg["available_pms"] = self.node.available_measurements
        msg["capability_metadata"] = {
            "schema": "urn:ai-nnc:capability:1",
            "version": "1.0.0",
            "compatibility": {"min": "1.0.0", "max": "2.x"},
            "measurements": self.node.available_measurements,
        }
        self._send_msg(msg)
        response = self._read_msg()
        if response.get("msg_type") == "err_msg":
            if response.get("msg_content") in ("E2 Node was not registered", "E2 node not registered"):
                raise RegistrationExpired(response["msg_content"])
            raise RuntimeError(f"PM registration failed: {response.get('msg_content')}")

        host = response.get("databus_ip")
        required = ["send_pm_port"]
        if self.node.available_controls:
            required.append("recv_command_port")
            if getattr(self.node, "command_acknowledgments", False):
                required.append("send_command_result_port")
        if not isinstance(host, str) or not host.strip() or any(
            not str(response.get(key)).isdecimal() or not 1 <= int(response[key]) <= 65535
            for key in required
        ):
            raise RuntimeError("Invalid broker configuration")
        self.databus_ip = host
        self.send_pm_port = response.get("send_pm_port")
        self.command_port = response.get("recv_command_port")
        self.command_result_port = response.get("send_command_result_port")

    def _register_ctrls(self):
        if not self.node.available_controls:
            return
        msg = messages.ctrl_availability.copy()
        msg["node_id"] = self.node_id
        msg["available_ctrls"] = self.node.available_controls
        msg["capability_metadata"] = {
            "schema": "urn:ai-nnc:capability:1",
            "version": "1.0.0",
            "compatibility": {"min": "1.0.0", "max": "2.x"},
            "controls": self.node.available_controls,
            "command_acknowledgments": bool(getattr(self.node, "command_acknowledgments", False)),
        }
        self._send_msg(msg)
        response = self._read_msg()
        if response.get("msg_type") == "err_msg":
            if response.get("msg_content") in ("E2 Node was not registered", "E2 node not registered"):
                raise RegistrationExpired(response["msg_content"])
            raise RuntimeError(f"Ctrl registration failed: {response.get('msg_content')}")

    def _connect_to_databus(self):
        self.measurement_pusher = self.context.socket(zmq.PUSH)
        self.measurement_pusher.setsockopt(zmq.SNDHWM, self.max_pending_commands)
        self.measurement_pusher.setsockopt(zmq.SNDTIMEO, 100)
        self.measurement_pusher.connect(f"tcp://{self.databus_ip}:{self.send_pm_port}")

    def _setup_command_listener(self):
        if not self.node.available_controls or not self.command_port:
            return
        self.command_subscriber = self.context.socket(zmq.SUB)
        self.command_subscriber.setsockopt(zmq.RCVHWM, self.max_pending_commands)
        self.command_subscriber.setsockopt(zmq.RCVTIMEO, 100)
        self.command_subscriber.connect(f"tcp://{self.databus_ip}:{self.command_port}")
        # ZeroMQ subscriptions match by prefix: "3" alone would also match "301;...".
        # The ";" that ends the topic on the wire makes the match exact.
        self.command_subscriber.setsockopt_string(zmq.SUBSCRIBE, f"{self.node_id};")

        if getattr(self.node, "command_acknowledgments", False) and self.command_result_port:
            self.command_result_pusher = self.context.socket(zmq.PUSH)
            self.command_result_pusher.setsockopt(zmq.SNDHWM, self.max_pending_commands)
            self.command_result_pusher.setsockopt(zmq.SNDTIMEO, 100)
            self.command_result_pusher.connect(f"tcp://{self.databus_ip}:{self.command_result_port}")

    def _send_until_stopped(self, socket, message):
        # Retry backpressure without changing delivery during normal operation.
        while not self.stop_event.is_set():
            try:
                socket.send_string(message)
                return
            except zmq.Again:
                continue

    def _publish_command_result(self, envelope, outcome):
        if not getattr(self, "command_result_pusher", None):
            return
        result = {
            "schema": "urn:ai-nnc:envelope:1", "version": "1.0",
            "message_type": "command_result", "source": str(self.node_id),
            "target": "aic_controller", "correlation_id": envelope.get("correlation_id", ""),
            "lineage_id": envelope.get("lineage_id", ""),
            "idempotency_key": envelope.get("idempotency_key", ""), "ts": time.time(),
            "payload": outcome,
        }
        self._send_until_stopped(self.command_result_pusher, f"{self.node_id};{json.dumps(result)}")

    def _send_alive(self):
        if not self._registration_pending:
            msg = messages.alive.copy()
            msg["node_id"] = self.node_id
            self._send_msg(msg)
            if self._read_msg().get("msg_type") != "err_msg":
                return
        try:
            self._register_all()
        except RuntimeError as exc:
            print(f"[ALIVE] Registration incomplete, retrying next interval: {exc}")

    def _register_all(self):
        self._registration_pending = True
        self._register()
        self._register_pms()
        self._register_ctrls()
        self._registration_pending = False

    def _build_measurement_payload(self, measurements: dict) -> str:
        """Serialize a measurements dict to the v2 wire-format JSON string."""
        cid = str(uuid.uuid4())
        return json.dumps({
            "schema": "urn:ai-nnc:envelope:1",
            "version": "1.0",
            "message_type": "measurement",
            "source": str(self.node_id),
            "target": "controller",
            "correlation_id": cid,
            "lineage_id": cid,
            "idempotency_key": str(uuid.uuid4()),
            "ts": time.time(),
            "payload": measurements,
        })

    def _reserve_idempotency_key(self, key, envelope):
        """Reserve *key* before execution and return a cached outcome if available."""
        with self.idempotency_lock:
            entry = self.seen_idempotency.get(key)
            if entry is None:
                self.seen_idempotency[key] = {"outcome": None, "waiting_envelopes": []}
                return True, None

            if entry["outcome"] is None and envelope.get("ack_requested"):
                entry["waiting_envelopes"].append(envelope)
            return False, entry["outcome"]

    def _complete_idempotency_key(self, key, outcome):
        """Store an outcome and return duplicate ACK requests awaiting it."""
        with self.idempotency_lock:
            entry = self.seen_idempotency[key]
            entry["outcome"] = outcome
            waiting_envelopes = entry["waiting_envelopes"]
            entry["waiting_envelopes"] = []

            while len(self.seen_idempotency) > self.max_pending_commands:
                oldest_key, oldest = next(iter(self.seen_idempotency.items()))
                if oldest["outcome"] is None:
                    break
                self.seen_idempotency.pop(oldest_key)
            return waiting_envelopes

    def _measurement_loop(self):
        while not self.stop_event.is_set():
            try:
                measurements = self.node.poll_measurements()
                if measurements is not None:
                    payload = self._build_measurement_payload(measurements)
                    self._send_until_stopped(self.measurement_pusher, f"{self.node_id};{payload}")
            except Exception as e:
                print(f"[MEASUREMENTS] Error: {e}")
            self.stop_event.wait(self.node.measurement_interval)

    def _command_loop(self):
        while not self.stop_event.is_set():
            try:
                try:
                    message = self.command_subscriber.recv_string()
                except zmq.Again:
                    continue
                if self.stop_event.is_set():
                    break
                parts = message.split(";", 1)
                if len(parts) != 2:
                    continue
                if parts[0] != str(self.node_id):
                    continue  # addressed to another node: never apply it
                payload = json.loads(parts[1])
                envelope = payload if isinstance(payload, dict) and payload.get("schema") == "urn:ai-nnc:envelope:1" else None
                if envelope:
                    idem = envelope.get("idempotency_key")
                    if idem:
                        reserved, cached = self._reserve_idempotency_key(idem, envelope)
                        if not reserved:
                            if envelope.get("ack_requested") and cached:
                                self._publish_command_result(envelope, cached)
                            continue
                    payload = envelope.get("payload", {})
                try:
                    result = self.node.handle_command(payload)
                    if isinstance(result, CommandOutcome):
                        outcome = {"status": "acknowledged" if result.success else "nacked",
                                   "reason": result.reason, "details": result.details}
                    elif result is True:
                        outcome = {"status": "acknowledged", "reason": None, "details": {}}
                    else:
                        outcome = {"status": "nacked", "reason": "Command handler returned failure", "details": {}}
                except Exception as exc:
                    print(f"[COMMAND] Handler failed: {exc}")
                    outcome = {"status": "nacked", "reason": f"Handler raised {type(exc).__name__}", "details": {}}
                if envelope and idem:
                    waiting_envelopes = self._complete_idempotency_key(idem, outcome)
                if envelope and envelope.get("ack_requested"):
                    self._publish_command_result(envelope, outcome)
                for waiting_envelope in waiting_envelopes if envelope and idem else []:
                    self._publish_command_result(waiting_envelope, outcome)
            except Exception as e:
                if not self.stop_event.is_set():
                    print(f"[COMMAND] Error: {e}")

    def shutdown(self):
        self.stop_event.set()
        deadline = time.monotonic() + 2
        for worker in self._workers:
            worker.join(max(0, deadline - time.monotonic()))
            if worker.is_alive():
                raise RuntimeError("Node worker did not stop")
        for attr in ("registration_handle", "measurement_pusher", "command_subscriber", "command_result_pusher"):
            sock = getattr(self, attr, None)
            if sock is not None:
                sock.close(0)
        self.context.term()

    def run(self):
        self._workers = []
        try:
            self._connect_to_register()
            while not self.stop_event.is_set():
                try:
                    self._register_all()
                    break
                except RegistrationExpired:
                    self.stop_event.wait(self.alive_interval)
            if self.stop_event.is_set():
                return
            self._connect_to_databus()
            self._setup_command_listener()
            self.node.setup()

            targets = [self._measurement_loop]
            if self.node.available_controls and self.command_port:
                targets.append(self._command_loop)
            for target in targets:
                worker = threading.Thread(target=target, daemon=True)
                worker.start()
                self._workers.append(worker)

            while not self.stop_event.wait(self.alive_interval):
                self._send_alive()
        except (KeyboardInterrupt, RegistrationCancelled):
            pass
        finally:
            self.shutdown()
