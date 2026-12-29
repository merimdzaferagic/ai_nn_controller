"""What is known about a network, who says so, and what nobody has said.

Records hold only what an interface reported. What a record means, such as a domain, role or
unit, is a separate Meaning with its own claim, so a name never turns into a fact. Whatever is
absent is unknown. An operation is something an app exposes. No record can say that anybody may
use it, and none has a place for arguments.
"""

from dataclasses import asdict, dataclass, fields
import hashlib
import json
import re

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import _number
from ..observation.metrics import _environment, _require, _tuple, load

SCHEMA = "network-context/1"
BASES = "observed", "declared", "inferred"    # by an interface, a reviewed descriptor, a named rule
AVAILABILITY = "available", "unavailable", "withdrawn"
KINDS = "read", "inspection", "operation", "command", "unknown"
TERMS = "domain", "role", "unit", "quantity", "direction", "time", "effect"    # identifiers
TEXTS = "purpose", "constraint"                                                # reviewed words
MAX_VALIDITY = 3660 * 86400
MAX_NAME = 256
MAX_TEXT = 512
MAX_SCHEMA = 8192
MAX_BYTES = 1 << 22
_ORIGIN = re.compile(r"https?://[A-Za-z0-9][A-Za-z0-9._-]{0,252}(?::([0-9]{1,5}))?")
_SIMPLE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _name(value, limit=MAX_NAME):
    """Names come from apps and nodes, so accept any printable text."""
    _require(type(value) is str and value.strip() and len(value) <= limit and value.isprintable(),
             "invalid name")


def ref(kind, *parts):
    """Return the stable reference of a thing. Names that do not fit are replaced by a digest."""
    plain = ":".join((kind, *parts))
    if all(map(_SIMPLE.fullmatch, parts)) and len(plain) <= 128:
        return plain
    raw = json.dumps(parts).encode()
    return f"{kind}:sha256:{hashlib.sha256(raw).hexdigest()}"


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True, slots=True)
class Claim:
    """Who says something, on what basis and for how long. confidence None means not stated."""

    source: str
    basis: str
    at: float
    until: float
    confidence: float | None = None
    availability: str = "available"

    def __post_init__(self):
        _identifier(self.source)
        _require(self.basis in BASES and self.availability in AVAILABILITY, "invalid claim")
        _require(_number(self.at) and _number(self.until)
                 and 0 <= self.at < self.until <= self.at + MAX_VALIDITY, "invalid validity")
        _require(self.confidence is None or _number(self.confidence) and 0 <= self.confidence <= 1,
                 "invalid confidence")

    def current(self, now):
        return self.availability == "available" and self.at <= now < self.until


class _Record:
    """A thing with a reference. NEEDS names the references that must exist beside it."""

    __slots__ = ()

    def _claimed(self):
        _require(type(self.claim) is Claim, "expected claim")

    @property
    def needs(self):
        return (ref("controller", self.controller),)


@dataclass(frozen=True, slots=True)
class Controller(_Record):
    """A configured controller. instance identifies one run of it, if it offers that.

    The origin says where it was reached. Nothing proves who answered there.
    """

    name: str
    origin: str
    environment_type: str
    environment_id: str
    claim: Claim
    instance: str | None = None

    def __post_init__(self):
        _identifier(self.name)
        found = _ORIGIN.fullmatch(self.origin) if type(self.origin) is str else None
        _require(found and (found[1] is None or 0 < int(found[1]) < 65536), "invalid origin")
        _environment(self.environment_type, self.environment_id)
        if self.instance is not None:
            _identifier(self.instance)
        self._claimed()

    @property
    def ref(self):
        return ref("controller", self.name)

    @property
    def needs(self):
        return ()


@dataclass(frozen=True, slots=True)
class Node(_Record):
    """A node that an app or export names. This does not show that it is connected."""

    controller: str
    node: str
    claim: Claim

    def __post_init__(self):
        _identifier(self.controller)
        _name(self.node)
        self._claimed()

    @property
    def ref(self):
        return ref("node", self.controller, self.node)


@dataclass(frozen=True, slots=True)
class Application(_Record):
    controller: str
    name: str
    claim: Claim
    state: str | None = None

    def __post_init__(self):
        _identifier(self.controller)
        _name(self.name)
        if self.state is not None:
            _identifier(self.state)
        self._claimed()

    @property
    def ref(self):
        return ref("application", self.controller, self.name)


@dataclass(frozen=True, slots=True)
class Membership(_Record):
    """An app says that it reads or controls a node. Two apps on one node are not connected."""

    controller: str
    app: str
    node: str
    reads: bool
    controls: bool
    claim: Claim

    def __post_init__(self):
        _identifier(self.controller)
        _name(self.app)
        _name(self.node)
        _require(type(self.reads) is bool and type(self.controls) is bool, "expected boolean")
        self._claimed()

    @property
    def ref(self):
        return ref("membership", self.controller, self.app, self.node)

    @property
    def needs(self):
        return ref("application", self.controller, self.app), ref("node", self.controller, self.node)


@dataclass(frozen=True, slots=True)
class Measurement(_Record):
    """A metric that an app advertises for a node. It is a name and not a reading."""

    controller: str
    app: str
    node: str
    name: str
    claim: Claim

    def __post_init__(self):
        _identifier(self.controller)
        for value in (self.app, self.node, self.name):
            _name(value)
        self._claimed()

    @property
    def ref(self):
        return ref("measurement", self.controller, self.app, self.node, self.name)

    @property
    def needs(self):
        return (ref("membership", self.controller, self.app, self.node),)


@dataclass(frozen=True, slots=True)
class Operation(_Record):
    """Something an app exposes, with the exact schema of its input as canonical JSON."""

    controller: str
    app: str
    name: str
    kind: str
    nodes: tuple[str, ...]
    schema: str
    claim: Claim

    def __post_init__(self):
        _identifier(self.controller)
        _name(self.app)
        _name(self.name)
        _require(self.kind in KINDS, "unknown kind of operation")
        for node in _tuple(self.nodes, str, LIMITS["nodes"]):
            _name(node)
        _require(list(self.nodes) == sorted(set(self.nodes)), "repeated or unordered node")
        _require(canonical(load(self.schema, MAX_SCHEMA)) == self.schema, "schema is not canonical")
        self._claimed()

    @property
    def ref(self):
        return ref("operation", self.controller, self.app, self.name)

    @property
    def needs(self):
        return (ref("application", self.controller, self.app),
                *(ref("membership", self.controller, self.app, node) for node in self.nodes))

    @property
    def digest(self):
        """Identify exactly what was exposed, independent of when it was read."""
        doc = asdict(self)
        del doc["claim"]
        return hashlib.sha256(canonical(doc).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Relation(_Record):
    """A stated relationship between two records, from source to target if directed."""

    kind: str
    source: str
    target: str
    claim: Claim
    directed: bool = False

    def __post_init__(self):
        for value in (self.kind, self.source, self.target):
            _identifier(value)
        _require(type(self.directed) is bool, "expected boolean")
        _require(self.source != self.target, "a relation needs two ends")
        self._claimed()

    @property
    def ref(self):
        return ref("relation", self.kind, self.source, self.target, self.claim.source)

    @property
    def needs(self):
        return self.source, self.target


@dataclass(frozen=True, slots=True)
class Meaning(_Record):
    """What one property of a record means, according to one source."""

    subject: str
    term: str
    value: str
    claim: Claim

    def __post_init__(self):
        _identifier(self.subject)
        _require(self.term in TERMS + TEXTS, "unknown term")
        if self.term in TERMS:
            _identifier(self.value)
            # Leave a value out if nobody knows it. Then unknown has only one form.
            _require(self.value.lower() not in ("unknown", "none"), "unknown is not a value")
        else:
            _name(self.value, MAX_TEXT)
        self._claimed()

    @property
    def ref(self):
        return ref("meaning", self.subject, self.term, self.claim.source)

    @property
    def needs(self):
        return (self.subject,)


@dataclass(frozen=True, slots=True)
class Gap(_Record):
    """Something that could not be read completely."""

    subject: str
    reason: str

    def __post_init__(self):
        _identifier(self.subject)
        _identifier(self.reason)

    @property
    def ref(self):
        return ref("gap", self.subject, self.reason)

    @property
    def needs(self):
        return (self.subject,)


RECORDS = {"controllers": Controller, "nodes": Node, "applications": Application,
           "memberships": Membership, "measurements": Measurement, "operations": Operation,
           "relations": Relation, "meanings": Meaning, "gaps": Gap}
LIMITS = {"controllers": 16, "nodes": 256, "applications": 256, "memberships": 1024,
          "measurements": 2048, "operations": 1024, "relations": 1024, "meanings": 4096, "gaps": 512}


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything known at one time. A later generation replaces it as a whole."""

    generation: int
    created_at: float
    valid_until: float
    controllers: tuple[Controller, ...]
    nodes: tuple[Node, ...] = ()
    applications: tuple[Application, ...] = ()
    memberships: tuple[Membership, ...] = ()
    measurements: tuple[Measurement, ...] = ()
    operations: tuple[Operation, ...] = ()
    relations: tuple[Relation, ...] = ()
    meanings: tuple[Meaning, ...] = ()
    gaps: tuple[Gap, ...] = ()
    schema: str = SCHEMA

    def __post_init__(self):
        _require(self.schema == SCHEMA, "unsupported context version")
        _require(type(self.generation) is int and self.generation > 0, "invalid generation")
        _require(_number(self.created_at) and _number(self.valid_until)
                 and 0 <= self.created_at < self.valid_until, "invalid validity")
        known = set()
        for name, kind in RECORDS.items():
            refs = [r.ref for r in _tuple(getattr(self, name), kind, LIMITS[name])]
            _require(all(a < b for a, b in zip(refs, refs[1:])), "repeated or unordered record")
            known.update(refs)
        for record in self.records():
            _require(known.issuperset(record.needs), "record refers to something unknown")
            _require(type(record) is Gap or record.claim.at <= self.created_at,
                     "claim is later than the snapshot")

    def records(self):
        return [record for name in RECORDS for record in getattr(self, name)]

    def find(self, wanted):
        return next((record for record in self.records() if record.ref == wanted), None)

    @property
    def complete(self):
        return not self.gaps

    def current(self, now):
        return self.created_at <= now < self.valid_until

    def meaning(self, subject, term):
        """Return (value, basis), or None with why there is none. Sources are never averaged."""
        found = [m for m in self.meanings if (m.subject, m.term) == (subject, term)
                 and m.claim.current(self.created_at)]
        if not found:
            return None, "unknown"
        if len({m.value for m in found}) > 1:
            return None, "conflict"
        return found[0].value, min((m.claim.basis for m in found), key=BASES.index)

    @property
    def digest(self):
        """Identify the content. Times and the generation change nothing here."""
        doc = {name: [asdict(record) for record in getattr(self, name)] for name in RECORDS}
        for rows in doc.values():
            for row in rows:
                if "claim" in row:
                    del row["claim"]["at"], row["claim"]["until"]
        return hashlib.sha256(canonical(doc).encode()).hexdigest()


def snapshot(generation, created_at, valid_until, **records):
    """Build a snapshot from records in any order."""
    _require(records.keys() <= RECORDS.keys(), "unknown kind of record")
    for name, found in records.items():
        _require(type(found) is tuple and len(found) <= LIMITS[name],
                 "invalid or unbounded collection")
    return Snapshot(generation, created_at, valid_until, **{
        name: tuple(sorted(found, key=lambda r: r.ref)) for name, found in records.items()})


# Canonical JSON

def encode(found):
    _require(type(found) is Snapshot, "expected snapshot")
    raw = canonical(asdict(found))
    _require(len(raw) <= MAX_BYTES, "oversized document")
    return raw


def _record(kind, doc):
    _require(type(doc) is dict and doc.keys() == {f.name for f in fields(kind)}, "unexpected fields")
    doc = dict(doc)
    if "claim" in doc:
        doc["claim"] = _record(Claim, doc["claim"])
    if "nodes" in doc:
        _require(type(doc["nodes"]) is list, "expected list")
        doc["nodes"] = tuple(doc["nodes"])
    return kind(**doc)


def decode(raw):
    """Decode one snapshot. Unknown, repeated or missing fields are refused."""
    doc = load(raw, MAX_BYTES)
    _require(doc.keys() == {f.name for f in fields(Snapshot)}, "unexpected fields")
    for name, kind in RECORDS.items():
        _require(type(doc[name]) is list and len(doc[name]) <= LIMITS[name], "invalid collection")
        doc[name] = tuple(_record(kind, item) for item in doc[name])
    return Snapshot(**doc)
