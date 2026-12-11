# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Logging, metrics, operation scopes, and execution context for AIC.

Apps and plugins normally use their decorator-provided ``cls.obs`` interface.
See ``docs/user_guide/observability.rst`` for examples and each export's role.
"""

# Execution context: scoped log fields (for example a correlation ID), restored
# when the scope exits. Background-job submission copies the current context.
from .context import bind_context, current_context
# Logging: BoundLogger backs obs.log; the remaining helpers support framework
# diagnostics, level checks, and exception formatting without locals/source text.
from .logging import BoundLogger, is_log_enabled, safe_exception, structured_log
# Metrics: BoundMetrics backs obs.metrics; MetricRegistry stores bounded series.
# GLOBAL_METRICS is the shared process-local store exposed by GET /metrics.
from .metrics import BoundMetrics, GLOBAL_METRICS, MetricRegistry
# Operation scopes: Observer combines logging and metrics behind obs.observe.
# observer_for/attach_observer wire the interface onto classes in the decorators.
from .observer import Observer, attach_observer, observer_for
from .prometheus import (
    CONTENT_TYPE as PROMETHEUS_CONTENT_TYPE,
    MetricsServer,
    render_prometheus,
    start_metrics_server_from_env,
)

__all__ = [
    "BoundLogger",
    "BoundMetrics",
    "GLOBAL_METRICS",
    "MetricRegistry",
    "MetricsServer",
    "PROMETHEUS_CONTENT_TYPE",
    "Observer",
    "attach_observer",
    "bind_context",
    "current_context",
    "is_log_enabled",
    "observer_for",
    "render_prometheus",
    "safe_exception",
    "start_metrics_server_from_env",
    "structured_log",
]
