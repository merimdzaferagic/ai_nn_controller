# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

from collections import deque
import json
import os
import threading
import time
import uuid

import zmq

from .RegisterAicApp import RegisterAicApp
from .aic_setup import check_entropy
from .arbitration import CommandArbitrator
from .command_receipts import CommandReceiptStore
from .command_results import CommandResult, app_consumes_command_results
from .config import AicConfig, vprint
from .decorators.command_validator import validate_command
from .enums import *
from .helpers.Validator import Validator
from .jobs import AppJobRunner
from .managers.AicManager import AicManager
from .mcp.tool_generator import MCPToolGenerator
from .observability import structured_log
from .observations import ObservationStore, observations_per_node
from .plugin_framework import PluginManager, load_plugin_entrypoints, validate_app_plugins
from .plugins import CapabilityMetadata, PluginRegistry, load_app_entrypoints
from .protocol import MessageEnvelope, decode_message, encode_message
from .registry import execute_command, has_command
from .safety import SafetyPolicyEngine


class AicController:
    # Set at startup when the optional observation export is on.
    observations = None

    # Serialize startup with shutdown, including the API background startup.
    @property
    def _startup_lock(self):
        return self.__dict__.setdefault("_worker_lock", threading.RLock())

    def _start_worker(self, target, *args):
        with self._startup_lock:
            if self.stop_event.is_set():
                raise RuntimeError("Controller is stopping")
            worker = threading.Thread(target=target, args=args, daemon=True)
            self._workers = [t for t in getattr(self, "_workers", ()) if t.is_alive()]
            worker.start()
            self._workers.append(worker)
            return worker

    def __init__(self, with_api: bool = False, api_host: str = "0.0.0.0", api_port: int = 8000, verbose: bool = False):
        AicConfig.set_verbose(verbose)
        self.verbose = verbose
        self.with_api = with_api
        self.api_host = api_host
        self.api_port = api_port

        self.max_queue_size = int(os.getenv("AIC_MAX_QUEUE_SIZE", "500"))
        self.command_ack_timeout = float(os.getenv("AIC_COMMAND_ACK_TIMEOUT_SECONDS", "5"))
        if self.command_ack_timeout <= 0:
            raise ValueError("AIC_COMMAND_ACK_TIMEOUT_SECONDS must be greater than zero")
        self.command_receipts = CommandReceiptStore(
            int(os.getenv("AIC_MAX_COMMAND_RECEIPTS", "1000")),
            int(os.getenv("AIC_COMMAND_RECEIPT_TTL_SECONDS", "3600")),
        )
        observations_per_node()  # refuse an invalid setting before connecting to anything
        self.stop_event = threading.Event()
        self.policy_engine = SafetyPolicyEngine()
        self.arbitrator = CommandArbitrator(strategy=os.getenv("AIC_ARBITRATION_STRATEGY", "last_write_wins"))

        self.aic_apps = []
        self.aic_app_instances = {}
        self.app_states = {}
        self.app_threads = {}
        self.subscribed_topics = set()
        self.topics = []
        self.message_queue = {}

        # Plugins must load before apps so required_plugins can be validated.
        load_plugin_entrypoints()
        load_app_entrypoints()

        # Refresh MCP control-tool schemas now that register_specific_commands()
        # has run. The @aic_app decorator generates tools at import time before
        # commands are registered, so schemas fall back to the generic
        # {node_id, payload} shape. Re-generating here replaces those fallbacks
        # with the real per-field schemas (amp_type, target_gain, etc.).
        for app_name, app_class in AicManager.aic_apps.items():
            MCPToolGenerator.refresh_control_tools(app_name, app_class, AicManager)

        AicManager.set_controller(self)
        for aic_app in AicManager.aic_apps.values():
            Validator.validate_aic_app(aic_app)
            validate_app_plugins(aic_app)

        # Connect every loaded plugin now that validation passed.
        self._connected_plugins = self._connect_plugins()

        PluginRegistry.register(CapabilityMetadata(
            name="AicController",
            plugin_type="controller",
            capabilities=["v2"],
            extra={"max_queue": self.max_queue_size},
        ))

        # Register each loaded plugin in the capability catalogue.
        for plugin_name, plugin_class in PluginManager.all_plugins().items():
            PluginRegistry.register(CapabilityMetadata(
                name=plugin_name,
                plugin_type="plugin",
                capabilities=[],
                extra={"plugin_type": getattr(plugin_class, "plugin_type", "generic")},
            ))

        register_aic_app_inst = RegisterAicApp()
        for aic_app in AicManager.aic_apps.values():
            register_aic_app_inst.register_aic_app(aic_app)

        broker_info = register_aic_app_inst.get_broker_info()
        databus_ip = broker_info["databus_ip"]
        listen_port = broker_info["listen_port"]
        command_port = broker_info["command_port"]
        result_port = broker_info.get("command_result_port")
        self.node_capabilities = broker_info.get("node_capabilities", {})

        self.sub_socket = f"tcp://{databus_ip}:{listen_port}"
        self.command_push_socket = f"tcp://{databus_ip}:{command_port}"
        self.command_result_sub_socket = f"tcp://{databus_ip}:{result_port}" if result_port else None

        check_entropy()
        self.connect()

    @staticmethod
    def _connect_plugins():
        """Connect plugins in registration order and roll back partial startup."""
        connected = []
        for plugin_name, plugin_class in PluginManager.all_plugins().items():
            try:
                with plugin_class.obs.observe("connect"):
                    plugin_class.connect()
            except Exception as exc:
                AicController._disconnect_plugins(
                    [*connected, (plugin_name, plugin_class)]
                )
                raise RuntimeError(
                    f"Plugin '{plugin_name}' connect() failed: {type(exc).__name__}: {exc}"
                ) from exc
            connected.append((plugin_name, plugin_class))
        return connected

    @staticmethod
    def _disconnect_plugins(plugins):
        """Best-effort disconnect in reverse connection order."""
        for plugin_name, plugin_class in reversed(list(plugins)):
            try:
                with plugin_class.obs.observe("disconnect"):
                    plugin_class.disconnect()
            except Exception as exc:
                vprint(f"[AicController] Plugin '{plugin_name}' disconnect() error: {exc}")

    def _disconnect_connected_plugins(self):
        """Disconnect this controller's plugins once, even across repeated shutdowns."""
        connected = getattr(self, "_connected_plugins", [])
        self._connected_plugins = []
        self._disconnect_plugins(connected)

    def connect(self):
        self.context = zmq.Context()
        self.consumer = self.context.socket(zmq.SUB)
        self.consumer.connect(self.sub_socket)
        self.consumer.setsockopt(zmq.LINGER, 0)
        self.consumer.setsockopt(zmq.RCVTIMEO, 1000)  # 1 s timeout so stop_event is checked

        self.command_pusher = self.context.socket(zmq.PUSH)
        self.command_pusher.setsockopt(zmq.SNDTIMEO, 100)
        self.command_pusher.connect(self.command_push_socket)
        self.command_result_subscriber = None
        if self.command_result_sub_socket:
            self.command_result_subscriber = self.context.socket(zmq.SUB)
            self.command_result_subscriber.connect(self.command_result_sub_socket)
            self.command_result_subscriber.setsockopt(zmq.LINGER, 0)
            self.command_result_subscriber.setsockopt(zmq.RCVTIMEO, 1000)
        time.sleep(0.2)

    def read_message(self):
        message_count = 0
        while not self.stop_event.is_set():
            try:
                message = self.consumer.recv().decode("utf-8")
                message_count += 1
                topic, payload = message.split(";", 1)
                read_topic = int(topic)

                decoded = decode_message(payload)
                body = decoded.get("payload", decoded) if isinstance(decoded, dict) else decoded
                correlation_id = decoded.get("correlation_id") if isinstance(decoded, dict) else None

                if read_topic in self.message_queue:
                    for aic_app_name in self.message_queue[read_topic]:
                        if self.app_states.get(aic_app_name) != "running":
                            continue
                        queue = self.message_queue[read_topic][aic_app_name]
                        if len(queue) >= self.max_queue_size:
                            queue.popleft()
                            structured_log("queue_backpressure_drop", level="WARN", topic=read_topic, app=aic_app_name)
                            app_class = AicManager.aic_apps.get(aic_app_name)
                            if app_class is not None:
                                app_class.obs.metrics.increment(
                                    "aic_queue_drops_total", queue="measurements", node_id=read_topic
                                )
                        queue.append(body)
                        if correlation_id:
                            structured_log("measurement_ingress", topic=read_topic, app=aic_app_name, correlation_id=correlation_id)
                # Last, so that a failure here cannot keep a message from an app.
                if self.observations is not None:
                    self.observations.record(read_topic, payload)
            except zmq.Again:
                continue  # RCVTIMEO expired — re-check stop_event
            except Exception as e:
                if not self.stop_event.is_set():
                    vprint(f"[READ_MESSAGE] Error: {e}")

    def _node_supports_ack(self, node_id):
        return bool(self.node_capabilities.get(int(node_id), {}).get("command_acknowledgments", False))

    @property
    def _send_lock(self):
        return self.__dict__.setdefault("_command_lock", threading.Lock())

    def send_command(self, node_id, command_payload, *, correlation_id=None, lineage_id=None, idempotency_key=None,
                     app_name=None, command_name=None):
        if isinstance(command_payload, dict):
            payload = command_payload
        elif isinstance(command_payload, str):
            payload = json.loads(command_payload)
        else:
            payload = {"value": command_payload}

        effective_correlation_id = correlation_id or str(uuid.uuid4())
        app_class = AicManager.aic_apps.get(app_name) if app_name else None
        tracked = bool(app_consumes_command_results(app_class) and self._node_supports_ack(node_id))
        app_timeout = getattr(app_class, "command_ack_timeout_seconds", None)
        timeout = float(self.command_ack_timeout if app_timeout is None else app_timeout)
        if timeout <= 0:
            raise ValueError(f"command_ack_timeout_seconds for {app_name} must be greater than zero")
        now = time.time()
        receipt = {
            "receipt_id": effective_correlation_id, "correlation_id": effective_correlation_id,
            "idempotency_key": idempotency_key or effective_correlation_id, "app_name": app_name,
            "node_id": int(node_id), "command_name": command_name, "status": "pending" if tracked else "sent",
            "delivery_mode": "acknowledged" if tracked else "fire_and_forget", "reason": None,
            "details": {}, "created_at": now, "updated_at": now,
            "deadline": now + timeout,
        }
        envelope = MessageEnvelope(
            message_type="command",
            source="aic_controller",
            target=str(node_id),
            correlation_id=effective_correlation_id,
            lineage_id=lineage_id or "",
            idempotency_key=receipt["idempotency_key"], ack_requested=tracked,
            payload=payload,
        )
        wire_payload = encode_message(envelope)
        message = f"{node_id};{wire_payload}"
        # API requests and application loops share this PUSH socket.
        with self._send_lock:
            stop = getattr(self, "stop_event", None)
            poll = getattr(self.command_pusher, "poll", None)
            while stop is None or not stop.is_set():
                if poll is None or poll(100, zmq.POLLOUT):
                    break
            else:
                raise RuntimeError("Controller is stopping")
            # Return this snapshot: the stored receipt can complete before we return.
            snapshot = self.command_receipts.create(receipt)
            while True:
                try:
                    self.command_pusher.send_string(message)
                    break
                except zmq.Again:
                    if stop is not None and stop.is_set():
                        raise RuntimeError("Controller is stopping")
        structured_log("command_egress", node_id=node_id, correlation_id=effective_correlation_id, ack_requested=tracked)
        if app_class is not None:
            app_class.obs.metrics.increment(
                "aic_commands_total",
                node_id=node_id,
                delivery=receipt["delivery_mode"],
            )
        return snapshot

    def get_command_receipt(self, receipt_id):
        return self.command_receipts.get(receipt_id)

    def list_command_receipts(self, status=None, limit=100, app_name=None):
        return self.command_receipts.list(
            status,
            min(max(int(limit), 1), 1000),
            app_name,
        )

    def _queue_command_result(self, receipt):
        """Record a terminal receipt and queue its callback for a live, opted-in app."""
        app_name = receipt.get("app_name")
        app_class = AicManager.aic_apps.get(app_name)
        if app_class is None:
            return
        app_class.obs.metrics.increment(
            "aic_command_results_total", node_id=receipt["node_id"], status=receipt["status"]
        )
        # The receipt stays queryable; a stopped app does not receive callbacks
        # for commands from its previous run.
        if app_consumes_command_results(app_class) and self.app_states.get(app_name) != "stopped":
            app_class.command_results.append(CommandResult.from_receipt(receipt))

    def _monitor_command_receipts(self):
        """Expire tracked commands independently of application run state."""
        while not self.stop_event.wait(0.25):
            for receipt in self.command_receipts.expire_pending():
                self._queue_command_result(receipt)

    def read_command_results(self):
        while not self.stop_event.is_set():
            try:
                message = self.command_result_subscriber.recv_string()
                topic, raw = message.split(";", 1)
                result = decode_message(raw)
                if result.get("message_type") != "command_result":
                    continue
                receipt = self.command_receipts.get(result.get("correlation_id", ""))
                payload = result.get("payload", {})
                if (not receipt or str(receipt["node_id"]) != topic or
                        result.get("idempotency_key") != receipt["idempotency_key"] or
                        payload.get("status") not in {"acknowledged", "nacked"}):
                    structured_log("command_result_dropped", level="WARN", correlation_id=result.get("correlation_id"))
                    continue
                completed = self.command_receipts.complete(receipt["receipt_id"], payload["status"],
                                                           payload.get("reason"), payload.get("details"))
                if completed:
                    self._queue_command_result(completed)
            except zmq.Again:
                continue
            except Exception as exc:
                if not self.stop_event.is_set():
                    vprint(f"[COMMAND_RESULT] Error: {exc}")

    def __aic_app_setup(self):
        for name, aic_app in AicManager.aic_apps.items():
            temp_aic_app = aic_app()
            self.aic_apps.append(temp_aic_app)
            self.aic_app_instances[name] = temp_aic_app
            self.app_states[name] = "stopped"
            if getattr(aic_app, "_has_background_jobs", False):
                aic_app._job_runner = AppJobRunner()
            for topic in temp_aic_app.cell_ids:
                self.topics.append(topic)
            control_functions = getattr(aic_app, "control_functions", {}) or {}
            command_capabilities = sorted({cmd for commands in control_functions.values() for cmd in commands})
            PluginRegistry.register(CapabilityMetadata(
                name=name,
                plugin_type="app",
                capabilities=command_capabilities,
                extra={"cell_ids": list(temp_aic_app.cell_ids)},
            ))
            # Inject live plugin references so process() can call cls.plugins["Name"]
            aic_app.plugins = {
                p: PluginManager.get(p)
                for p in getattr(aic_app, "required_plugins", [])
            }
        self.topics = list(set(self.topics))

    def _fail_pending_agent_requests(self, app_name: str, reason: str):
        app_class = AicManager.aic_apps.get(app_name)
        if not app_class or not hasattr(app_class, "agent_requests"):
            return 0

        failed = 0
        while app_class.agent_requests:
            request = app_class.agent_requests.popleft()
            request.error = reason
            request.event.set()
            failed += 1

        if failed:
            structured_log("agent_requests_drained", level="WARN", app=app_name, drained=failed, reason=reason)
        return failed

    def update_app_state(self, app_name: str, state: str):
        if app_name not in self.aic_app_instances:
            raise ValueError(f"Application {app_name} does not exist")

        old_state = self.app_states[app_name]
        app_class = AicManager.aic_apps[app_name]
        if state == "running" and old_state == "stopped":
            if getattr(app_class, "_job_runner", None) is not None:
                app_class._job_runner.resume()
            self.app_states[app_name] = "running"
            self.app_threads[app_name] = self._start_worker(self.__execute, self.aic_app_instances[app_name])
        elif state in ("paused", "stopped", "running"):
            self.app_states[app_name] = state
            if state == "stopped":
                app_class.command_results.clear()
                if getattr(app_class, "_job_runner", None) is not None:
                    app_class._job_runner.cancel_all()
                self._fail_pending_agent_requests(
                    app_name,
                    f"App '{app_name}' is stopped. Request cancelled.",
                )
        else:
            raise ValueError("Invalid state")
        return {"app": app_name, "state": state, "previous_state": old_state}

    def get_app_state(self, app_name: str):
        if app_name not in self.app_states:
            raise ValueError(f"Application {app_name} does not exist")
        return self.app_states[app_name]

    def get_app_measurements(self, app_name: str):
        if app_name not in self.aic_app_instances:
            raise ValueError(f"Application {app_name} does not exist")
        app = self.aic_app_instances[app_name]
        measurements = {}
        for topic in app.cell_ids:
            if topic in self.message_queue and app.u_name in self.message_queue[topic]:
                queue = self.message_queue[topic][app.u_name]
                measurements[topic] = queue[-1] if queue else None
        return measurements

    def get_job(self, app_name: str, job_id: str):
        app_class = AicManager.aic_apps.get(app_name)
        runner = getattr(app_class, "_job_runner", None) if app_class else None
        return runner.get(job_id) if runner else None

    def send_manual_control(self, app_name: str, node_id: int, command: dict):
        if app_name not in self.aic_app_instances:
            raise ValueError(f"Application {app_name} does not exist")
        app = self.aic_app_instances[app_name]
        if node_id not in app.cell_ids:
            raise ValueError(f"Node {node_id} is not monitored by app {app_name}")

        cmd_name = command.get("command")
        cmd_payload = command.get("payload", {})
        app_class = AicManager.aic_apps.get(app_name)

        if cmd_name:
            validation_params = {"node_id": node_id, **cmd_payload}
            is_valid, error_msg = validate_command(app_name, app_class, cmd_name, validation_params)
            if not is_valid:
                return {"status": "rejected", "reason": error_msg, "command": command}

        allowed, reason = self.policy_engine.enforce(cmd_name or "unknown")
        if not allowed:
            return {"status": "rejected", "reason": reason, "command": command}
        allowed, reason = self.arbitrator.allow(node_id, cmd_name or "unknown", cmd_payload)
        if not allowed:
            return {"status": "rejected", "reason": reason, "command": command}

        if not cmd_name or not has_command(cmd_name):
            return {"status": "rejected", "reason": f"Unknown command: {cmd_name}", "command": command}

        node_payload = execute_command(cmd_name, node_id, cmd_payload)
        receipt = self.send_command(node_id, node_payload, correlation_id=str(uuid.uuid4()),
                                    app_name=app_name, command_name=cmd_name)
        return {"status": receipt["status"], "command": {"command": cmd_name, "payload": cmd_payload}, "receipt": receipt}

    def collect_measurements(self, aic_app):
        measurements = {}
        if aic_app.read_measurements:
            for topic in aic_app.cell_ids:
                if topic not in measurements:
                    measurements[topic] = []
                topic_measurements = aic_app.read_measurements.get(topic, [])
                queue = self.message_queue.get(topic, {}).get(aic_app.u_name)
                if queue is None:
                    continue
                while True:
                    try:
                        msg = queue.popleft()
                    except IndexError:
                        break
                    if MeasurementsHandler.ALL_MEASUREMENTS in topic_measurements:
                        measurements[topic].append(dict(msg.items()))
                    else:
                        filtered = dict(filter(lambda elem: elem[0] in topic_measurements, msg.items()))
                        measurements[topic].append(filtered)
        return measurements

    def process_commands(self, aic_app):
        app_class = AicManager.aic_apps.get(aic_app.u_name)
        while aic_app.send_commands:
            command = aic_app.send_commands.popleft()
            cmd_name = command[0]
            cmd_data = command[1]
            if not (isinstance(cmd_data, dict) and "node_id" in cmd_data):
                continue
            node_id = cmd_data.get("node_id")
            value = cmd_data.get("value", {})
            cmd_name_str = cmd_name if isinstance(cmd_name, str) else (cmd_name.name if hasattr(cmd_name, "name") else str(cmd_name))

            is_valid, error_msg = validate_command(aic_app.u_name, app_class, cmd_name_str, {"node_id": node_id, **value})
            if not is_valid:
                continue
            allowed, _ = self.policy_engine.enforce(cmd_name_str)
            if not allowed:
                continue
            allowed, _ = self.arbitrator.allow(node_id, cmd_name_str, value)
            if not allowed:
                continue

            if has_command(cmd_name_str):
                payload = execute_command(cmd_name_str, node_id, value)
                # Entries appended to the queue directly have no ID yet. Use each ID
                # once, so an entry appended again is not dropped as a duplicate.
                command_id = getattr(command, "command_id", None)
                if command_id:
                    command.command_id = None
                else:
                    command_id = str(uuid.uuid4())
                self.send_command(node_id, payload, correlation_id=command_id,
                                  app_name=aic_app.u_name, command_name=cmd_name_str)

    def process_agent_requests(self, aic_app, measurements):
        app_class = AicManager.aic_apps.get(aic_app.u_name)
        if not app_class or not hasattr(app_class, "agent_requests"):
            return

        if self.app_states.get(aic_app.u_name) != "running":
            self._fail_pending_agent_requests(
                aic_app.u_name,
                f"App '{aic_app.u_name}' is stopped. Request cancelled.",
            )
            return

        while app_class.agent_requests:
            request = app_class.agent_requests.popleft()
            try:
                handlers = getattr(app_class, "_agent_handlers", {})
                handler = handlers.get(request.operation_name)
                if handler is None:
                    request.error = f"No handler found for operation {request.operation_name}"
                else:
                    request.response = handler(request.arguments, measurements)
            except Exception as e:
                request.error = str(e)
                try:
                    structured_log(
                        "agent_request_failed", level="ERROR", app=aic_app.u_name,
                        operation=request.operation_name,
                        exception={"type": type(e).__name__, "message": str(e)},
                    )
                except Exception:
                    # Request completion must not depend on diagnostics.
                    pass
            finally:
                request.event.set()

    def __set_topics(self):
        for topic in self.topics:
            # "<id>;" and not "<id>": ZeroMQ matches by prefix, and the ";" that ends
            # the topic on the wire keeps node 3 from also receiving node 301's messages.
            self.consumer.setsockopt(zmq.SUBSCRIBE, b"%d;" % topic)
            self.message_queue[topic] = {}
            for aic_app in self.aic_apps:
                if topic in aic_app.cell_ids:
                    self.message_queue[topic][aic_app.u_name] = deque(maxlen=self.max_queue_size)

    def process_completed_jobs(self, aic_app):
        runner = getattr(aic_app.__class__, "_job_runner", None)
        if runner is None:
            return
        for job in runner.drain_completed():
            with aic_app.obs.observe("job_completion_callback", job=job.name, state=job.state):
                aic_app.on_job_completed(job)

    def __execute(self, aic_app):
        while not self.stop_event.is_set():
            app_state = self.app_states.get(aic_app.u_name, "stopped")
            if app_state == "stopped":
                self._fail_pending_agent_requests(
                    aic_app.u_name,
                    f"App '{aic_app.u_name}' is stopped. Request cancelled.",
                )
                break
            if app_state == "paused":
                self.stop_event.wait(1)
                continue

            try:
                while aic_app.__class__.command_results:
                    with aic_app.obs.observe("command_result_callback"):
                        aic_app.on_command_result(aic_app.__class__.command_results.popleft())
                measurements = self.collect_measurements(aic_app)
                with aic_app.obs.observe("process"):
                    aic_app.process(measurements)
                if self.stop_event.is_set():
                    break
                self.process_agent_requests(aic_app, measurements)
                self.process_completed_jobs(aic_app)
                self.process_commands(aic_app)
            except Exception as exc:
                try:
                    aic_app.obs.metrics.increment(
                        "aic_app_failures_total", callback=type(exc).__name__
                    )
                    structured_log(
                        "app_worker_failed", level="ERROR", app=aic_app.u_name,
                        exception={"type": type(exc).__name__, "message": str(exc)},
                    )
                except Exception:
                    # A diagnostic failure cannot skip the normal stop lifecycle.
                    pass
                finally:
                    self.update_app_state(aic_app.u_name, "stopped")
                break
            self.stop_event.wait(aic_app.control_loop_update_time)

    def discover_capabilities(self):
        return PluginRegistry.discover()

    def run(self):
        if self.with_api:
            self._run_with_api()
        else:
            self._run_controller_only()

    def _subscribe_command_results(self):
        """Subscribe to the command results of every node the apps use, by exact id."""
        for topic in self.topics:
            self.command_result_subscriber.setsockopt(zmq.SUBSCRIBE, f"{topic};".encode())

    def _run_controller_only(self):
        with self._startup_lock:
            if self.stop_event.is_set():
                return
            self.__aic_app_setup()
            self.__set_topics()
            retained = observations_per_node()
            if retained:
                self.observations = ObservationStore(self.aic_apps, retained)
            self._start_worker(self.read_message)
            self._start_worker(self._monitor_command_receipts)
            if self.command_result_subscriber is not None:
                self._subscribe_command_results()
                self._start_worker(self.read_command_results)
        self.stop_event.wait()

    def _run_with_api(self):
        from .server import create_app
        import uvicorn
        app = create_app(self)
        uvicorn.run(app, host=self.api_host, port=self.api_port)

    def shutdown(self):
        with self._startup_lock:
            self.stop_event.set()
            workers = list(getattr(self, "_workers", ()))
        deadline = time.monotonic() + 2
        for worker in workers:
            worker.join(max(0, deadline - time.monotonic()))
            if worker.is_alive():
                raise RuntimeError("Controller worker did not stop")
        for app_class in AicManager.aic_apps.values():
            if getattr(app_class, "_job_runner", None) is not None:
                app_class._job_runner.shutdown()
        self._disconnect_connected_plugins()
        try:
            if hasattr(self, "consumer"):
                self.consumer.close(0)
            if hasattr(self, "command_pusher"):
                with self._send_lock:
                    self.command_pusher.close(0)
            if hasattr(self, "command_result_subscriber") and self.command_result_subscriber is not None:
                self.command_result_subscriber.close(0)
            if hasattr(self, "context"):
                self.context.term()
        except Exception as exc:
            vprint(f"[AicController] Shutdown cleanup error: {exc}")
