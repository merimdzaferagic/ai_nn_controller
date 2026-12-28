"""Interface and trusted registration for read-only observation sources."""

from dataclasses import dataclass
import time
from typing import AsyncIterator, Protocol, runtime_checkable
import uuid

from ..goal_lifecycle.goals import _identifier
from .evidence import LIMIT
from .metrics import (MAX_DECLARED, Metric, MetricObservation, NoSample, Resource, Source,
                      _require, _tuple, load)

VERSION = 1
MAX_CONFIG = 65536


@dataclass(frozen=True, slots=True)
class Selection:
    """Metric keys and resources to read. Empty means everything the source reports."""

    metrics: tuple[str, ...] = ()
    resources: tuple[Resource, ...] = ()

    def check(self, source):
        for key in _tuple(self.metrics, str, MAX_DECLARED):
            source.metric(key)
        _require(set(_tuple(self.resources, Resource, MAX_DECLARED)) <= set(source.resources),
                 "undeclared resource")


@dataclass(frozen=True, slots=True)
class Health:
    """State of the connection to a source. Says nothing about the network behind it."""

    state: str
    reason: str
    checked_at: float


@runtime_checkable
class ObservationSource(Protocol):
    """One configured source. No method can write to it.

    discover() returns the declared metrics the source currently offers. Finding
    a metric grants no access beyond the declaration. read() returns one record
    or typed absence per series and raises ValueError for an undeclared selection.
    """

    source: Source

    async def discover(self) -> tuple[Metric, ...]: ...
    async def read(self, selection: Selection) -> tuple[MetricObservation | NoSample, ...]: ...
    async def health(self) -> Health: ...
    async def close(self) -> None: ...


@runtime_checkable
class SubscribingSource(ObservationSource, Protocol):
    """Optional extension for sources that can follow new samples."""

    def subscribe(self, selection: Selection) -> AsyncIterator[MetricObservation | NoSample]: ...


class FixtureSource:
    """Configured constant values with a new synthetic observation per read."""

    def __init__(self, source, options, clock=time.time):
        _require(type(options) is dict and set(options) == {"values"}
                 and type(options["values"]) is list
                 and len(options["values"]) <= MAX_DECLARED, "invalid fixture options")
        _require(source.environment_type == "synthetic", "a fixture is synthetic")
        self.source = source
        self._clock = clock
        self._closed = False
        self._rows = [self._row(row) for row in options["values"]]

    def _row(self, row):
        _require(type(row) is dict and set(row) in (
            {"metric", "node", "value"}, {"metric", "node", "value", "labels"},
            {"metric", "node", "absent"}), "invalid fixture value")
        metric = self.source.metric(row["metric"])
        place = next((p for p in self.source.resources if p.node == row["node"]), None)
        _require(place, "undeclared resource")
        labels = row.get("labels", {})
        _require(type(labels) is dict, "invalid labels")
        result = metric, place, tuple(labels.items()), row.get("value"), row.get("absent")
        self._record(*result, 1)  # Reject a bad value at setup, not on the first read.
        return result

    def _record(self, metric, place, labels, value, absent, now):
        if absent is not None:
            return NoSample(absent, self.source.source_id, metric.key, place, "fixture", now)
        record = MetricObservation(
            uuid.uuid4().hex, self.source.source_id, self.source.producer,
            self.source.environment_type, self.source.environment_id, place.node, place.resource,
            metric.key, metric.unit, value, now, now, now + metric.max_age, place.app, labels)
        record.conform(self.source, now)
        return record

    async def discover(self):
        found = {row[0].key for row in self._rows}
        return tuple(m for m in self.source.metrics if m.key in found)

    async def read(self, selection):
        _require(not self._closed, "source is closed")
        selection.check(self.source)
        now = self._clock()
        rows = [row for row in self._rows if row[0].key in (selection.metrics or (row[0].key,))
                and row[1] in (selection.resources or (row[1],))]
        result = [self._record(*row, now) for row in rows]
        reported = {(row[0].key, row[1]) for row in rows}
        result += [NoSample("unknown", self.source.source_id, key, place, "not-reported", now)
                   for key in selection.metrics
                   for place in selection.resources or self.source.resources
                   if (key, place) not in reported]
        return tuple(result)

    async def subscribe(self, selection):
        for record in await self.read(selection):
            yield record

    async def health(self):
        return Health("closed" if self._closed else "ready", "fixture", self._clock())

    async def close(self):
        self._closed = True


def _source(data):
    """Build a declaration from its JSON form, where labels map to lists."""
    _require(type(data) is dict and type(data.get("metrics")) is list
             and type(data.get("resources")) is list, "invalid source declaration")
    metrics = []
    for item in data["metrics"]:
        labels, states = item.get("labels", {}), item.get("states", [])
        _require(type(labels) is dict and type(states) is list
                 and all(type(v) is list for v in labels.values()), "invalid metric declaration")
        metrics.append(Metric(**dict(item, states=tuple(states), labels=tuple(
            (name, tuple(values)) for name, values in labels.items()))))
    return Source(**dict(data, metrics=tuple(metrics),
                         resources=tuple(Resource(**item) for item in data["resources"])))


class SourceRegistry:
    """Source types named by reviewed code. Configuration can only choose among them."""

    def __init__(self, factories=()):
        self._factories = {"fixture": FixtureSource}
        for name, factory in dict(factories).items():
            _identifier(name)
            _require(callable(factory) and name not in self._factories, "invalid source type")
            self._factories[name] = factory

    def configure(self, raw, clock=time.time):
        """Return the configured sources, or none when nothing is configured."""
        if raw is None:
            return ()
        doc = load(raw, MAX_CONFIG)
        _require(set(doc) == {"version", "sources"} and type(doc["version"]) is int
                 and doc["version"] == VERSION and type(doc["sources"]) is list
                 and len(doc["sources"]) <= LIMIT, "invalid source configuration")
        built, seen = [], set()
        for entry in doc["sources"]:
            _require(type(entry) is dict and set(entry) == {"type", "source", "options"}
                     and type(entry["type"]) is str and entry["type"] in self._factories,
                     "unknown source type")
            try:
                source = _source(entry["source"])
                item = self._factories[entry["type"]](source, entry["options"], clock)
            except (AttributeError, KeyError, TypeError) as exc:
                raise ValueError("invalid source configuration") from exc
            _require(source.source_id not in seen, "duplicate source")
            seen.add(source.source_id)
            built.append(item)
        return tuple(built)
