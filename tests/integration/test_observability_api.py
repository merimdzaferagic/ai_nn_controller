# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""HTTP integration contracts for process-local observability."""

from __future__ import annotations

from pathlib import Path
import sys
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
