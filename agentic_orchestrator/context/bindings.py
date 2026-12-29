"""Turns advertised metrics into qualified observations of the controller's optional export.

A name says neither unit nor time, so nothing is bound without a rule that a person reviewed.
A rule names metrics and how their time is known. Which nodes have them comes from the
context. A description in a profile can only take a binding away.

Every node is read once per metric, however many apps advertise it, so one sample never looks
like two. The export keeps its own copies, and no app's queue is read.
"""

from dataclasses import dataclass
import json
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.collector import MAX_SERIES, Collector
from ..observation.evidence import LIMIT
from ..observation.metrics import MAX_DECLARED, Metric, Resource, Source, _require, _tuple, load
from ..observation.sources import MAX_CONFIG, SubscribingSource
from ..observation.transport import _NODE
from .contracts import _name
from .discovery import ALL

VERSION = 1
_OPTIONS = {"timeout", "interval", "time", "identity", "sampled_on_send", "token"}
_OWN = "time", "identity"


@dataclass(frozen=True, slots=True)
class Rule:
    """One reviewed statement: these fields of this controller are these metrics.

    trusted_time and options mean the same as for the REST source. options is JSON.
    """

    source_id: str
    controller: str
    producer: str
    metrics: tuple[Metric, ...]
    fields: tuple[str, ...]
    trusted_time: bool = False
    options: str = "{}"
    resource: str | None = None    # prefix of the resource that goals name

    def __post_init__(self):
        for value in (self.source_id, self.controller, self.producer):
            _identifier(value)
        _tuple(self.metrics, Metric, MAX_DECLARED, 1)
        for field in _tuple(self.fields, str, MAX_DECLARED, 1):
            _name(field)
        own = [self.settings[key] for key in _OWN if key in self.settings]
        names = [*self.fields, *own]
        _require(len(self.metrics) == len(self.fields) and len(set(names)) == len(names)
                 and len({m.key for m in self.metrics}) == len(self.metrics), "repeated metric or field")
        _require(ALL not in names and not any(m.labels for m in self.metrics), "invalid metric")
        for field in own:
            _name(field)
        _require(len(own) in (0, 2) and not (own and self.settings.get("sampled_on_send")),
                 "name the time and identity fields, or state sampled_on_send")
        _require(type(self.trusted_time) is bool, "expected boolean trusted_time")
        _require(self.prefix.endswith(":"), "a resource prefix ends in a colon")
        _identifier(self.prefix + "0")

    @property
    def settings(self):
        return load(self.options, MAX_CONFIG)

    @property
    def prefix(self):
        return f"node:{self.controller}:" if self.resource is None else self.resource


def read_rules(raw):
    """Decode trusted rules. Two of them may never claim the same field, metric or resource."""
    doc = load(raw, MAX_CONFIG)
    _require(type(doc) is dict and doc.keys() == {"version", "readers"}
             and type(doc["version"]) is int and doc["version"] == VERSION
             and type(doc["readers"]) is list and len(doc["readers"]) <= LIMIT, "invalid rules")
    try:
        rules = tuple(map(_rule, doc["readers"]))
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid rule") from exc
    ids = [r.source_id for r in rules]
    keys = [(r.controller, m.key) for r in rules for m in r.metrics]
    fields = [(r.controller, field) for r in rules for field in r.fields]
    _require(all(len(set(values)) == len(values) for values in (ids, keys, fields)),
             "one sample would get two identities")
    owners = {}
    _require(all(owners.setdefault(r.prefix, r.controller) == r.controller for r in rules),
             "two controllers share a resource")
    return rules


def _rule(item):
    needed = {"source_id", "controller", "producer", "metrics"}
    _require(needed <= item.keys() <= needed | {"trusted_time", "options", "resource"}
             and type(item["metrics"]) is list, "unexpected rule fields")
    options = item.get("options", {})
    _require(options.keys() <= _OPTIONS, "unexpected options")
    metrics = [dict(entry) for entry in item["metrics"]]
    fields = tuple(entry.pop("field") for entry in metrics)
    return Rule(**item | {
        "options": json.dumps(options, sort_keys=True), "fields": fields,
        "metrics": tuple(Metric(**entry | {"states": tuple(entry.get("states", ()))})
                         for entry in metrics)})


@dataclass(frozen=True, slots=True)
class Binding:
    """One series and every advertisement it rests on. It is no sample and permits nothing."""

    source_id: str
    metric: str
    place: Resource
    measurements: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Unbound:
    """Why a metric of a rule has no series, at one node or anywhere."""

    source_id: str
    metric: str
    node: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class Reading:
    """A source to configure, with its options as JSON."""

    source: Source
    options: str


@dataclass(frozen=True, slots=True)
class Plan:
    sources: tuple[Reading, ...] = ()
    bindings: tuple[Binding, ...] = ()
    unbound: tuple[Unbound, ...] = ()


def plan(found, rules, now):
    """Match rules with what a snapshot advertises now. The same input gives the same plan."""
    sources, bindings, unbound = [], [], []
    controllers = {c.name: c for c in found.controllers if c.claim.current(now)}
    advertised = {}
    for row in found.measurements:
        if row.claim.current(now) and row.controller in controllers:
            advertised.setdefault((row.controller, row.name), {}).setdefault(row.node, []).append(row.ref)
    for rule in rules:
        controller, places, used = controllers.get(rule.controller), {}, []

        def miss(metric, node, reason):
            unbound.append(Unbound(rule.source_id, metric.key, node, reason))

        for metric, field in zip(rule.metrics, rule.fields):
            nodes = advertised.get((rule.controller, field), {})
            if controller is None or not nodes:
                miss(metric, None, "not-advertised" if controller else "no-controller")
            for node in sorted(nodes, key=lambda n: (len(n), n)):
                refs = tuple(sorted(nodes[node]))
                reason = _objection(found, rule, metric, node, refs, advertised)
                if reason is None and node not in places and len(places) == MAX_DECLARED:
                    reason = "too-many-nodes"
                if reason is None and len(bindings) == MAX_SERIES:
                    reason = "too-many-series"
                if reason:
                    miss(metric, node, reason)
                    continue
                place = places.setdefault(node, Resource(node, rule.prefix + node))
                bindings.append(Binding(rule.source_id, metric.key, place, refs))
                if (metric, field) not in used:
                    used.append((metric, field))
        if used:
            sources.append(Reading(
                Source(rule.source_id, rule.producer, controller.environment_type,
                       controller.environment_id, tuple(metric for metric, _ in used),
                       tuple(places.values()), rule.trusted_time),
                json.dumps(rule.settings | {"origin": controller.origin, "fields": {
                    metric.key: field for metric, field in used}}, sort_keys=True)))
    return Plan(tuple(sources), tuple(bindings), tuple(unbound))


def _objection(found, rule, metric, node, refs, advertised):
    """Return why this metric of this node cannot be qualified, or None."""
    if not _NODE.fullmatch(node):
        return "unsupported-node"
    if any(node not in advertised.get((rule.controller, rule.settings[key]), {})
           for key in _OWN if key in rule.settings):
        return "no-acquisition-data"
    for reference in refs:
        unit, basis = found.meaning(reference, "unit")
        if basis == "conflict" or unit not in (None, metric.unit):
            return "unit-conflict"
        when, basis = found.meaning(reference, "time")
        if rule.trusted_time and (basis == "conflict" or when not in (None, "acquired")):
            return "time-conflict"
    return None


class _Bound:
    """Passes on only the reports of bound series.

    A source reads every metric at every node. That would bring back combinations that nobody
    advertises, or that a description ruled out.
    """

    def __init__(self, item, pairs):
        self.source, self._item, self._pairs = item.source, item, pairs

    def _wanted(self, record):
        return (record.metric, record.place) in self._pairs

    async def discover(self):
        return await self._item.discover()

    async def read(self, selection):
        return tuple(filter(self._wanted, await self._item.read(selection)))

    async def health(self):
        return await self._item.health()

    async def close(self):
        await self._item.close()


class _Followed(_Bound):
    async def subscribe(self, selection):
        async for record in self._item.subscribe(selection):
            if self._wanted(record):
                yield record


class ObservationBinder:
    """Keeps one collector in step with a NetworkContextService.

    make builds a source, for example rest_sources([...]) with the origins that reviewed code
    allows. Call update() after a refresh. Between two updates the collector is offered only
    while everything it rests on still stands.
    """

    def __init__(self, context, rules, make, *, clock=time.time):
        self._context, self._rules, self._make = context, _tuple(rules, Rule, LIMIT), make
        self._clock = clock
        self._collector, self._basis = None, None
        self._closed = False
        self.plan = Plan()

    @property
    def collector(self):
        """Return the collector while the context supports it, else None. Ask before each use."""
        if self._collector is None or self._context.objections(self._basis, partial=True):
            return None
        return self._collector

    @property
    def bindings(self):
        """Return what the collector is bound to now. It is empty whenever collector is None."""
        return self.plan.bindings if self.collector else ()

    async def update(self):
        """Match the rules again. A new collector begins only if something bound has changed.

        It trusts only what is measured from then on, as after any restart.
        """
        _require(not self._closed, "binder is closed")
        found = self._context.snapshot(partial=True)
        wanted = plan(found, self._rules, self._clock()) if found else Plan()
        if wanted.sources == self.plan.sources and wanted.bindings == self.plan.bindings and self.collector:
            self.plan = wanted
            return
        old, self._collector, self._basis, self.plan = self._collector, None, None, wanted
        try:
            if wanted.sources:
                basis = self._context.basis(
                    *{key: None for b in wanted.bindings for key in b.measurements}, partial=True)
                self._collector, self._basis = self._build(wanted), basis
        finally:
            if old:
                await old.close()

    def _build(self, wanted):
        pairs, sources = {}, []
        for binding in wanted.bindings:
            pairs.setdefault(binding.source_id, set()).add((binding.metric, binding.place))
        for item in wanted.sources:
            source = self._make(item.source, load(item.options, 2 * MAX_CONFIG), self._clock)
            kind = _Followed if isinstance(source, SubscribingSource) else _Bound
            sources.append(kind(source, pairs[item.source.source_id]))
        first = wanted.sources[0].source
        return Collector(first.environment_type, first.environment_id, sources, self._clock)

    async def close(self):
        """Stop reading for good."""
        old, self._collector, self._basis, self._closed = self._collector, None, None, True
        self.plan = Plan()
        if old:
            await old.close()
