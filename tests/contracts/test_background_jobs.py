# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Contracts for the intentionally small background-job API."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
package = types.ModuleType("ai_nn_controller")
package.__path__ = [str(ROOT / "controller_components" / "ai_nn_controller")]
sys.modules.setdefault("ai_nn_controller", package)

from ai_nn_controller.decorators.background_job import background_job, has_background_jobs, validate_background_jobs
from ai_nn_controller.jobs import AppJobRunner
from ai_nn_controller.mcp.tool_generator import MCPToolGenerator
from ai_nn_controller.mcp.tool_registry import MCPToolRegistry


def test_runner_uses_fixed_bounds_and_reports_completion():
    runner = AppJobRunner()
    assert (runner.workers, runner.queue_size, runner.history_size) == (2, 16, 100)
    runner.resume()
    job = runner.submit("work", lambda: {"ok": True})
    runner._futures[job.id].result(timeout=2)
    completed = runner.drain_completed()
    assert completed[0].state == "succeeded"
    assert runner.get(job.id)["result"] == {"ok": True}


def test_runner_errors_are_type_and_message_and_capacity_is_runtime_error():
    runner = AppJobRunner()
    with pytest.raises(RuntimeError, match="only be submitted"):
        runner.submit("work", lambda: None)
    runner.resume()
    for _ in range(runner.workers + runner.queue_size):
        runner._capacity.acquire(blocking=False)
    with pytest.raises(RuntimeError, match="capacity reached"):
        runner.submit("work", lambda: None)
    for _ in range(runner.workers + runner.queue_size):
        runner._capacity.release()
    job = runner.submit("bad", lambda: (_ for _ in ()).throw(ValueError("bad input")))
    runner._futures[job.id].result(timeout=2)
    assert runner.drain_completed()[0].error == "ValueError: bad input"


def test_only_classmethod_background_jobs_are_valid():
    class Valid:
        @classmethod
        @background_job
        def work(cls):
            return None

    validate_background_jobs(Valid)
    assert has_background_jobs(Valid)

    class Invalid:
        @staticmethod
        @background_job
        def work():
            return None

    with pytest.raises(TypeError, match="must also use @classmethod"):
        validate_background_jobs(Invalid)


def test_history_is_trimmed_after_completion_callbacks_are_drained():
    runner = AppJobRunner()
    runner.history_size = 1
    runner.resume()
    first = runner.submit("one", lambda: 1)
    runner._futures[first.id].result(timeout=2)
    runner.drain_completed()
    second = runner.submit("two", lambda: 2)
    runner._futures[second.id].result(timeout=2)
    runner.drain_completed()
    assert runner.get(first.id) is None
    assert runner.get(second.id)["state"] == "succeeded"


def test_stop_discards_completion_waiting_for_the_control_loop():
    runner = AppJobRunner()
    runner.resume()
    job = runner.submit("done", lambda: "done")
    runner._futures[job.id].result(timeout=2)

    runner.cancel_all()
    runner.resume()

    assert runner.drain_completed() == []


def test_only_get_job_tool_is_generated_for_participating_apps():
    MCPToolRegistry.clear()

    class JobApp:
        read_measurements = {}
        control_functions = {}
        _agent_handlers = {}
        _has_background_jobs = True

    class Manager:
        @classmethod
        def get_job(cls, app_name, job_id):
            return {"id": job_id, "app": app_name}

        @classmethod
        def get_app_state(cls, app_name):
            return "running"

        @classmethod
        def update_state(cls, app_name, state):
            return {"app": app_name, "state": state}

    tools = MCPToolGenerator.generate_tools_for_app("Jobs", JobApp, Manager)
    names = [tool.name for tool in tools]
    assert "Jobs_get_job" in names
    assert "Jobs_list_jobs" not in names
    handler = next(tool.handler for tool in tools if tool.name == "Jobs_get_job")
    assert asyncio.run(handler({"job_id": "job-7"})) == {"id": "job-7", "app": "Jobs"}
