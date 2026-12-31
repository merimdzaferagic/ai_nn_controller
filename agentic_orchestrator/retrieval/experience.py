"""What people noted and what was learnt, for later reviews. It is history and never evidence.

Every entry says where it comes from, what it is about, until when it counts and which version it
is. An entry is told to a model as data, with its age and origin. Nothing in here is a current
value, and nothing that was only suggested comes back from it.
"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import hashlib
import json
from threading import RLock
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import _number
from ..observation.metrics import _environment, _require
from .journal import MemoryStore

NAMESPACE = "agentic_orchestrator.experience"
SCHEMA = 1
KINDS = "note", "lesson"
MAX_ENTRIES = 1024
MAX_TEXT = 1024
MAX_TOLD = 16
MAX_BYTES = 6000


class Refused(ValueError):
    """An entry does not fit, for a short fixed reason."""


@dataclass(frozen=True, slots=True)
class Entry:
    """name, origin and resource together name a series of versions. An entry without a name stands alone."""

    kind: str
    text: str
    origin: str
    created_at: float
    expires_at: float
    name: str | None = None
    version: int = 1
    goal: str | None = None
    resource: str | None = None
    revoked: bool = False

    def __post_init__(self):
        _require(self.kind in KINDS, "unknown kind")
        _require(type(self.text) is str and self.text.strip() and len(self.text) <= MAX_TEXT, "invalid text")
        self.text.encode()    # refuses lone surrogates
        for value in (self.origin, *(v for v in (self.name, self.goal, self.resource) if v is not None)):
            _identifier(value)
        _require(type(self.version) is int and self.version > 0 and type(self.revoked) is bool, "invalid version")
        _require(_number(self.created_at) and _number(self.expires_at) and 0 <= self.created_at < self.expires_at, "invalid times")

    @property
    def id(self):
        doc = asdict(self)
        del doc["revoked"]
        return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()[:24]

    @property
    def series(self):
        return (self.name, self.origin, self.resource, self.goal) if self.name else self.id


class ExperienceMemory:
    """Bounded entries of one environment. Every change is stored before it is returned."""

    def __init__(self, environment, store=None, *, clock=time.time, entries=64, lifetime=30 * 86400):
        _environment(*environment)
        _require(type(entries) is int and 1 <= entries <= MAX_ENTRIES and _number(lifetime) and lifetime > 0, "invalid limits")
        self._environment, self._store = list(environment), MemoryStore() if store is None else store
        self._clock, self._limit, self._lifetime, self._lock = clock, entries, lifetime, RLock()
        self._entries = []
        with self._transaction():
            pass    # refuse an unusable store before anything relies on it

    @contextmanager
    def _transaction(self):
        with self._lock:
            before = self._entries
            try:
                with self._store.transaction():
                    rows = self._store.read(NAMESPACE)
                    self._entries = self._restored(*rows)
                    now = self._clock()
                    yield now
                    self._entries = [e for e in self._entries if now < e.expires_at][-self._limit:]
                    current = {"schema": SCHEMA, "environment": self._environment, "entries": [asdict(e) for e in self._entries]}
                    if rows != [current]:
                        self._store.write(NAMESPACE, current)
            except BaseException:
                self._entries = before
                raise

    def _restored(self, payload=None):
        if payload is None:
            return []
        try:
            _require(payload.keys() == {"schema", "environment", "entries"} and payload["schema"] == SCHEMA, "invalid memory")
            _require(payload["environment"] == self._environment, "another environment")
            _require(len(payload["entries"]) <= MAX_ENTRIES, "invalid memory")
            return [Entry(**item) for item in payload["entries"]]
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError("invalid memory") from exc

    # Changes

    def add(self, kind, text, origin, *, goal=None, resource=None, seconds=None):
        """Remember something once."""
        with self._transaction() as now:
            entry = Entry(kind, text, origin, now, now + min(seconds or self._lifetime, self._lifetime), goal=goal, resource=resource)
            if entry.id not in {e.id for e in self._entries}:
                self._entries = [*self._entries, entry]
            return entry

    def put(self, name, version, kind, text, origin, *, goal=None, resource=None, until=None):
        """Remember one version of something named. A newer one takes its place, an older one changes nothing."""
        with self._transaction() as now:
            end = now + self._lifetime if until is None else until
            if end <= now:
                return None
            entry = Entry(kind, text, origin, now, end, name, version, goal, resource)
            known = next((e for e in self._entries if e.series == entry.series), None)
            if known and known.version == version and (known.kind, known.text) != (kind, text):
                raise Refused("conflict")
            if known and known.version >= version:
                return known
            self._entries = [e for e in self._entries if e is not known] + [entry]
            return entry

    def revise(self, name, kind, text, origin, *, goal=None, resource=None):
        """Remember a new version of something named if its text has changed."""
        with self._lock:
            known = next((e for e in self._entries if e.series == (name, origin, resource, goal)), None)
            if known and known.text == text:
                return known
            return self.put(name, known.version + 1 if known else 1, kind, text, origin, goal=goal, resource=resource)

    def revoke(self, key):
        """Never tell this entry again. Say whether it was there."""
        with self._transaction():
            known = next((e for e in self._entries if e.id == key and not e.revoked), None)
            if known:
                self._entries = [replace(e, revoked=True) if e is known else e for e in self._entries]
            return known is not None

    # Reading

    def entries(self):
        """Return what still counts, newest first."""
        with self._transaction():
            pass
        rows = list(enumerate(self._entries))
        return tuple(e for _, e in sorted(rows, key=lambda row: (-row[1].created_at, -row[0])) if not e.revoked)

    def recall(self, *, goal, resource):
        """Return what is about this goal and node, or about everything here."""
        return tuple(e for e in self.entries() if e.goal in (None, goal) and e.resource in (None, resource))

    def tell(self, *, goal, resource):
        """Return the same for a model: newest first, a bounded number, and always with origin and age."""
        rows, now = [], self._clock()
        for e in self.recall(goal=goal, resource=resource)[:MAX_TOLD]:
            rows.append({"kind": e.kind, "text": e.text, "origin": e.origin, "version": e.version,
                         "about": "node" if e.resource else "goal" if e.goal else "everything",
                         "age_seconds": round(now - e.created_at, 1)})
            if len(json.dumps(rows)) > MAX_BYTES:
                return rows[:-1]
        return rows

    def status(self):
        return {"entries": len(self.entries())}


class Recollection:
    """What the reviews are told from a memory. If it cannot be read, they go on without it, and that is logged."""

    def __init__(self, experience, *, log=None, clock=time.time):
        self.experience, self.failed = experience, False
        self._log, self._clock = log or (lambda line: None), clock

    def tell(self, goal):
        rows, failed = [], False
        try:
            rows = self.experience.tell(goal=goal.record_id, resource=goal.resource_id)
        except (OSError, ValueError):
            failed = True
        if failed != self.failed:
            self.failed = failed
            self._log(json.dumps({"audit": "memory", "at": self._clock(), "memory": "failed" if failed else "ready"}, sort_keys=True))
        return rows


class MemoryDesk:
    """What an operator can do with the memory: note, notes and forget."""

    def __init__(self, memory):
        self._memory = memory

    async def note(self, operator, request, mine):
        needed = {"action", "goal", "text"}
        seconds = request.get("seconds")
        _require(needed <= request.keys() <= needed | {"seconds"} and (seconds is None or _number(seconds) and seconds > 0), "invalid request")
        view = mine(request["goal"])
        entry = self._memory.add("note", request["text"], f"operator:{operator.name}", goal=view.goal.record_id,
                                 resource=view.goal.resource_id, seconds=seconds)
        return {"id": entry.id, "expires_at": entry.expires_at}

    def _shown(self, operator, mine):
        """Return what is about the nodes of this operator, but not what belongs to a goal of somebody else."""
        places = {resource for _, resource in operator.scopes}

        def own(entry):
            if entry.goal is None or entry.origin == f"operator:{operator.name}":
                return True
            try:
                mine(entry.goal)
            except KeyError:
                return False
            return not entry.origin.startswith("operator:")
        return [e for e in self._memory.entries() if (e.resource is None or e.resource in places) and own(e)]

    async def notes(self, operator, request, mine):
        _require(request.keys() == {"action"}, "invalid request")
        return {"notes": [asdict(e) | {"id": e.id} for e in self._shown(operator, mine)[:64]]}

    async def forget(self, operator, request, mine):
        _require(request.keys() == {"action", "id"} and type(request["id"]) is str, "invalid request")
        if request["id"] not in {e.id for e in self._shown(operator, mine)} or not self._memory.revoke(request["id"]):
            raise KeyError(request["id"])
        return {"id": request["id"]}
