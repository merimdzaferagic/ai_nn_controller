"""Read-only historical references. No goal mutations, policy or dispatch."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from typing import Protocol

from .evidence import LIMIT, MAX_AGE, _number
from .goals import GoalBook, _identifier
from .storage import FileStore, PersistentGoalBook

NAMESPACE = "agentic_orchestrator.memory"
VERSION = 1
MAX_BYTES = 65536


@dataclass(frozen=True, slots=True)
class Namespace:
    orchestrator: str
    environment_type: str
    environment_id: str

    def __post_init__(self):
        _identifier(self.orchestrator)
        _identifier(self.environment_id)
        if self.environment_type not in ("physical", "simulated", "synthetic", "twin"):
            raise ValueError("invalid environment")


@dataclass(frozen=True, slots=True)
class Query(Namespace):
    goal: str
    scope: str
    max_age: float
    min_confidence: float
    budget: int


@dataclass(frozen=True, slots=True)
class Reference(Namespace):
    goal: str
    scope: str
    event: str
    decision: str
    category: str
    observed_at: float
    valid_until: float
    confidence: float
    provenance: str
    revoked: bool


class Retrieval(Protocol):
    def retrieve(self, query: Query) -> tuple[Reference, ...]: ...


def _check(space, item, quality):
    if Namespace(item.orchestrator, item.environment_type, item.environment_id) != space:
        raise ValueError("wrong namespace")
    _identifier(item.goal)
    _identifier(item.scope)
    if not _number(quality) or not 0 <= quality <= 1:
        raise ValueError("invalid confidence")


class Exact:
    """One trusted binding, bounded source and nondecreasing UTC clock."""

    def __init__(self, space, read, clock):
        self._space = space
        self._read = read
        self._clock = clock
        self._last = 0
        self._records()  # Reject incompatible sources before readiness.

    def _records(self):
        rows = self._read()
        if type(rows) is not tuple or len(rows) > LIMIT:
            raise ValueError("invalid snapshot")
        seen = set()
        for row in rows:
            if type(row) is not Reference:
                raise ValueError("expected reference")
            _check(self._space, row, row.confidence)
            for value in (row.event, row.decision, row.provenance):
                _identifier(value)
            if (row.event in seen or type(row.revoked) is not bool
                    or row.category not in ("evidence", "lesson", "operator_constraint")
                    or not _number(row.observed_at) or not _number(row.valid_until)
                    or not 0 <= row.observed_at < row.valid_until <= row.observed_at + MAX_AGE):
                raise ValueError("invalid or duplicate reference")
            seen.add(row.event)
        return rows

    def retrieve(self, query: Query) -> tuple[Reference, ...]:
        if type(query) is not Query:
            raise ValueError("expected query")
        _check(self._space, query, query.min_confidence)
        if (type(query.budget) is not int or not 1 <= query.budget <= LIMIT
                or not _number(query.max_age) or not 0 < query.max_age <= MAX_AGE):
            raise ValueError("invalid query bounds")
        rows = self._records()
        now = self._clock().timestamp()
        if not _number(now) or now < self._last:
            raise ValueError("invalid clock")
        self._last = now
        matches = (r for r in rows if not r.revoked
                   and (r.goal, r.scope) == (query.goal, query.scope)
                   and 0 <= now - r.observed_at < query.max_age and now < r.valid_until
                   and r.confidence >= query.min_confidence)
        return tuple(sorted(matches, key=lambda r: (-r.observed_at, r.event))[:query.budget])


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _decode(raw):
    try:
        doc = json.loads(raw, object_pairs_hook=_object)
    except RecursionError as exc:
        raise ValueError("excessive nesting") from exc
    if type(doc) is not dict:
        raise ValueError("expected object")
    return doc


def _absolute(path):
    if type(path) is not str or not Path(path).is_absolute():
        raise ValueError("expected absolute path")
    return Path(path)


def _file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected regular file")
        raw = os.read(fd, MAX_BYTES + 1)
        if len(raw) > MAX_BYTES or os.read(fd, 1):
            raise ValueError("oversized snapshot")
    finally:
        os.close(fd)
    doc = _decode(raw)
    if (set(doc) != {"namespace", "version", "records"} or doc["namespace"] != NAMESPACE
            or type(doc["version"]) is not int or doc["version"] != VERSION
            or type(doc["records"]) is not list or len(doc["records"]) > LIMIT):
        raise ValueError("incompatible snapshot")
    try:
        return tuple(Reference(**row) for row in doc["records"])
    except TypeError as exc:
        raise ValueError("invalid reference fields") from exc


def _local(records):
    return lambda: records


def _snapshot(records, path):
    if records:
        raise ValueError("conflicting sources")
    location = _absolute(path)
    return lambda: _file(location)


def _persistent(clock, assignments, directory):
    return PersistentGoalBook(clock, assignments, FileStore(_absolute(directory)))


_GOALS = {"memory": GoalBook, "file": _persistent}
_SOURCES = {"memory": _local, "file": _snapshot}


def configure(env, clock, assignments, records=()) -> tuple[GoalBook, Retrieval | None]:
    """Trusted setup only. Validate retrieval before opening any checkpoint."""
    directory = env.get("AGENTIC_ORCHESTRATOR_STORE")
    goal = env.get("AGENTIC_GOAL_BACKEND", "memory" if directory is None else "file")
    if goal not in _GOALS or (goal == "file") != (directory is not None):
        raise ValueError("invalid goal store configuration")

    raw = env.get("AGENTIC_MEMORY", '{"backend":"off"}')
    if len(raw) > 4096:
        raise ValueError("oversized configuration")
    options = _decode(raw)
    backend = options.pop("backend", "memory")
    memory = None
    if backend == "off":
        if options or records:
            raise ValueError("unexpected disabled settings")
    else:
        if type(backend) is not str or backend not in _SOURCES:
            raise ValueError("unknown source")
        try:
            space = Namespace(*(options.pop(k) for k in (
                "orchestrator", "environment_type", "environment_id")))
            read = _SOURCES[backend](records, **options)
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid source configuration") from exc
        memory = Exact(space, read, clock)

    args = () if directory is None else (directory,)
    return _GOALS[goal](clock, assignments, *args), memory
