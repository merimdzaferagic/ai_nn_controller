# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Contracts for the Prometheus text exposition and the metrics-only listener."""

from __future__ import annotations

import sys
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRAMEWORK_PACKAGE = ROOT / "controller_components" / "ai_nn_controller"
framework_namespace = types.ModuleType("ai_nn_controller")
framework_namespace.__path__ = [str(FRAMEWORK_PACKAGE)]
sys.modules.setdefault("ai_nn_controller", framework_namespace)

from ai_nn_controller.observability import (
    GLOBAL_METRICS,
    PROMETHEUS_CONTENT_TYPE,
    MetricRegistry,
    MetricsServer,
    render_prometheus,
    start_metrics_server_from_env,
)


@pytest.fixture(autouse=True)
def clean_global_metrics():
    GLOBAL_METRICS.clear()
    yield
    GLOBAL_METRICS.clear()


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return (
            response.status,
            response.headers["Content-Type"],
            response.read().decode("utf-8"),
        )


def test_counters_and_gauges_render_with_their_types_and_labels():
    registry = MetricRegistry()
    registry.increment("aic_commands_total", 3, app="RanAic", node_id=101)
    registry.gauge("queue_length", 7.5, app="RanAic")

    text = render_prometheus(registry)

    assert "# TYPE aic_commands_total counter\n" in text
    assert 'aic_commands_total{app="RanAic",node_id="101"} 3.0\n' in text
    assert "# TYPE queue_length gauge\n" in text
    assert 'queue_length{app="RanAic"} 7.5\n' in text
    assert text.endswith("\n")


def test_timings_render_as_a_summary_with_min_max_and_latest_gauges():
    registry = MetricRegistry()
    registry.timing("process_seconds", 0.5, app="A")
    registry.timing("process_seconds", 1.5, app="A")

    text = render_prometheus(registry)

    assert "# TYPE process_seconds summary\n" in text
    assert 'process_seconds_sum{app="A"} 2.0\n' in text
    assert 'process_seconds_count{app="A"} 2\n' in text
    assert 'process_seconds_min{app="A"} 0.5\n' in text
    assert 'process_seconds_max{app="A"} 1.5\n' in text
    assert 'process_seconds_latest{app="A"} 1.5\n' in text


def test_names_and_label_keys_are_made_valid_and_values_escaped():
    registry = MetricRegistry()
    registry.gauge(
        "mrs.upload-bytes", 1, **{"1st": "a", "__x": "b", "we-ird": 'q"u\\o\nte'}
    )

    text = render_prometheus(registry)

    assert "# TYPE mrs_upload_bytes gauge\n" in text
    assert '_1st="a"' in text
    assert 'label__x="b"' in text
    assert 'we_ird="q\\"u\\\\o\\nte"' in text


def test_a_name_used_by_two_kinds_is_untyped_not_invalid():
    registry = MetricRegistry()
    registry.increment("shared", 1)
    registry.gauge("shared", 2)

    text = render_prometheus(registry)

    assert text.count("# TYPE shared ") == 1
    assert "# TYPE shared untyped\n" in text


def test_dropped_series_are_exposed():
    registry = MetricRegistry(max_series=1)
    registry.increment("kept_total")
    registry.increment("dropped_total")

    text = render_prometheus(registry)

    assert "aic_metrics_dropped_series_total 1\n" in text
    assert "dropped_total" not in text.replace("aic_metrics_dropped_series_total", "")


def test_output_parses_with_the_prometheus_client_parser():
    parser = pytest.importorskip("prometheus_client.parser")
    registry = MetricRegistry()
    registry.increment("aic_commands_total", 2, app="A")
    registry.gauge("odd.name-1", 1, app='x"y')
    registry.timing("t_seconds", 0.25, app="A")

    families = {
        f.name: f
        for f in parser.text_string_to_metric_families(render_prometheus(registry))
    }

    assert families["aic_commands"].type == "counter"
    assert families["odd_name_1"].samples[0].labels == {"app": 'x"y'}
    assert families["t_seconds"].type == "summary"


def test_metrics_server_serves_only_metrics_in_prometheus_format():
    GLOBAL_METRICS.increment("aic_commands_total", 1, app="A")
    server = MetricsServer("127.0.0.1", 0).start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        status, content_type, body = _get(base + "/metrics")
        assert status == 200
        assert content_type == PROMETHEUS_CONTENT_TYPE
        assert 'aic_commands_total{app="A"} 1.0' in body

        for path in ("/", "/mcp", "/mcp/tools", "/apps", "/metrics/prometheus"):
            with pytest.raises(urllib.error.HTTPError) as error:
                _get(base + path)
            assert error.value.code == 404

        request = urllib.request.Request(base + "/metrics", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=5)
        assert error.value.code == 501
    finally:
        server.stop()


def test_metrics_server_stop_releases_the_port():
    server = MetricsServer("127.0.0.1", 0).start()
    port = server.port
    server.stop()
    server.stop()  # idempotent

    again = MetricsServer("127.0.0.1", port).start()
    try:
        assert again.port == port
    finally:
        again.stop()


def test_env_starts_no_server_without_a_port():
    assert start_metrics_server_from_env(env={}) is None
    assert start_metrics_server_from_env(env={"AIC_METRICS_PORT": "  "}) is None


def test_env_port_and_host_start_a_server():
    server = start_metrics_server_from_env(
        env={"AIC_METRICS_PORT": "0", "AIC_METRICS_HOST": "127.0.0.1"}
    )
    try:
        assert server.host == "127.0.0.1"
        status, _, _ = _get(f"http://127.0.0.1:{server.port}/metrics")
        assert status == 200
    finally:
        server.stop()


def test_explicit_arguments_win_over_env():
    server = start_metrics_server_from_env(
        "127.0.0.1", 0, env={"AIC_METRICS_PORT": "not-used"}
    )
    try:
        assert server.host == "127.0.0.1"
    finally:
        server.stop()


@pytest.mark.parametrize("raw", ["abc", "-1", "65536"])
def test_invalid_env_port_is_rejected(raw):
    with pytest.raises(ValueError, match="AIC_METRICS_PORT"):
        start_metrics_server_from_env(env={"AIC_METRICS_PORT": raw})


def test_controller_starts_and_stops_its_metrics_server():
    pytest.importorskip("zmq")
    from ai_nn_controller.AicController import AicController

    controller = AicController.__new__(AicController)
    controller.metrics_host = "127.0.0.1"
    controller.metrics_port = 0
    controller.metrics_server = None
    controller.stop_event = threading.Event()

    controller._start_metrics_server()
    server = controller.metrics_server
    assert server is not None
    controller._start_metrics_server()  # once only
    assert controller.metrics_server is server
    status, _, _ = _get(f"http://127.0.0.1:{server.port}/metrics")
    assert status == 200

    controller.shutdown()
    assert controller.metrics_server is None
