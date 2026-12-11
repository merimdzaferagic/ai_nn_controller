# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""HTTP integration contracts for process-local observability."""

from __future__ import annotations

from pathlib import Path
import sys
import threading
import time
import urllib.request
import uuid

import pytest


pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "controller_components"))

from ai_nn_controller.mcp.tool_registry import MCPToolRegistry
from ai_nn_controller.observability import GLOBAL_METRICS, current_context
from ai_nn_controller.server import create_app


class FakeController:
    def _run_controller_only(self):
        pass

    def shutdown(self):
        pass


@pytest.fixture(autouse=True)
def clean_registries():
    GLOBAL_METRICS.clear()
    MCPToolRegistry.clear()
    yield
    GLOBAL_METRICS.clear()
    MCPToolRegistry.clear()


def test_http_correlation_is_validated_propagated_and_restored():
    app = create_app(FakeController())

    @app.get("/test-context")
    def test_context():
        return current_context()

    with TestClient(app) as client:
        supplied = client.get(
            "/test-context", headers={"X-Correlation-ID": "caller-17"}
        )
        assert supplied.status_code == 200
        assert supplied.json()["correlation_id"] == "caller-17"
        assert supplied.headers["X-Correlation-ID"] == "caller-17"

        generated = client.get("/health", headers={"X-Correlation-ID": "invalid value"})
        generated_id = generated.headers["X-Correlation-ID"]
        assert uuid.UUID(generated_id)
        assert generated_id != "invalid value"

        oversized = client.get("/health", headers={"X-Correlation-ID": "x" * 129})
        assert uuid.UUID(oversized.headers["X-Correlation-ID"])

    assert current_context() == {}


def test_rest_returns_filtered_metric_snapshot_without_an_mcp_tool():
    GLOBAL_METRICS.increment("requests_total", app="Alpha", route="read")
    GLOBAL_METRICS.increment("requests_total", app="Beta", route="write")
    GLOBAL_METRICS.gauge("connected", 1, plugin="Storage")
    controller = FakeController()
    app = create_app(controller)

    with TestClient(app) as client:
        rest = client.get("/metrics", params={"name": "requests_total", "app": "Alpha"})
        assert rest.status_code == 200
        rest_snapshot = rest.json()

    assert rest_snapshot["series_count"] == 1
    assert rest_snapshot["series"][0]["labels"]["app"] == "Alpha"
    assert MCPToolRegistry.get_tool("AicController_get_metrics") is None


def test_metrics_endpoint_does_not_register_an_mcp_tool():
    create_app(FakeController())
    create_app(FakeController())
    assert MCPToolRegistry.get_tool("AicController_get_metrics") is None


def test_prometheus_route_serves_text_and_json_metrics_are_unchanged():
    from ai_nn_controller.observability import PROMETHEUS_CONTENT_TYPE

    GLOBAL_METRICS.increment("aic_commands_total", 2, app="NetworkApp1")
    app = create_app(FakeController())

    with TestClient(app) as client:
        text = client.get("/metrics/prometheus")
        assert text.status_code == 200
        assert text.headers["content-type"] == PROMETHEUS_CONTENT_TYPE
        assert "# TYPE aic_commands_total counter" in text.text
        assert 'aic_commands_total{app="NetworkApp1"} 2.0' in text.text

        snapshot = client.get("/metrics").json()
        assert snapshot["series"][0]["name"] == "aic_commands_total"
        assert snapshot["series"][0]["value"] == 2.0


def test_api_served_by_uvicorn_directly_starts_the_metrics_port():
    """server.py's lifespan runs _run_controller_only(), not run(): the metrics
    port must start on that path too, and stop with the API."""
    pytest.importorskip("zmq")
    from ai_nn_controller.AicController import AicController

    controller = AicController.__new__(AicController)  # no register or broker
    controller.metrics_host = "127.0.0.1"
    controller.metrics_port = 0
    controller.metrics_server = None
    controller.stop_event = threading.Event()
    controller.command_result_subscriber = None
    controller.topics = []
    controller._AicController__aic_app_setup = lambda: None
    controller._AicController__set_topics = lambda: None
    controller.read_message = lambda: None
    controller._monitor_command_receipts = lambda: None

    with TestClient(create_app(controller)):
        deadline = time.monotonic() + 5
        while controller.metrics_server is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert controller.metrics_server is not None
        url = f"http://127.0.0.1:{controller.metrics_server.port}/metrics"
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200

    assert controller.metrics_server is None
