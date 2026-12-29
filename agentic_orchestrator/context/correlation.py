"""Puts samples side by side that belong together, or says why that is not possible.

A reviewed policy names the metrics, their units, how the nodes are joined and how close in time
the samples must be. Nothing is averaged, filled in or guessed. A match shows only that values
occurred together. It does not show that one caused the other.
"""

from bisect import bisect_right
from dataclasses import dataclass, field
import json

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import _number
from ..observation.metrics import (MAX_LIFETIME, MetricObservation, _pairs, _require, _tuple, load)
from .contracts import Node, ref

VERSION = 1
MAX_POLICIES = 64
MAX_UNITS = 256
MAX_TERMS = 8
MAX_READINGS = 1024
MAX_SHOWN = 32
MAX_CONFIG = 1 << 18
DIRECTIONS = "out", "in"


@dataclass(frozen=True, slots=True)
class Unit:
    """value * factor + offset is the value in the base unit of its dimension."""

    name: str
    dimension: str
    factor: float = 1
    offset: float = 0

    def __post_init__(self):
        _identifier(self.name)
        _identifier(self.dimension)
        _require(_number(self.factor) and self.factor > 0 and _number(self.offset), "invalid unit")


class UnitRegistry:
    """The only conversions there are. Two unregistered units are equal only by exact name."""

    def __init__(self, units=()):
        self._units = {}
        for unit in units:
            _require(type(unit) is Unit and unit.name not in self._units
                     and len(self._units) < MAX_UNITS, "repeated or too many units")
            self._units[unit.name] = unit

    def convert(self, value, unit, wanted):
        """Return the value in another unit. The error says why that is not possible."""
        if unit == wanted:
            return value
        one, other = self._units.get(unit), self._units.get(wanted)
        _require(one and other, "unknown-unit")
        _require(one.dimension == other.dimension, "another-dimension")
        _require(_number(value), "invalid-value")
        result = (value * one.factor + one.offset - other.offset) / other.factor
        _require(_number(result), "invalid-value")
        return result


@dataclass(frozen=True, slots=True)
class Term:
    """One value of a policy. Without a relation it belongs to the subject itself.

    tolerance is how far several sources of it may differ. clock_error is how far their
    clocks may be off, in seconds.
    """

    name: str
    metric: str
    unit: str
    source: str | None = None
    relation: str | None = None
    direction: str | None = None
    labels: tuple[tuple[str, str], ...] = ()
    tolerance: float = 0
    clock_error: float = 0
    quality: float | None = None

    def __post_init__(self):
        for value in (self.name, self.metric, self.unit):
            _identifier(value)
        for value in (self.source, self.relation):
            if value is not None:
                _identifier(value)
        _require(self.direction in (None, *DIRECTIONS)
                 and (self.direction is None or self.relation is not None), "invalid direction")
        for value in _pairs(self.labels).values():
            _identifier(value)
        _require(all(_number(v) and v >= 0 for v in (self.tolerance, self.clock_error)),
                 "invalid tolerance")
        _require(self.quality is None or _number(self.quality) and 0 <= self.quality <= 1,
                 "invalid quality")


@dataclass(frozen=True, slots=True)
class Policy:
    """Which values are put side by side, and what is asked about them. Times are in seconds."""

    name: str
    method: str
    terms: tuple[Term, ...]
    window: float     # between the first and the last sample
    max_age: float
    options: str = "{}"

    def __post_init__(self):
        _identifier(self.name)
        _identifier(self.method)
        _tuple(self.terms, Term, MAX_TERMS, 2)
        _require(self.terms[0].relation is None, "the first term belongs to the subject")
        _require(len({t.name for t in self.terms}) == len(self.terms)
                 and len({(t.metric, t.source, t.relation, t.direction, t.labels)
                          for t in self.terms}) == len(self.terms), "repeated term")
        _require(all(_number(v) and 0 < v <= MAX_LIFETIME for v in (self.window, self.max_age)),
                 "invalid time")


@dataclass(frozen=True, slots=True)
class Correlation:
    """The answer to one question, with the samples and relations it rests on.

    matched: the samples belong together and the method gave an outcome. conflict: samples of one
    thing contradict each other. unknown: there is no answer, and reason and term say why. It
    holds until valid_until, permits nothing and shows no cause.
    """

    policy: str
    subject: str
    at: float
    status: str
    reason: str | None = None
    term: str | None = None
    outcome: str | None = None
    support: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    first: float | None = None
    last: float | None = None
    valid_until: float | None = None
    ignored: tuple[tuple[str, str], ...] = ()    # (sample, reason)
    means: str = field(default="temporal-association", init=False)


# Methods: reviewed code that turns {term: value} into a word, or None if it cannot tell

def _close(values, tolerance):
    if all(map(_number, values)):
        return max(values) - min(values) <= tolerance
    return len({(type(v), v) for v in values}) == 1


def agreement(options, terms):
    """Say whether all values are within a tolerance of each other."""
    _require(options.keys() == {"tolerance"} and _number(options["tolerance"])
             and options["tolerance"] >= 0, "invalid tolerance")
    _require(len({t.unit for t in terms}) == 1, "compare values in one unit")
    return lambda values: "agree" if _close(tuple(values.values()), options["tolerance"]) else "differ"


def together(options, terms):
    """Say only that there are matching samples."""
    _require(not options, "unexpected options")
    return lambda values: "together"


class _No(Exception):
    """Ends one question without an outcome."""

    def __init__(self, reason, status="unknown", **details):
        self.reason, self.status, self.details = reason, status, details


class Correlator:
    """Answers questions by reviewed policies. It keeps nothing between two questions.

    resources maps resource names to nodes of the context. Without an entry, a resource must have
    the reference of its node as its name.
    """

    def __init__(self, policies, units=UnitRegistry(), methods=None, *, resources=None):
        known = {"agreement": agreement, "together": together}
        for name, method in dict(methods or {}).items():
            _identifier(name)
            _require(callable(method) and name not in known, "invalid method")
            known[name] = method
        self._units, self._resources, self._policies = units, dict(resources or {}), {}
        for policy in policies:
            _require(type(policy) is Policy and policy.name not in self._policies
                     and len(self._policies) < MAX_POLICIES, "repeated or too many policies")
            _require(policy.method in known, "unknown method")
            judge = known[policy.method](load(policy.options, MAX_CONFIG), policy.terms)
            self._policies[policy.name] = policy, judge

    @classmethod
    def read(cls, raw, methods=None, **options):
        """Build from a trusted JSON document."""
        doc = load(raw, MAX_CONFIG)
        _require(type(doc) is dict and doc.keys() == {"version", "units", "policies"}
                 and type(doc["version"]) is int and doc["version"] == VERSION
                 and type(doc["units"]) is list and type(doc["policies"]) is list, "invalid policies")
        try:
            units = UnitRegistry(Unit(**item) for item in doc["units"])
            policies = [Policy(**item | {
                "terms": tuple(Term(**term | {"labels": tuple(term.get("labels", {}).items())})
                               for term in item["terms"]),
                "options": json.dumps(item.get("options", {}))}) for item in doc["policies"]]
            return cls(policies, units, methods, **options)
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError("invalid policies") from exc

    def correlate(self, name, subject, readings, net):
        """Answer one policy for one node, as of the moment of the graph."""
        _require(name in self._policies, "unknown policy")
        _tuple(readings, MetricObservation, MAX_READINGS)
        _require(type(net.find(subject)) is Node, "the subject is not a current node")
        policy, judge = self._policies[name]
        ignored, links = {}, {}
        try:
            result = self._answer(policy, judge, subject, readings, net, ignored, links)
        except _No as no:
            result = {"status": no.status, "reason": no.reason, **no.details}
        return Correlation(name, subject, net.now, links=tuple(sorted(links)),
                           ignored=tuple(sorted(ignored.items())[:MAX_SHOWN]), **result)

    def _answer(self, policy, judge, subject, readings, net, ignored, links):
        series, nodes = {}, set()
        for term in policy.terms:
            node = subject if term.relation is None else self._linked(term, subject, net, links)
            nodes.add(node)
            found = self._samples(term, policy, node, readings, net, ignored)
            for record, value in found:
                series.setdefault((term.name, record.source_id), []).append((record, value))
        chosen = self._aligned(policy, series)
        values, used = {}, {}
        for term in policy.terms:
            mine = [pick for (name, _), pick in chosen.items() if name == term.name]
            if not _close([value for _, value in mine], term.tolerance):
                raise _No("sources-disagree", "conflict", term=term.name,
                          conflicts=tuple(sorted(r.observation_id for r, _ in mine)))
            for record, _ in mine:
                if used.setdefault(record.observation_id, term.name) != term.name:
                    raise _No("same-sample", term=term.name)
            values[term.name] = min(mine, key=lambda m: (-m[0].measured_at, m[0].source_id))[1]
        records = [record for record, _ in chosen.values()]
        claims = [net.find(node).claim for node in nodes] + list(links.values())
        rests = {"support": tuple(sorted(used)), "first": min(r.measured_at for r in records),
                 "last": max(r.measured_at for r in records),
                 "valid_until": min(*(r.valid_until for r in records), *(c.until for c in claims),
                                    *(r.measured_at + policy.max_age for r in records))}
        try:
            outcome = judge(values)
            if outcome is not None:
                _identifier(outcome)
        except Exception:  # noqa: BLE001 - a method must not end the turn
            raise _No("method-failed", **rests) from None
        if outcome is None:
            raise _No("undecided", **rests)
        return {"status": "matched", "outcome": outcome, **rests}

    @staticmethod
    def _linked(term, subject, net, links):
        """Return the one node that a stated relation joins to the subject."""
        if net.disputes(subject, term.relation):
            raise _No("disputed-link", term=term.name)
        found = net.links(subject, term.relation)
        others = {}
        for edge in found.items:
            way = None if not edge.directed else "out" if edge.source == subject else "in"
            if term.direction in (None, way):
                others.setdefault(edge.target if edge.source == subject else edge.source, []).append(edge)
        links.update((edge.ref, edge.claim) for edges in others.values() for edge in edges)
        if not found.complete or len(others) != 1:
            raise _No("cut-off" if not found.complete else "ambiguous-link" if others else "no-link",
                      term=term.name)
        return next(iter(others))

    def _samples(self, term, policy, node, readings, net, ignored):
        """Return the usable samples of one term with their value in its unit."""
        owner = net.find(ref("controller", net.find(node).controller))
        found, refused = {}, []
        for record in sorted(readings, key=lambda r: (r.observation_id, r.app or "", r.measured_at)):
            if (record.metric != term.metric or term.source not in (None, record.source_id)
                    or self._resources.get(record.resource, record.resource) != node):
                continue
            reason = self._unfit(record, term, policy, owner, net.now)
            if reason is None:
                try:
                    value = self._units.convert(record.value, record.unit, term.unit)
                except ValueError as exc:
                    reason = str(exc)
            if reason:
                ignored[record.observation_id] = reason
                refused.append((record.measured_at, record.observation_id, reason))
                continue
            # The same sample can arrive twice, for example through two apps.
            for key in (("id", record.observation_id), ("moment", record.source_id, record.measured_at)):
                other = found.setdefault(key, (record, value))
                if (other[0].value, other[0].unit, other[0].measured_at) != (
                        record.value, record.unit, record.measured_at):
                    raise _No("contradicting-sample", "conflict", term=term.name, conflicts=tuple(
                        sorted({other[0].observation_id, record.observation_id})))
        if not found:
            raise _No(max(refused)[2] if refused else "no-sample", term=term.name)
        return [pair for key, pair in found.items() if key[0] == "moment"]

    @staticmethod
    def _unfit(record, term, policy, owner, now):
        """Return why a sample cannot count here, or None."""
        if (record.environment_type, record.environment_id) != (owner.environment_type, owner.environment_id):
            return "another-environment"
        if record.environment_type == "twin":
            return "twin"
        if not record.raw:
            return "derived"
        if record.labels != term.labels:
            return "other-labels"
        if max(record.measured_at, record.received_at) > now:
            return "future"
        if now >= record.valid_until:
            return "expired"
        if now >= record.measured_at + policy.max_age:
            return "too-old"
        if term.quality is not None and record.quality is None:
            return "unknown-quality"
        if term.quality is not None and record.quality < term.quality:
            return "low-quality"
        return None

    @staticmethod
    def _aligned(policy, series):
        """Return the newest sample of every series such that all were certainly taken together."""
        error = {term.name: term.clock_error for term in policy.terms}
        reason = "misaligned"
        rows = {key: sorted(found, key=lambda pair: pair[0].measured_at) for key, found in series.items()}
        when = {key: [r.measured_at for r, _ in found] for key, found in rows.items()}
        for end in sorted({t for times in when.values() for t in times}, reverse=True):
            place = {key: bisect_right(times, end) for key, times in when.items()}
            if 0 in place.values():
                break
            chosen = {key: rows[key][n - 1] for key, n in place.items()}
            times = [(r.measured_at, error[name]) for (name, _), (r, _) in chosen.items()]
            if max(t + e for t, e in times) - min(t - e for t, e in times) <= policy.window:
                return chosen
            if max(t - e for t, e in times) - min(t + e for t, e in times) <= policy.window:
                reason = "time-uncertain"
        raise _No(reason)


def evidence(collector):
    """Return the samples that a collector accepts as evidence now, as it first accepted them."""
    found = (collector.current(record.observation_id) for record in collector.shown
             if type(record) is MetricObservation)
    return tuple(record for record in found if record is not None)
