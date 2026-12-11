# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Contracts for the Prometheus text exposition and the metrics-only listener."""

from __future__ import annotations

import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

# Import the real package, so its __init__ runs: a bare namespace module would
# skip it and expose the import cycle between mcp.tool_generator and decorators.
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "controller_components"))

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


def test_render_keeps_kinds_labels_timings_and_dropped_series():
    registry = MetricRegistry(max_series=3)
    registry.increment("aic_commands_total", 3, app="RanAic", node_id=101)
    registry.gauge("queue_length", 7.5, app="RanAic")
    registry.timing("process_seconds", 0.5, app="A")
    registry.timing("process_seconds", 1.5, app="A")
    registry.increment("over_the_limit_total")  # a fourth series: dropped

    text = render_prometheus(registry)

    assert "# TYPE aic_commands_total counter\n" in text
    assert 'aic_commands_total{app="RanAic",node_id="101"} 3.0\n' in text
    assert "# TYPE queue_length gauge\n" in text
    assert 'queue_length{app="RanAic"} 7.5\n' in text
    assert "# TYPE process_seconds summary\n" in text
    assert 'process_seconds_sum{app="A"} 2.0\n' in text
    assert 'process_seconds_count{app="A"} 2\n' in text
    assert 'process_seconds_min{app="A"} 0.5\n' in text
    assert 'process_seconds_max{app="A"} 1.5\n' in text
    assert 'process_seconds_latest{app="A"} 1.5\n' in text
    assert "over_the_limit_total" not in text
    assert "aic_metrics_dropped_series_total 1\n" in text
    assert text.endswith("\n")


def test_render_makes_names_and_labels_valid():
    registry = MetricRegistry()
    registry.gauge(
        "mrs.upload-bytes", 1, **{"1st": "a", "__x": "b", "we-ird": 'q"u\\o\nte'}
    )
    registry.increment("shared", 1)
    registry.gauge("shared", 2)

    text = render_prometheus(registry)

    assert "# TYPE mrs_upload_bytes gauge\n" in text
    assert '_1st="a"' in text
    assert 'label__x="b"' in text
    assert 'we_ird="q\\"u\\\\o\\nte"' in text
    # One name used for two kinds: one TYPE line, and a valid one.
    assert text.count("# TYPE shared ") == 1
    assert "# TYPE shared untyped\n" in text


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


def test_metrics_server_serves_only_metrics():
    GLOBAL_METRICS.increment("aic_commands_total", 1, app="A")
    server = MetricsServer("127.0.0.1", 0).start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        status, content_type, body = _get(base + "/metrics")
        assert status == 200
        assert content_type == PROMETHEUS_CONTENT_TYPE
        assert 'aic_commands_total{app="A"} 1.0' in body

        # Nothing else of the controller is reachable on this port.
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
    server.stop()  # idempotent


def test_metrics_server_configuration():
    # (host argument, port argument, environment, expected host, or None for no
    # server, or an exception type)
    cases = [
        (None, None, {}, None),
        (None, None, {"AIC_METRICS_PORT": "  "}, None),
        (
            None,
            None,
            {"AIC_METRICS_PORT": "0", "AIC_METRICS_HOST": "127.0.0.1"},
            "127.0.0.1",
        ),
        (
            "127.0.0.1",
            0,
            {"AIC_METRICS_PORT": "not-used"},
            "127.0.0.1",
        ),  # arguments win
        (None, None, {"AIC_METRICS_PORT": "abc"}, ValueError),
        (None, None, {"AIC_METRICS_PORT": "65536"}, ValueError),
    ]
    for host, port, env, expected in cases:
        if expected is ValueError:
            with pytest.raises(ValueError, match="AIC_METRICS_PORT"):
                start_metrics_server_from_env(host, port, env=env)
            continue
        server = start_metrics_server_from_env(host, port, env=env)
        if expected is None:
            assert server is None, env
            continue
        try:
            assert server.host == expected, env
            assert _get(f"http://127.0.0.1:{server.port}/metrics")[0] == 200
        finally:
            server.stop()


def test_controller_starts_and_stops_its_metrics_server():
    pytest.importorskip("zmq")
    from ai_nn_controller.AicController import AicController

    controller = AicController.__new__(AicController)  # no register or broker
    controller.metrics_host = "127.0.0.1"
    controller.metrics_port = 0
    controller.metrics_server = None
    controller.stop_event = threading.Event()

    controller._start_metrics_server()
    server = controller.metrics_server
    assert server is not None
    controller._start_metrics_server()  # once only
    assert controller.metrics_server is server
    assert _get(f"http://127.0.0.1:{server.port}/metrics")[0] == 200

    controller.shutdown()
    assert controller.metrics_server is None
