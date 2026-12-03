# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""App failures retain request isolation and run the normal stop lifecycle."""

from collections import deque
import shutil
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "controller_components"))

from ai_nn_controller.AicController import AicController
from ai_nn_controller.command_receipts import CommandReceiptStore
from ai_nn_controller.command_results import CommandResult
from ai_nn_controller.decorators.agent_controlled import AgentRequest
from ai_nn_controller.jobs import AppJobRunner
from ai_nn_controller.managers.AicManager import AicManager
from ai_nn_controller.observability import observer_for


def _controller(app_class):
    controller = AicController.__new__(AicController)
    instance = app_class()
    controller.aic_app_instances = {app_class.u_name: instance}
    controller.app_states = {app_class.u_name: "running"}
    controller.app_threads = {}
    controller.command_receipts = CommandReceiptStore(max_entries=10, terminal_ttl=60)
    controller.message_queue = {}
    controller.stop_event = threading.Event()
    return controller, instance


def _start(controller, instance):
    thread = threading.Thread(target=controller._AicController__execute, args=(instance,), daemon=True)
    thread.start()
    return thread


def test_agent_handler_error_is_request_local_and_next_request_runs(monkeypatch):
    class App:
        u_name = "AgentIsolation"
        cell_ids = []
        read_measurements = {}
        control_loop_update_time = 0.01
        obs = observer_for("app", u_name)
        command_results = deque()
        send_commands = deque()
        agent_requests = deque()
        _job_runner = None

        @classmethod
        def process(cls, measurements):
            pass

        @classmethod
        def handle(cls, arguments, measurements):
            if arguments.get("raise"):
                raise ValueError("out of order")
            return {"ok": arguments["value"]}

    App._agent_handlers = {"act": App.handle}
    monkeypatch.setattr(AicManager, "aic_apps", {App.u_name: App})
    controller, instance = _controller(App)
    failed = AgentRequest(operation_name="act", arguments={"raise": True})
    succeeded = AgentRequest(operation_name="act", arguments={"value": 7})
    App.agent_requests.extend([failed, succeeded])
    worker = _start(controller, instance)
    try:
        assert failed.event.wait(2)
        assert succeeded.event.wait(2)
        assert failed.error == "out of order"
        assert succeeded.response == {"ok": 7}
        assert controller.get_app_state(App.u_name) == "running"
        assert worker.is_alive()
    finally:
        controller.update_app_state(App.u_name, "stopped")
        worker.join(timeout=2)


def test_fatal_error_uses_stop_hook_and_discards_previous_lifecycle(monkeypatch):
    blockers = threading.Event()
    started = [threading.Event(), threading.Event()]

    class App:
        u_name = "FailureCleanup"
        cell_ids = []
        read_measurements = {}
        control_loop_update_time = 0.01
        obs = observer_for("app", u_name)
        command_results = deque()
        send_commands = deque()
        agent_requests = deque()
        _job_runner = AppJobRunner()
        fail = True
        callbacks = []

        @classmethod
        def process(cls, measurements):
            if cls.fail:
                raise RuntimeError("fatal process error")

        @classmethod
        def on_job_completed(cls, job):
            cls.callbacks.append(job.id)

    class OtherApp:
        command_results = deque([CommandResult("other", 92, "OTHER", "acknowledged")])
        agent_requests = deque()
        _job_runner = None

    class HookController(AicController):
        stops = []

        def update_app_state(self, app_name, state):
            if state == "stopped":
                self.stops.append(app_name)
            return super().update_app_state(app_name, state)

    monkeypatch.setattr(AicManager, "aic_apps", {App.u_name: App, "Other": OtherApp})
    controller, instance = _controller(App)
    controller.__class__ = HookController
    controller.stops = []
    controller.aic_app_instances["Other"] = object()
    controller.app_states["Other"] = "running"
    for receipt_id, app_name in (("own", App.u_name), ("other", "Other")):
        controller.command_receipts.create({
            "receipt_id": receipt_id, "app_name": app_name, "status": "pending",
            "updated_at": 0, "deadline": float("inf"),
        })
    App.command_results.append(CommandResult("own", 91, "DEMO", "acknowledged"))
    request = AgentRequest(operation_name="waiting")
    App.agent_requests.append(request)
    runner = App._job_runner
    runner.resume()
    finished = runner.submit("finished", lambda: "old result")
    runner._futures[finished.id].result(timeout=2)

    def blocked(index):
        started[index].set()
        assert blockers.wait(3)
        return "late result"

    running = [runner.submit("running", lambda i=i: blocked(i)) for i in range(2)]
    for event in started:
        assert event.wait(2)
    queued = runner.submit("queued", lambda: "must not run")

    # A command callback is also fatal and must use the same cleanup route.
    @classmethod
    def bad_callback(cls, result):
        raise RuntimeError("fatal command callback")

    App.on_command_result = bad_callback
    worker = _start(controller, instance)
    try:
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert controller.stops == [App.u_name]
        assert controller.get_app_state(App.u_name) == "stopped"
        assert request.event.is_set() and "stopped" in request.error
        # Receipts stay queryable; only the stopped app's callback queue is discarded.
        assert controller.get_command_receipt("own")["status"] == "pending"
        assert controller.get_command_receipt("other")["status"] == "pending"
        assert not App.command_results
        assert len(OtherApp.command_results) == 1
        assert runner.get(queued.id)["state"] == "cancelled"
        assert all(runner.get(job.id)["state"] == "cancelled" for job in running)
        assert runner.drain_completed() == []

        App.fail = False
        App.on_command_result = classmethod(lambda cls, result: None)
        controller.update_app_state(App.u_name, "running")
        blockers.set()
        for job in running:
            runner._futures[job.id].result(timeout=2)
        assert runner.drain_completed() == []
        assert App.callbacks == []
        assert controller.get_app_state(App.u_name) == "running"
    finally:
        blockers.set()
        controller.update_app_state(App.u_name, "stopped")
        runner.shutdown()
        thread = controller.app_threads.get(App.u_name)
        if thread:
            thread.join(timeout=2)


def test_process_failure_stops_even_when_failure_metric_raises(monkeypatch):
    class App:
        u_name = "ProcessFailure"
        cell_ids = []
        read_measurements = {}
        control_loop_update_time = 0.01
        obs = observer_for("app", u_name)
        command_results = deque()
        send_commands = deque()
        agent_requests = deque()
        _job_runner = None

        @classmethod
        def process(cls, measurements):
            raise RuntimeError("broken cycle")

    class HookController(AicController):
        def update_app_state(self, app_name, state):
            self.stop_called = state == "stopped"
            return super().update_app_state(app_name, state)

    monkeypatch.setattr(AicManager, "aic_apps", {App.u_name: App})
    monkeypatch.setattr(App.obs.metrics, "increment", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("metric failed")))
    controller, instance = _controller(App)
    controller.__class__ = HookController
    controller.stop_called = False
    worker = _start(controller, instance)
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert controller.stop_called
    assert controller.get_app_state(App.u_name) == "stopped"


def test_public_root_exports_in_installed_package(tmp_path):
    root = Path(__file__).resolve().parents[2]
    target = tmp_path / "site"
    source = tmp_path / "source"
    shutil.copytree(
        root / "controller_components" / "ai_nn_controller", source,
        ignore=shutil.ignore_patterns("build", "*.egg-info", "__pycache__"),
    )
    install = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-deps", "--no-build-isolation",
         "--disable-pip-version-check", "--target", str(target),
         str(source)],
        capture_output=True, text=True, timeout=90,
    )
    assert install.returncode == 0, install.stderr
    import os
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(target)
    check = subprocess.run(
        [sys.executable, "-c", "from ai_nn_controller import Secret, bind_context, current_context; "
         "assert 'Secret' in __import__('ai_nn_controller').__all__; "
         "assert Secret('x').reveal() == 'x'; "
         "assert current_context() == {}; "
         "\nwith bind_context(correlation_id='smoke'): assert current_context()['correlation_id'] == 'smoke'"],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30,
    )
    assert check.returncode == 0, check.stderr
