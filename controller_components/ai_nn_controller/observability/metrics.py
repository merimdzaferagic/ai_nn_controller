# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Small, process-local metrics used by AIC applications and plugins."""

from __future__ import annotations

import math
import re
import threading
from typing import Dict, Mapping, Optional, Tuple

from ..plugin_framework.secrets import REDACTED, Secret, is_sensitive_key


_METRIC_NAME_RE = re.compile(r"^[A-Za-z_:][A-Za-z0-9_:.-]{0,127}$")



def _number(value: object) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Metric values must be finite numbers")
    return number


def _labels(labels: Mapping[str, object]) -> Tuple[Tuple[str, str], ...]:
    normalized = []
    for key, value in labels.items():
        key_string = str(key)[:64]
        if is_sensitive_key(key_string) or isinstance(value, Secret):
            value_string = REDACTED
        else:
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise TypeError("Metric labels must be strings, numbers, booleans, or None")
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("Metric labels must be finite")
            value_string = str(value)[:128]
        normalized.append((key_string, value_string))
    return tuple(sorted(normalized))


class MetricRegistry:
    """Thread-safe counters, gauges, and timing summaries with bounded cardinality."""

    def __init__(self, max_series: Optional[int] = None):
        self.max_series = max(1, int(max_series)) if max_series is not None else 1000
        self._series: Dict[Tuple[str, str, Tuple[Tuple[str, str], ...]], object] = {}
        self._dropped_series = 0
        self._lock = threading.RLock()

    @staticmethod
    def _name(name: str) -> str:
        name = str(name)
        if not _METRIC_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid metric name: {name!r}")
        return name

    def _key(self, kind: str, name: str, labels: Mapping[str, object]):
        return kind, self._name(name), _labels(labels)

    def _get_or_create(self, key, initial):
        if key not in self._series:
            if len(self._series) >= self.max_series:
                self._dropped_series += 1
                return None
            self._series[key] = initial
        return self._series[key]

    def increment(self, name: str, value: float = 1, **labels: object) -> bool:
        amount = _number(value)
        if amount < 0:
            raise ValueError("Counter increments cannot be negative")
        key = self._key("counter", name, labels)
        with self._lock:
            current = self._get_or_create(key, 0.0)
            if current is None:
                return False
            self._series[key] = float(current) + amount
            return True

    def gauge(self, name: str, value: float, **labels: object) -> bool:
        number = _number(value)
        key = self._key("gauge", name, labels)
        with self._lock:
            if self._get_or_create(key, 0.0) is None:
                return False
            self._series[key] = number
            return True

    def timing(self, name: str, seconds: float, **labels: object) -> bool:
        duration = _number(seconds)
        if duration < 0:
            raise ValueError("Timing values cannot be negative")
        key = self._key("timing", name, labels)
        with self._lock:
            summary = self._get_or_create(
                key,
                {"count": 0, "total": 0.0, "min": None, "max": None, "latest": None},
            )
            if summary is None:
                return False
            summary["count"] += 1
            summary["total"] += duration
            summary["min"] = duration if summary["min"] is None else min(summary["min"], duration)
            summary["max"] = duration if summary["max"] is None else max(summary["max"], duration)
            summary["latest"] = duration
            return True

    def snapshot(
        self, name: Optional[str] = None, app: Optional[str] = None, plugin: Optional[str] = None
    ) -> dict:
        """Return a JSON-safe snapshot, optionally filtered by identity."""
        with self._lock:
            items = [
                (key, dict(value) if isinstance(value, dict) else value)
                for key, value in self._series.items()
            ]
            dropped_series = self._dropped_series
        output = []
        for (kind, metric_name, label_items), value in sorted(items):
            labels = dict(label_items)
            if name is not None and metric_name != name:
                continue
            if app is not None and labels.get("app") != app:
                continue
            if plugin is not None and labels.get("plugin") != plugin:
                continue
            output.append({"type": kind, "name": metric_name, "labels": labels, "value": value})
        return {
            "series": output,
            "series_count": len(output),
            "series_limit": self.max_series,
            "dropped_series": dropped_series,
        }

    def clear(self) -> None:
        """Clear process-local values. Intended for isolated tests."""
        with self._lock:
            self._series.clear()
            self._dropped_series = 0


class BoundMetrics:
    """Metrics facade that adds an app or plugin identity to every series."""

    def __init__(self, registry: MetricRegistry, **bound_labels: object):
        self._registry = registry
        self._bound_labels = dict(bound_labels)

    def _with_bound(self, labels: Mapping[str, object]) -> dict:
        combined = dict(labels)
        combined.update(self._bound_labels)
        return combined

    def increment(self, name: str, value: float = 1, **labels: object) -> bool:
        return self._registry.increment(name, value, **self._with_bound(labels))

    def gauge(self, name: str, value: float, **labels: object) -> bool:
        return self._registry.gauge(name, value, **self._with_bound(labels))

    def timing(self, name: str, seconds: float, **labels: object) -> bool:
        return self._registry.timing(name, seconds, **self._with_bound(labels))


GLOBAL_METRICS = MetricRegistry()
