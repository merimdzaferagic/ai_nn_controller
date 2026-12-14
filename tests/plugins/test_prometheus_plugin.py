# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Contracts for the Prometheus plugin: text exposition and metrics-only listener."""

from __future__ import annotations

import socket
import urllib.error
import urllib.request

import pytest

from plugin_loader import load_plugin


@pytest.fixture
def module():
    return load_plugin("prometheus_plugin", "Prometheus")


@pytest.fixture
def registry(module):
    from ai_nn_controller.observability import GLOBAL_METRICS

    GLOBAL_METRICS.clear()
    yield GLOBAL_METRICS
    GLOBAL_METRICS.clear()


@pytest.fixture
def plugin(module, registry, monkeypatch):
    monkeypatch.setenv("PROMETHEUS_METRICS_HOST", "127.0.0.1")
    monkeypatch.setenv("PROMETHEUS_METRICS_PORT", "0")
    cls = module.PrometheusPlugin
    yield cls
    cls.disconnect()


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return (
            response.status,
            response.headers["Content-Type"],
            response.read().decode("utf-8"),
        )


def test_plugin_registers_as_a_monitoring_plugin(module):
    from ai_nn_controller.plugin_framework import MonitoringPlugin, PluginManager

    assert PluginManager.get("Prometheus") is module.PrometheusPlugin
    assert issubclass(module.PrometheusPlugin, MonitoringPlugin)
    assert module.PrometheusPlugin.plugin_type == "monitoring"


def test_render_keeps_kinds_labels_timings_and_dropped_series(module):
    from ai_nn_controller.observability import MetricRegistry

    registry = MetricRegistry(max_series=3)
    registry.increment("aic_commands_total", 3, app="RanAic", node_id=101)
    registry.gauge("queue_length", 7.5, app="RanAic")
    registry.timing("process_seconds", 0.5, app="A")
    registry.timing("process_seconds", 1.5, app="A")
    registry.increment("over_the_limit_total")  # a fourth series: dropped

    text = module.render_prometheus(registry)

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


def test_render_makes_names_and_labels_valid(module):
    from ai_nn_controller.observability import MetricRegistry

    registry = MetricRegistry()
    registry.gauge(
        "mrs.upload-bytes", 1, **{"1st": "a", "__x": "b", "we-ird": 'q"u\\o\nte'}
    )
    registry.increment("shared", 1)
    registry.gauge("shared", 2)

    text = module.render_prometheus(registry)

    assert "# TYPE aic_encoded_gauge_6d72732e75706c6f61642d6279746573 gauge\n" in text
    assert 'aic_encoded_key_317374="a"' in text
    assert 'aic_encoded_key_5f5f78="b"' in text
    assert 'aic_encoded_key_77652d697264="q\\"u\\\\o\\nte"' in text
    # The gauge owns the plain name even when a counter uses it too.
    assert text.count("# TYPE shared ") == 1
    assert "# TYPE shared gauge\n" in text
    assert "# TYPE aic_encoded_counter_736861726564_total counter\n" in text


def test_output_parses_with_the_prometheus_client_parser(module):
    parser = pytest.importorskip("prometheus_client.parser")
    from ai_nn_controller.observability import MetricRegistry

    registry = MetricRegistry()
    registry.increment("aic_commands_total", 2, app="A")
    registry.gauge("odd.name-1", 1, app='x"y')
    registry.timing("t_seconds", 0.25, app="A")

    families = {
        f.name: f
        for f in parser.text_string_to_metric_families(module.render_prometheus(registry))
    }

    assert families["aic_commands"].type == "counter"
    assert families["aic_encoded_gauge_6f64642e6e616d652d31"].samples[0].labels == {"app": 'x"y'}
    assert families["t_seconds"].type == "summary"


def test_connect_serves_only_metrics_and_disconnect_stops(plugin, registry):
    registry.increment("aic_commands_total", 1, app="A")
    assert not plugin.is_healthy()

    plugin.connect()
    server = plugin.server
    plugin.connect()  # a second connect keeps the running listener
    assert plugin.server is server
    assert plugin.is_healthy()

    base = f"http://127.0.0.1:{server.port}"
    status, content_type, body = _get(base + "/metrics")
    assert status == 200
    assert content_type == "text/plain; version=0.0.4; charset=utf-8"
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

    plugin.disconnect()
    assert plugin.server is None
    assert not plugin.is_healthy()
    with pytest.raises(urllib.error.URLError):
        _get(base + "/metrics")
    plugin.disconnect()  # safe to repeat


def test_connect_fails_when_the_port_is_taken(plugin, monkeypatch):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        monkeypatch.setenv("PROMETHEUS_METRICS_PORT", str(taken.getsockname()[1]))
        with pytest.raises(OSError):
            plugin.connect()
    assert plugin.server is None


def test_server_config(module):
    cases = [
        ({}, ("0.0.0.0", 9000)),
        ({"PROMETHEUS_METRICS_PORT": "  ", "PROMETHEUS_METRICS_HOST": " "}, ("0.0.0.0", 9000)),
        ({"PROMETHEUS_METRICS_PORT": "0", "PROMETHEUS_METRICS_HOST": "127.0.0.1"}, ("127.0.0.1", 0)),
        ({"PROMETHEUS_METRICS_PORT": "abc"}, ValueError),
        ({"PROMETHEUS_METRICS_PORT": "65536"}, ValueError),
        ({"PROMETHEUS_METRICS_PORT": "-1"}, ValueError),
    ]
    for env, expected in cases:
        if expected is ValueError:
            with pytest.raises(ValueError, match="PROMETHEUS_METRICS_PORT"):
                module.server_config(env)
        else:
            assert module.server_config(env) == expected, env


def test_push_and_get_metric(plugin, registry):
    assert plugin.push_metric("queue_length", 4, {"node_id": 7}) is True
    assert plugin.get_metric("queue_length", {"node_id": 7}) == 4.0
    assert plugin.get_metric("queue_length", {"node_id": "7"}) == 4.0
    # Exact labels only, and no label added by the plugin.
    assert plugin.get_metric("queue_length") is None
    assert plugin.get_metric("missing") is None

    registry.increment("events_total", 2)
    assert plugin.get_metric("events_total") == 2.0

    assert 'queue_length{node_id="7"} 4.0' in plugin.render()


def test_exported_identities_survive_collisions_and_registry_rebuild(module):
    from ai_nn_controller.observability import MetricRegistry

    def encoded(kind, name):
        return "aic_encoded_" + kind + "_" + name.encode().hex()

    timing = encoded("timing", "delay")
    escaped = encoded("gauge", "rack.temp")
    fixtures = [
        ("gauge", "rack.temp", {}, escaped),
        ("gauge", "rack-temp", {}, encoded("gauge", "rack-temp")),
        ("gauge", "rack_temp", {}, "rack_temp"),
        ("gauge", escaped, {}, encoded("gauge", escaped)),
        ("increment", "shared", {}, encoded("counter", "shared") + "_total"),
        ("gauge", "shared", {}, "shared"),
        ("timing", "delay", {}, timing + "_sum"),
        ("timing", "delay_seconds", {}, "delay_seconds_sum"),
        ("gauge", "aic_metrics_dropped_series_total", {},
         encoded("gauge", "aic_metrics_dropped_series_total")),
    ]
    for suffix in ("sum", "count", "min", "max", "latest"):
        for stem in ("delay", "delay_seconds"):
            name = stem + "_" + suffix
            fixtures.append(("gauge", name, {}, name if stem == "delay" else encoded("gauge", name)))

    def render(rows):
        registry = MetricRegistry()
        for i, (method, name, labels, _) in rows:
            getattr(registry, method)(name, i, **labels)
        return module.render_prometheus(registry)

    rows = list(enumerate(fixtures, 1))
    complete = render(rows)
    assert complete == render(reversed(rows))
    samples = [line for line in complete.splitlines() if not line.startswith("#")]
    assert len(samples) == len({line.split()[0] for line in samples})
    for row in rows:
        i, (_, _, _, expected) = row
        line = f"{expected} {i}.0"
        assert line in samples
        assert line in render([row]).splitlines()
    assert "aic_metrics_dropped_series_total 0" in samples


def test_every_dimension_survives_label_encoding(module):
    from ai_nn_controller.observability import MetricRegistry

    registry = MetricRegistry()
    registry.gauge("queue", 1, **{"node-id": "7"})
    registry.gauge("queue", 2, node_id="7")
    registry.gauge("queue", 3, **{"node-id": "7", "node_id": "7", "": "",
                                  "aic_encoded_key_": "aic_encoded_", "job": "local"})
    registry.gauge("queue", 4)
    samples = module.render_prometheus(registry).splitlines()
    assert 'queue{aic_encoded_key_6e6f64652d6964="7"} 1.0' in samples
    assert 'queue{node_id="7"} 2.0' in samples
    assert ('queue{aic_encoded_key_="aic_encoded_",'
            'aic_encoded_key_6169635f656e636f6465645f6b65795f="aic_encoded_6169635f656e636f6465645f",'
            'aic_encoded_key_6a6f62="local",aic_encoded_key_6e6f64652d6964="7",node_id="7"} 3.0') in samples
    assert "queue 4.0" in samples
