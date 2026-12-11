# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Prometheus text exposition of the process-local metrics.

``render_prometheus()`` turns a :class:`MetricRegistry` into the Prometheus text
format (version 0.0.4). ``MetricsServer`` serves only that text on its own port,
so Prometheus can scrape a controller without reaching its REST and MCP
endpoints, which are unauthenticated.

The controller starts a ``MetricsServer`` when ``AIC_METRICS_PORT`` is set (see
:func:`start_metrics_server_from_env`).
"""

from __future__ import annotations

import math
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Mapping, Optional, Tuple

from .metrics import GLOBAL_METRICS, MetricRegistry

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_INVALID_NAME_CHARS = re.compile(r"[^A-Za-z0-9_:]")
_INVALID_LABEL_CHARS = re.compile(r"[^A-Za-z0-9_]")

#: Counts series the registry refused because of its cardinality limit.
DROPPED_SERIES_METRIC = "aic_metrics_dropped_series_total"


def _metric_name(name: str) -> str:
    """Map a registry name (which may contain ``.`` or ``-``) to a Prometheus name."""
    return _INVALID_NAME_CHARS.sub("_", name)


def _label_name(name: str) -> str:
    """Map a label key to a Prometheus label name; ``__`` prefixes are reserved."""
    sanitized = _INVALID_LABEL_CHARS.sub("_", name)
    if not sanitized or sanitized[0].isdigit():
        sanitized = "_" + sanitized
    if sanitized.startswith("__"):
        sanitized = "label" + sanitized
    return sanitized


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: Mapping[str, str]) -> str:
    seen = set()
    parts = []
    for key, value in labels.items():
        name = _label_name(key)
        if name in seen:  # two keys that sanitize alike: keep the first
            continue
        seen.add(name)
        parts.append(f'{name}="{_escape_label_value(str(value))}"')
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
        elif self._types[family] != kind:
            # One name used for two kinds: valid output beats a guessed type.
            self._types[family] = "untyped"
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
    ``<name>_max`` and ``<name>_latest``. Characters Prometheus does not allow
    in names (``.``, ``-``) become ``_``. If one name ends up with two kinds,
    its family is typed ``untyped``.

    Args:
        registry: The registry to render; defaults to ``GLOBAL_METRICS``.

    Returns:
        The exposition text, ending with a newline.
    """
    snapshot = (registry or GLOBAL_METRICS).snapshot()
    families = _Families()
    for series in snapshot["series"]:
        name = _metric_name(series["name"])
        labels = _format_labels(series["labels"])
        value = series["value"]
        kind = series["type"]
        if kind in ("counter", "gauge"):
            families.add(name, kind, name, labels, _format_value(value))
        elif kind == "timing":
            families.add(
                name, "summary", f"{name}_sum", labels, _format_value(value["total"])
            )
            families.add(
                name, "summary", f"{name}_count", labels, _format_value(value["count"])
            )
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

    def start(self) -> "MetricsServer":
        handler = type(
            "MetricsHandler", (_MetricsHandler,), {"registry": self.registry}
        )
        self._httpd = ThreadingHTTPServer((self.host, self.requested_port), handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="aic-metrics-server", daemon=True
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


def start_metrics_server_from_env(
    host: Optional[str] = None,
    port: Optional[int] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[MetricsServer]:
    """Start a :class:`MetricsServer` if a port is given or ``AIC_METRICS_PORT`` is set.

    Args:
        host: Address to bind; else ``AIC_METRICS_HOST``, else ``0.0.0.0``.
        port: Port to bind; else ``AIC_METRICS_PORT``. Neither: no server.
        env: The environment to read (defaults to ``os.environ``).

    Returns:
        The running server, or ``None`` when no port is configured.

    Raises:
        ValueError: If the port is not an integer from 0 to 65535.
    """
    env = os.environ if env is None else env
    if port is None:
        raw = (env.get("AIC_METRICS_PORT") or "").strip()
        if not raw:
            return None
        try:
            port = int(raw)
        except ValueError:
            raise ValueError(
                f"AIC_METRICS_PORT must be an integer, not {raw!r}"
            ) from None
    if not 0 <= int(port) <= 65535:
        raise ValueError(f"AIC_METRICS_PORT must be from 0 to 65535, not {port}")
    host = host or (env.get("AIC_METRICS_HOST") or "").strip() or "0.0.0.0"
    return MetricsServer(host, int(port)).start()
