"""Versioned observations of declared metrics. Data only, never authority to act."""

from dataclasses import asdict, dataclass, fields
import json
import os
import stat

from ..goal_lifecycle.goals import _identifier
from .evidence import Evidence, LIMIT, MAX_AGE, _number

SCHEMA = "metric-observation/1"
ABSENT = "metric-absent/1"
ENVIRONMENTS = "physical", "simulated", "twin", "synthetic"
TYPES = "number", "integer", "boolean", "state"
STATUSES = "unavailable", "unknown", "stale"
MAX_DECLARED = 64
MAX_LIFETIME = 3600
MAX_BYTES = 8192


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _tuple(value, kind, limit, minimum=0):
    _require(type(value) is tuple and minimum <= len(value) <= limit
             and all(type(item) is kind for item in value), "invalid or unbounded collection")
    return value


def _pairs(value):
    """Label pairs with unique names. Returns them as a dictionary."""
    _tuple(value, tuple, LIMIT)
    _require(all(len(pair) == 2 for pair in value), "invalid labels")
    for name, _ in value:
        _identifier(name)
    result = dict(value)
    _require(len(result) == len(value), "duplicate label")
    return result


def _environment(kind, name):
    _require(type(kind) is str and kind in ENVIRONMENTS, "unknown environment type")
    _identifier(name)


@dataclass(frozen=True, slots=True)
class Metric:
    """One measurable quantity. The unit is part of its identity and never converted."""

    key: str
    type: str
    unit: str
    minimum: float | None = None
    maximum: float | None = None
    states: tuple[str, ...] = ()
    labels: tuple[tuple[str, tuple[str, ...]], ...] = ()
    max_age: float = MAX_AGE

    def __post_init__(self):
        for value in (self.key, self.unit):
            _identifier(value)
        _require(type(self.type) is str and self.type in TYPES, "unknown metric type")
        bounds = [b for b in (self.minimum, self.maximum) if b is not None]
        _require(all(map(_number, bounds)) and bounds == sorted(bounds)
                 and (not bounds or self.type in ("number", "integer")), "invalid bounds")
        for state in _tuple(self.states, str, LIMIT):
            _identifier(state)
        _require(bool(self.states) == (self.type == "state"), "states belong to a state metric")
        for allowed in _pairs(self.labels).values():
            for value in _tuple(allowed, str, LIMIT, 1):
                _identifier(value)
        _require(_number(self.max_age) and 0 < self.max_age <= MAX_LIFETIME, "invalid maximum age")

    def check(self, value):
        if self.type == "state":
            _require(type(value) is str and value in self.states, "undeclared state")
        elif self.type == "boolean":
            _require(type(value) is bool, "expected boolean")
        else:
            _require(_number(value) and (self.type == "number" or type(value) is int)
                     and (self.minimum is None or value >= self.minimum)
                     and (self.maximum is None or value <= self.maximum), "invalid value")


@dataclass(frozen=True, slots=True)
class Resource:
    """Where a value belongs. `resource` is the identifier used in a goal's scope."""

    node: str
    resource: str
    app: str | None = None

    def __post_init__(self):
        for value in (self.node, self.resource, *(() if self.app is None else (self.app,))):
            _identifier(value)


@dataclass(frozen=True, slots=True)
class Source:
    """Trusted declaration of everything one source may report.

    trusted_time states that the source itself supplies measurement times. Set
    it to False when only the time of receipt is known.
    """

    source_id: str
    producer: str
    environment_type: str
    environment_id: str
    metrics: tuple[Metric, ...]
    resources: tuple[Resource, ...]
    trusted_time: bool = False

    def __post_init__(self):
        for value in (self.source_id, self.producer):
            _identifier(value)
        _environment(self.environment_type, self.environment_id)
        keys = [m.key for m in _tuple(self.metrics, Metric, MAX_DECLARED, 1)]
        places = _tuple(self.resources, Resource, MAX_DECLARED, 1)
        _require(len(set(keys)) == len(keys) and len(set(places)) == len(places),
                 "duplicate declaration")
        _require(type(self.trusted_time) is bool, "expected boolean trusted_time")

    def metric(self, key):
        for metric in self.metrics:
            if metric.key == key:
                return metric
        raise ValueError("undeclared metric")


@dataclass(frozen=True, slots=True)
class MetricObservation:
    """A sample. measured_at comes from the source and received_at from this process.

    receipt_id names a command receipt the source relates to the sample. It is
    not the observation's own identity and proves no effect.
    """

    observation_id: str
    source_id: str
    producer: str
    environment_type: str
    environment_id: str
    node: str
    resource: str
    metric: str
    unit: str
    value: float | int | bool | str
    measured_at: float
    received_at: float
    valid_until: float
    app: str | None = None
    labels: tuple[tuple[str, str], ...] = ()
    quality: float | None = None
    receipt_id: str | None = None
    transformation: str | None = None
    source_ids: tuple[str, ...] = ()
    schema: str = SCHEMA

    @property
    def place(self):
        return Resource(self.node, self.resource, self.app)

    @property
    def series(self):
        return (self.source_id, self.metric, self.place, self.labels)

    @property
    def raw(self):
        return not self.source_ids

    def validate(self):
        """Check everything that needs neither a clock nor a declaration."""
        _require(self.schema == SCHEMA, "unsupported schema")
        for value in (self.observation_id, self.source_id, self.producer, self.node,
                      self.resource, self.metric, self.unit):
            _identifier(value)
        for value in (self.app, self.receipt_id, self.transformation):
            if value is not None:
                _identifier(value)
        _environment(self.environment_type, self.environment_id)
        _require(type(self.value) in (bool, str) or _number(self.value), "invalid value")
        if type(self.value) is str:
            _identifier(self.value)
        for value in _pairs(self.labels).values():
            _identifier(value)
        _require(all(map(_number, (self.measured_at, self.received_at, self.valid_until)))
                 and 0 <= self.measured_at <= self.received_at
                 and self.measured_at < self.valid_until <= self.measured_at + MAX_LIFETIME,
                 "invalid or missing time")
        _require(self.quality is None or (_number(self.quality) and 0 <= self.quality <= 1),
                 "invalid quality")
        ids = _tuple(self.source_ids, str, LIMIT)
        for ref in ids:
            _identifier(ref)
        _require(len(set(ids)) == len(ids) and self.observation_id not in ids
                 and bool(ids) == bool(self.transformation), "invalid lineage")

    def conform(self, source, now):
        """Check a sample against its source's declaration at one moment."""
        self.validate()
        _require((self.source_id, self.producer, self.environment_type, self.environment_id)
                 == (source.source_id, source.producer, source.environment_type,
                     source.environment_id), "source outside assigned scope")
        _require(self.place in source.resources, "undeclared resource")
        metric = source.metric(self.metric)
        _require(self.unit == metric.unit, "unit differs from the declaration")
        metric.check(self.value)
        labels, allowed = _pairs(self.labels), _pairs(metric.labels)
        _require(list(labels) == list(allowed)
                 and all(labels[name] in allowed[name] for name in labels), "undeclared label")
        _require(_number(now) and self.received_at <= now < self.valid_until
                 and self.valid_until <= self.measured_at + metric.max_age,
                 "future or expired sample")


@dataclass(frozen=True, slots=True)
class NoSample:
    """Why there is no value. Never stored as evidence.

    unavailable: the source could not be read. unknown: it answered without a
    usable sample. stale: its latest sample is no longer valid.
    """

    status: str
    source_id: str
    metric: str
    place: Resource
    reason: str
    checked_at: float

    def __post_init__(self):
        _require(type(self.status) is str and self.status in STATUSES, "unknown status")
        for value in (self.source_id, self.metric, self.reason):
            _identifier(value)
        _require(type(self.place) is Resource, "expected resource")
        _require(_number(self.checked_at) and self.checked_at >= 0, "invalid time")


# Canonical JSON

def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate key")
    return result


def load(raw, limit):
    """Decode one bounded JSON object without duplicate keys."""
    _require(type(raw) in (bytes, str) and len(raw) <= limit, "oversized document")
    try:
        doc = json.loads(raw, object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("excessive nesting") from exc
    _require(type(doc) is dict, "expected object")
    return doc


def read_file(path, limit):
    """Read a trusted file. Others must not be able to write to it."""
    _require(os.path.isabs(path), "expected an absolute path")
    handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(handle, "rb") as stream:
        mode = os.fstat(handle).st_mode
        _require(stat.S_ISREG(mode) and not mode & 0o022, "unsafe file")
        raw = stream.read(limit + 1)
    _require(len(raw) <= limit, "oversized file")
    return raw


def load_file(path, limit):
    """Decode a trusted configuration file."""
    return load(read_file(path, limit), limit)


def encode(record):
    if type(record) is MetricObservation:
        record.validate()
        doc = asdict(record)
    else:
        _require(type(record) is NoSample, "expected observation")
        doc = dict(asdict(record), schema=ABSENT)
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    _require(len(raw) <= MAX_BYTES, "oversized observation")
    return raw


def decode(raw):
    doc = load(raw, MAX_BYTES)
    try:
        if doc.get("schema") == ABSENT:
            del doc["schema"]
            return NoSample(**dict(doc, place=Resource(**doc["place"])))
        _require(set(doc) == {f.name for f in fields(MetricObservation)}, "unexpected fields")
        labels, ids = doc["labels"], doc["source_ids"]
        _require(type(labels) is list and all(type(p) is list for p in labels)
                 and type(ids) is list, "invalid collection")
        record = MetricObservation(**dict(doc, labels=tuple(map(tuple, labels)),
                                          source_ids=tuple(ids)))
        record.validate()
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid observation fields") from exc
    return record


# Version 1 evidence carries one gain. Nothing else converts.

def from_evidence(evidence, *, node, producer, received_at):
    _require(type(evidence) is Evidence and evidence.kind == "measurement"
             and _number(evidence.gain), "not a gain measurement")
    _require((evidence.fidelity, evidence.model_version, evidence.policy_version)
             == (None, None, None), "metadata cannot be represented")
    record = MetricObservation(
        evidence.source_ref, evidence.source_id, producer, evidence.environment_type,
        evidence.environment_id, node, evidence.identity, "gain", "dB", evidence.gain,
        evidence.observed_at, received_at, evidence.valid_until, quality=evidence.confidence,
        receipt_id=evidence.correlation_id, transformation=evidence.transformation,
        source_ids=evidence.source_ids)
    record.validate()
    return record


def to_evidence(record, *, provenance):
    _require(type(record) is MetricObservation, "expected observation")
    record.validate()
    _require((record.metric, record.unit, record.app, record.labels) == ("gain", "dB", None, ())
             and _number(record.value), "only an unlabelled gain in dB has a version 1 form")
    evidence = Evidence(
        record.environment_type, record.environment_id, record.source_id, record.observation_id,
        record.resource, "measurement", record.measured_at, record.valid_until, provenance,
        gain=record.value, confidence=record.quality, correlation_id=record.receipt_id,
        transformation=record.transformation, source_ids=record.source_ids)
    evidence.validate(record.received_at)
    return evidence
