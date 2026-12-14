# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Prometheus monitoring plugin: serves the controller's metrics for scraping.

While the controller runs, the plugin serves the process-local metrics
(``GLOBAL_METRICS``, the same store as the REST API's ``GET /metrics``) in the
Prometheus text format (version 0.0.4) on a port of its own. That port has no
other routes, so Prometheus can scrape it without reaching the controller's
REST and MCP endpoints, which are unauthenticated.

Configuration (read in ``connect()``):

* ``PROMETHEUS_METRICS_PORT``: port to listen on (default ``9000``; ``0``
  picks a free port).
* ``PROMETHEUS_METRICS_HOST``: address to bind (default ``0.0.0.0``).

The controller connects every installed plugin at startup, so installing this
package is enough to turn the listener on; apps need not list it in
``required_plugins``.
"""

from __future__ import annotations

import math
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Mapping, Optional, Tuple

from ai_nn_controller.observability import GLOBAL_METRICS, MetricRegistry
from ai_nn_controller.plugin_framework import MonitoringPlugin, aic_plugin

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 9000

#: Counts series the registry refused because of its cardinality limit.
DROPPED_SERIES_METRIC = "aic_metrics_dropped_series_total"

# The prefix also escapes itself, so a literal escape-looking input is distinct.
_ESCAPE = "aic_encoded_"
_METRIC = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
_UNSAFE_VALUE = re.compile(r"[\x00-\x09\x0b-\x1f\ud800-\udfff]")
_LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TIMING_SAMPLES = tuple("_seconds_" + field for field in ("sum", "count", "min", "max", "latest"))


def _hex(text: str) -> str:
    return text.encode("utf-8", errors="surrogatepass").hex()


def _metric_name(name: str, kind: str) -> str:
    """Assign the plain spelling to one kind independently of registry contents."""
    plain_kind = "counter" if name.endswith("_total") else "timing" if name.endswith("_seconds") else "gauge"
    if (
        kind == plain_kind
        and _METRIC.fullmatch(name)
        and not name.startswith((_ESCAPE, "scrape_", "__"))
        and name not in (DROPPED_SERIES_METRIC, "up")
        and not name.endswith(_TIMING_SAMPLES)
    ):
        return name
    suffix = "_total" if kind == "counter" else ""
    return f"{_ESCAPE}{kind}_{_hex(name)}{suffix}"


def _label_name(name: str) -> str:
    # Keep exporter dimensions distinct from scrape target and summary labels.
    if (_LABEL.fullmatch(name) and not name.startswith((_ESCAPE, "__", "exported_"))
            and name not in ("instance", "job", "quantile", "le")):
        return name
    return f"{_ESCAPE}key_{_hex(name)}"


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: Mapping[str, str]) -> str:
    parts = []
    for key, value in sorted(labels.items()):
        # Prometheus treats an empty label value as an absent dimension.
        if not value or value.startswith(_ESCAPE) or _UNSAFE_VALUE.search(value):
            value = _ESCAPE + _hex(value)
        parts.append(f'{_label_name(key)}="{_escape_label_value(value)}"')
    return "{" + ",".join(parts) + "}" if parts else ""


def _format_value(value: float) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    number = float(value)
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "+Inf" if number > 0 else "-Inf"
    return repr(number)


class _Families:
    """Samples grouped by family, keeping each family's TYPE line consistent."""

    def __init__(self) -> None:
        self._order: List[str] = []
        self._types: Dict[str, str] = {}
        self._samples: Dict[str, List[Tuple[str, str, str]]] = {}

    def add(self, family: str, kind: str, sample: str, labels: str, value: str) -> None:
        if family not in self._types:
            self._order.append(family)
            self._types[family] = kind
            self._samples[family] = []
        self._samples[family].append((sample, labels, value))

    def render(self) -> str:
        lines = []
        for family in self._order:
            lines.append(f"# TYPE {family} {self._types[family]}")
            for sample, labels, value in self._samples[family]:
                lines.append(f"{sample}{labels} {value}")
        return "\n".join(lines) + "\n" if lines else ""


def render_prometheus(registry: Optional[MetricRegistry] = None) -> str:
    """Render every series of ``registry`` in the Prometheus text format.

    Counters and gauges keep their kind. A timing becomes a summary family
    (``<name>_sum``, ``<name>_count``) plus gauges ``<name>_min``,
    ``<name>_max`` and ``<name>_latest``. Family and dimension names use a stable,
    reversible escape scheme when their plain spelling is reserved or invalid.

    Args:
        registry: The registry to render; defaults to ``GLOBAL_METRICS``.

    Returns:
        The exposition text, ending with a newline.
    """
    snapshot = (registry or GLOBAL_METRICS).snapshot()
    families = _Families()
    for series in snapshot["series"]:
        kind = series["type"]
        name = _metric_name(series["name"], kind)
        labels = _format_labels(series["labels"])
        value = series["value"]
        if kind in ("counter", "gauge"):
            families.add(name, kind, name, labels, _format_value(value))
        elif kind == "timing":
            families.add(name, "summary", f"{name}_sum", labels, _format_value(value["total"]))
            families.add(name, "summary", f"{name}_count", labels, _format_value(value["count"]))
            for field in ("min", "max", "latest"):
                if value.get(field) is not None:
                    families.add(
                        f"{name}_{field}",
                        "gauge",
                        f"{name}_{field}",
                        labels,
                        _format_value(value[field]),
                    )
    families.add(
        DROPPED_SERIES_METRIC,
        "counter",
        DROPPED_SERIES_METRIC,
        "",
        _format_value(snapshot["dropped_series"]),
    )
    return families.render()


# --- Metrics-only HTTP listener ---------------------------------------------


class _MetricsHandler(BaseHTTPRequestHandler):
    registry: MetricRegistry = GLOBAL_METRICS

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] != "/metrics":
            self.send_error(404, "Only /metrics is served on this port")
            return
        body = render_prometheus(self.registry).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        # Scrapes every few seconds would flood stdout; logs stay structured.
        pass


class MetricsServer:
    """An HTTP listener that serves only ``GET /metrics`` in Prometheus format.

    It runs in a daemon thread and has no other routes, so exposing its port
    does not expose the controller's REST or MCP endpoints.

    Example:
        .. code-block:: python

            server = MetricsServer("0.0.0.0", 9000).start()
            ...
            server.stop()
    """

    def __init__(self, host: str, port: int, registry: Optional[MetricRegistry] = None):
        self.host = host
        self.requested_port = int(port)
        self.registry = registry or GLOBAL_METRICS
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        """The bound port: the requested one, or the one picked for port 0."""
        return self._httpd.server_address[1] if self._httpd else self.requested_port

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> "MetricsServer":
        handler = type("MetricsHandler", (_MetricsHandler,), {"registry": self.registry})
        self._httpd = ThreadingHTTPServer((self.host, self.requested_port), handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="prometheus-metrics-server", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is None:
            return
        self._httpd.shutdown()
        self._httpd.server_close()
        self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


def server_config(env: Optional[Mapping[str, str]] = None) -> Tuple[str, int]:
    """Read the listener's host and port from the environment.

    Args:
        env: The environment to read (defaults to ``os.environ``).

    Returns:
        ``(host, port)``.

    Raises:
        ValueError: If ``PROMETHEUS_METRICS_PORT`` is not an integer from 0 to 65535.
    """
    env = os.environ if env is None else env
    host = (env.get("PROMETHEUS_METRICS_HOST") or "").strip() or DEFAULT_HOST
    raw = (env.get("PROMETHEUS_METRICS_PORT") or "").strip()
    if not raw:
        return host, DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        raise ValueError(f"PROMETHEUS_METRICS_PORT must be an integer, not {raw!r}") from None
    if not 0 <= port <= 65535:
        raise ValueError(f"PROMETHEUS_METRICS_PORT must be from 0 to 65535, not {port}")
    return host, port


# --- Plugin ------------------------------------------------------------------


@aic_plugin(name="Prometheus", plugin_type="monitoring")
class PrometheusPlugin(MonitoringPlugin):
    """Serve the controller's metrics to Prometheus on a metrics-only port."""

    server: Optional[MetricsServer] = None

    @classmethod
    def connect(cls) -> None:
        if cls.server is not None:
            return
        host, port = server_config()
        cls.server = MetricsServer(host, port).start()
        cls.obs.log.info("metrics_server_started", host=cls.server.host, port=cls.server.port)

    @classmethod
    def disconnect(cls) -> None:
        server, cls.server = cls.server, None
        if server is not None:
            server.stop()
            cls.obs.log.info("metrics_server_stopped")

    @classmethod
    def is_healthy(cls) -> bool:
        return cls.server is not None and cls.server.running

    @classmethod
    def push_metric(cls, name: str, value: float, labels: dict = None) -> bool:
        """Set a gauge in the shared registry, so the next scrape reports it.

        Apps can also write metrics through their own ``cls.obs.metrics``, which
        adds the app's name as a label; this call adds no labels of its own.

        Returns:
            ``False`` if the series was dropped by the cardinality limit.
        """
        return GLOBAL_METRICS.gauge(name, value, **(labels or {}))

    @classmethod
    def get_metric(cls, name: str, labels: dict = None) -> Optional[float]:
        """Return the value of the counter or gauge with exactly these labels.

        Returns:
            The value, or ``None`` if there is no such counter or gauge.
        """
        wanted = {str(key): str(value) for key, value in (labels or {}).items()}
        for series in GLOBAL_METRICS.snapshot(name=name)["series"]:
            if series["type"] in ("counter", "gauge") and series["labels"] == wanted:
                return series["value"]
        return None

    @classmethod
    def render(cls) -> str:
        """The current metrics in the Prometheus text format."""
        return render_prometheus(GLOBAL_METRICS)
