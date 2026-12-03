# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""The single observability interface bound to each AIC app and plugin."""

from contextlib import contextmanager
import time
from typing import Iterator

from .context import bind_context
from .logging import BoundLogger, is_log_enabled, safe_exception
from .metrics import BoundMetrics, GLOBAL_METRICS, MetricRegistry


class Observer:
    """Combine contextual logging and metrics behind one explicit operation scope."""

    def __init__(self, registry: MetricRegistry = GLOBAL_METRICS, **identity: object):
        self.identity = dict(identity)
        self.log = BoundLogger(**self.identity)
        self.metrics = BoundMetrics(registry, **self.identity)

    def _record(self, operation: str, status: str, elapsed: float) -> None:
        """Keep diagnostics from changing the behavior of observed code."""
        try:
            self.metrics.increment("aic_operations_total", operation=operation, status=status)
            self.metrics.timing(
                "aic_operation_duration_seconds", elapsed, operation=operation, status=status
            )
        except Exception:
            pass

    @contextmanager
    def observe(self, operation: str, **fields: object) -> Iterator[None]:
        operation = str(operation)
        started = time.perf_counter()
        context_fields = dict(fields)
        context_fields.update(self.identity)
        context_fields["operation"] = operation
        with bind_context(**context_fields):
            try:
                yield
            except Exception as exc:
                elapsed = time.perf_counter() - started
                self._record(operation, "failure", elapsed)
                try:
                    self.log.error(
                        "operation_failed",
                        exception=safe_exception(exc, include_trace=is_log_enabled("DEBUG")),
                    )
                except Exception:
                    pass
                raise
            else:
                elapsed = time.perf_counter() - started
                self._record(operation, "success", elapsed)


def observer_for(component: str, name: str) -> Observer:
    """Create the bound interface used by a decorated app or plugin class."""
    identity = {"component": component, component: name}
    return Observer(**identity)


def attach_observer(cls: type, component: str, name: str) -> Observer:
    """Attach one namespaced public observability entry point to a class."""
    if hasattr(cls, "obs"):
        raise TypeError(f"{cls.__name__} defines reserved observability attribute: obs")
    observer = observer_for(component, name)
    cls.obs = observer
    return observer
