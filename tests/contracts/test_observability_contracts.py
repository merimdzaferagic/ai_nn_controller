# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Contracts for the lean app/plugin observability API."""

from __future__ import annotations

import json
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import types

import pytest


ROOT = Path(__file__).resolve().parents[2]
FRAMEWORK_PACKAGE = ROOT / "controller_components" / "ai_nn_controller"
framework_namespace = types.ModuleType("ai_nn_controller")
framework_namespace.__path__ = [str(FRAMEWORK_PACKAGE)]
sys.modules.setdefault("ai_nn_controller", framework_namespace)

from ai_nn_controller.observability import (
    GLOBAL_METRICS,
    MetricRegistry,
    Observer,
    attach_observer,
    bind_context,
    current_context,
    structured_log,
)
from ai_nn_controller.config import AicConfig
from ai_nn_controller.plugin_framework.secrets import Secret


@pytest.fixture(autouse=True)
def clean_observability(monkeypatch):
    GLOBAL_METRICS.clear()
    AicConfig.set_verbose(False)
    yield
    GLOBAL_METRICS.clear()
    AicConfig.set_verbose(False)


def test_context_nests_and_restores_after_errors():
    assert current_context() == {}
    with bind_context(correlation_id="outer"):
        assert current_context() == {"correlation_id": "outer"}
        with pytest.raises(RuntimeError):
            with bind_context(operation="inner"):
                assert current_context() == {"correlation_id": "outer", "operation": "inner"}
                raise RuntimeError("failed")
        assert current_context() == {"correlation_id": "outer"}
    assert current_context() == {}


def test_structured_logs_redact_explicit_secrets_and_exact_keys(capsys):
    with bind_context(correlation_id="request-7"):
        structured_log(
            "upstream_failed",
            credential=Secret("TOPSECRET"),
            authorization="Bearer hunter2",
            authorization_latency_ms=12,
            target="https://internal.example/path",
        )

    record = json.loads(capsys.readouterr().out)
    rendered = json.dumps(record)
    assert record["correlation_id"] == "request-7"
    assert "TOPSECRET" not in rendered
    assert "hunter2" not in rendered
    assert record["authorization_latency_ms"] == 12
    assert record["target"] == "https://internal.example/path"


def test_log_format_environment_variable_is_ignored(monkeypatch, capsys):
    monkeypatch.setenv("AIC_LOG_FORMAT", "console")
    structured_log("unsafe\n\033[31mevent", detail="line one\nline two")
    record = json.loads(capsys.readouterr().out)
    assert record["event"] == "unsafe\n\033[31mevent"
    assert record["detail"] == "line one\nline two"


def test_controller_verbose_flag_controls_debug_records(capsys):
    structured_log("hidden", level="DEBUG")
    assert capsys.readouterr().out == ""

    AicConfig.set_verbose(True)
    structured_log("visible", level="DEBUG")
    assert json.loads(capsys.readouterr().out)["event"] == "visible"


def test_observe_is_silent_on_success_and_records_summary(capsys):
    registry = MetricRegistry(max_series=10)
    observer = Observer(registry, component="app", app="Demo")

    with observer.observe("calculate", item="alpha"):
        assert current_context()["operation"] == "calculate"

    assert capsys.readouterr().out == ""
    snapshot = registry.snapshot(app="Demo")
    assert snapshot["series_count"] == 2
    assert {series["name"] for series in snapshot["series"]} == {
        "aic_operations_total",
        "aic_operation_duration_seconds",
    }
    assert all(series["labels"]["status"] == "success" for series in snapshot["series"])


def test_observe_logs_failure_with_verbose_frames_and_reraises(capsys):
    AicConfig.set_verbose(True)
    registry = MetricRegistry(max_series=10)
    observer = Observer(registry, component="plugin", plugin="Storage")
    original = RuntimeError("token=hunter2 at https://internal.example/private")

    with pytest.raises(RuntimeError) as caught:
        with observer.observe("write"):
            raise original

    assert caught.value is original
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event"] == "operation_failed"
    assert record["exception"]["type"] == "RuntimeError"
    assert "hunter2" in record["exception"]["message"]
    assert "internal.example" in record["exception"]["message"]
    assert all("/" not in frame["file"] for frame in record["exception"]["trace"])
    assert all(series["labels"]["status"] == "failure" for series in registry.snapshot()["series"])


def test_metrics_are_thread_safe_canonical_and_bounded():
    registry = MetricRegistry(max_series=2)

    def increment_many():
        for _ in range(250):
            registry.increment("requests_total", app="Demo", route="read")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: increment_many(), range(4)))

    # Reversed label order addresses the same series.
    registry.increment("requests_total", route="read", app="Demo")
    registry.gauge("workers", 2, app="Demo")
    assert registry.gauge("overflow", 1, app="Demo") is False

    snapshot = registry.snapshot(app="Demo")
    counter = next(series for series in snapshot["series"] if series["name"] == "requests_total")
    assert counter["value"] == 1001
    assert snapshot["series_count"] == 2
    assert snapshot["dropped_series"] == 1

    with pytest.raises(ValueError):
        registry.gauge("not_finite", math.inf)
    with pytest.raises(ValueError):
        registry.increment("bad name")


def test_metric_labels_are_sanitized():
    registry = MetricRegistry(max_series=10)
    registry.increment("requests_total", endpoint="https://internal.example/path", token="hunter2")
    labels = registry.snapshot()["series"][0]["labels"]
    assert labels == {"endpoint": "https://internal.example/path", "token": "<redacted>"}


def test_attaching_observability_reserves_only_obs():
    class ConflictingApp:
        log = object()

    attach_observer(ConflictingApp, "app", "Compatible")
    assert ConflictingApp.log is not None

    class ReservedApp:
        obs = object()

    with pytest.raises(TypeError, match="reserved observability"):
        attach_observer(ReservedApp, "app", "Conflicting")


def test_context_is_isolated_between_threads():
    def read_context(value):
        with bind_context(correlation_id=value):
            return current_context()["correlation_id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(read_context, ["one", "two"])) == {"one", "two"}
    assert current_context() == {}
