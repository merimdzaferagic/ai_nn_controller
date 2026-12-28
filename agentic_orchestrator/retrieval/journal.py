"""Bounded journal of what was decided and what independent readings showed afterwards.

An entry never sends, repeats or authorizes anything, also not after a restart. A receipt
alone says nothing about the outcome. A satisfied outcome says that the expected readings
were seen, not what caused them.
"""

from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import re
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import LIMIT, MAX_AGE, _number
from ..observation.metrics import MetricObservation, _environment, _require, _tuple
from .memory import Reference

NAMESPACE = "agentic_orchestrator.journal"
SCHEMA = 1
STATES = "unknown", "partial", "satisfied", "failed"
KINDS = "rule", "skill", "twin"
RULINGS = "keep", "change", "retire"
MAX_RUNS = 1024
MAX_KEEP = 366 * 86400
MAX_WINDOW = 86400
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z._:+-]{0,127}")


def _name(*values):
    for value in values:
        _identifier(value)


def _time(*values):
    _require(all(_number(v) and v >= 0 for v in values), "invalid time")


@dataclass(frozen=True, slots=True)
class Expect:
    """A reading that would show the expected outcome. The range includes both ends."""

    metric: str
    unit: str
    low: float
    high: float

    def __post_init__(self):
        _name(self.metric, self.unit)
        _require(_number(self.low) and _number(self.high) and self.low <= self.high,
                 "invalid range")


@dataclass(frozen=True, slots=True)
class Used:
    """An exact version of something that took part in a decision."""

    kind: str
    name: str
    version: str

    def __post_init__(self):
        _require(self.kind in KINDS, "unknown kind")
        _name(self.name)
        _require(type(self.version) is str and _VERSION.fullmatch(self.version),
                 "invalid version")


@dataclass(frozen=True, slots=True)
class Run:
    """One decision. Receipts and readings must name its correlation to belong to it."""

    run: str
    correlation: str
    goal: str
    revision: int
    environment_type: str
    environment_id: str
    resource: str
    decision: str
    verdict: str | None
    evidence: tuple[str, ...]
    at: float
    until: float
    expect: tuple[Expect, ...] = ()
    used: tuple[Used, ...] = ()

    def __post_init__(self):
        _name(self.run, self.correlation, self.goal, self.resource, self.decision)
        if self.verdict is not None:
            _name(self.verdict)
        _require(type(self.revision) is int and self.revision > 0, "invalid revision")
        _environment(self.environment_type, self.environment_id)
        _name(*_tuple(self.evidence, str, LIMIT))
        _time(self.at, self.until)
        _require(self.at < self.until <= self.at + MAX_WINDOW, "invalid window")
        _tuple(self.expect, Expect, LIMIT)
        _require(len({e.metric for e in self.expect}) == len(self.expect), "repeated metric")
        _tuple(self.used, Used, LIMIT)


@dataclass(frozen=True, slots=True)
class Receipt:
    """Somebody confirmed that a request arrived. accepted=False is an error reply."""

    ref: str
    source: str
    producer: str
    correlation: str
    at: float
    accepted: bool

    def __post_init__(self):
        _name(self.ref, self.source, self.producer, self.correlation)
        _time(self.at)
        _require(type(self.accepted) is bool, "expected boolean")


@dataclass(frozen=True, slots=True)
class Seen:
    """The part of an observation that the outcome depends on."""

    ref: str
    source: str
    producer: str
    metric: str
    value: float
    measured_at: float
    valid_until: float

    def __post_init__(self):
        _name(self.ref, self.source, self.producer, self.metric)
        _time(self.measured_at, self.valid_until)
        _require(_number(self.value), "invalid value")


@dataclass(frozen=True, slots=True)
class Entry:
    run: Run
    receipt: Receipt | None = None
    seen: tuple[Seen, ...] = ()
    revoked: bool = False

    def __post_init__(self):
        _require(type(self.run) is Run, "expected run")
        _require(self.receipt is None or type(self.receipt) is Receipt, "expected receipt")
        _tuple(self.seen, Seen, LIMIT)
        _require(type(self.revoked) is bool, "expected boolean")

    def decisive(self):
        """Return the newest independent reading of each expected metric."""
        found = {}
        for item in self.seen:
            if self._independent(item) and (
                    item.metric not in found
                    or item.measured_at > found[item.metric].measured_at):
                found[item.metric] = item
        return found

    def _independent(self, item):
        receipt = self.receipt
        return receipt is None or (item.source != receipt.source
                                   and item.producer != receipt.producer
                                   and item.measured_at > receipt.at)

    @property
    def state(self):
        """Judge the readings only. This does not depend on the order of arrival."""
        found = self.decisive()
        met = [e.low <= found[e.metric].value <= e.high
               for e in self.run.expect if e.metric in found]
        if not met:
            return "unknown"
        if len(met) < len(self.run.expect):
            return "partial"
        return "satisfied" if all(met) else "partial" if any(met) else "failed"


@dataclass(frozen=True, slots=True)
class Lesson:
    """Counts for one exact version. A candidate for review that changes nothing."""

    used: Used
    counts: tuple[tuple[str, int], ...]
    basis: str       # digest of the runs and states that were counted
    status: str = "candidate"


@dataclass(frozen=True, slots=True)
class Ruling:
    """What a person decided about a lesson. Nothing reads this to change behaviour."""

    used: Used
    basis: str
    reviewer: str
    ruling: str
    at: float

    def __post_init__(self):
        _require(type(self.used) is Used and self.ruling in RULINGS, "invalid ruling")
        _name(self.basis, self.reviewer)
        _time(self.at)


class MemoryStore:
    """Keeps the journal until the process ends."""

    def __init__(self):
        self._rows = []

    def transaction(self):
        return nullcontext()

    def read(self, query):
        return self._rows

    def write(self, key, value, tags=None):
        self._rows = [value]


def _record(kind, data, **nested):
    _require(type(data) is dict, "expected object")
    data = dict(data)
    for name, build in nested.items():
        data[name] = build(data[name])
    return kind(**data)


def _many(kind):
    def build(items):
        _require(type(items) is list, "expected list")
        return tuple(_record(kind, item) for item in items)
    return build


def _entry(data):
    return _record(
        Entry, data, seen=_many(Seen),
        receipt=lambda r: None if r is None else _record(Receipt, r),
        run=lambda r: _record(Run, r, evidence=tuple, expect=_many(Expect), used=_many(Used)))


def _plain(value):
    """Return what JSON would give back."""
    return json.loads(json.dumps(value, allow_nan=False))


class Journal:
    """All callers are trusted. Every change is written before it is returned."""

    def __init__(self, store=None, *, clock=time.time, runs=256, keep=7 * 86400):
        _require(type(runs) is int and 1 <= runs <= MAX_RUNS, "invalid number of runs")
        _require(_number(keep) and 0 < keep <= MAX_KEEP, "invalid retention")
        self._store = MemoryStore() if store is None else store
        self._clock, self._limit, self._keep = clock, runs, keep
        self._entries, self._rulings, self._dropped = {}, [], 0
        with self._transaction():
            pass  # refuse an unusable store before the first entry

    # Storage

    @contextmanager
    def _transaction(self):
        with self._store.transaction():
            rows = self._store.read(NAMESPACE)
            try:
                self._restore(*rows)
            except (AttributeError, KeyError, TypeError, RecursionError, OverflowError) as exc:
                raise ValueError("invalid journal") from exc
            now = self._clock()
            _time(now)
            _require(all(e.run.at <= now for e in self._entries.values()), "invalid clock")
            for key in [k for k, e in self._entries.items() if now - e.run.at >= self._keep]:
                self._drop(key)
            yield now
            while len(self._entries) > self._limit:
                self._drop(next(iter(self._entries)))
            current = self._payload()
            if rows != [current]:
                self._store.write(NAMESPACE, current)

    def _restore(self, payload=None):
        self._entries, self._rulings, self._dropped = {}, [], 0
        if payload is None:
            return
        _require(payload.keys() == {"schema", "runs", "rulings", "dropped"}
                 and type(payload["schema"]) is int
                 and type(payload["dropped"]) is int and payload["dropped"] >= 0,
                 "invalid journal")
        self._entries = {e.run.run: e for e in map(_entry, payload["runs"])}
        self._rulings = [_record(Ruling, item, used=lambda u: _record(Used, u))
                         for item in payload["rulings"]]
        self._dropped = payload["dropped"]
        _require(payload == self._payload(), "invalid journal")  # also another schema

    def _payload(self):
        return _plain({"schema": SCHEMA, "runs": [asdict(e) for e in self._entries.values()],
                       "rulings": [asdict(r) for r in self._rulings], "dropped": self._dropped})

    def _drop(self, key):
        del self._entries[key]
        self._dropped += 1

    # Entries

    def open(self, run):
        """Add a decision. The same run again changes nothing."""
        _require(type(run) is Run, "expected run")
        with self._transaction() as now:
            known = self._entries.get(run.run)
            _require(known is None or known.run == run, "another run has this ID")
            _require(run.at <= now, "a run cannot start later")
            if known is None:
                self._entries[run.run] = Entry(run)
                return "accepted"
            return "duplicate"

    def receive(self, run, receipt):
        """Add a receipt, however late. This never asks anybody to send it again."""
        _require(type(receipt) is Receipt, "expected receipt")
        with self._transaction() as now:
            entry, reason = self._find(run, receipt.correlation)
            if reason:
                return reason
            if entry.receipt is not None:
                return "duplicate" if entry.receipt == receipt else "conflict"
            if not entry.run.at <= receipt.at <= now:
                return "wrong-time"
            self._entries[run] = replace(entry, receipt=receipt)
            return "accepted"

    def observe(self, run, reading, correlation):
        """Add an independent reading of the expected metrics."""
        _require(type(reading) is MetricObservation, "expected metric observation")
        reading.validate()
        with self._transaction() as now:
            entry, reason = self._find(run, correlation)
            if reason:
                return reason
            about = entry.run
            if any(s.ref == reading.observation_id for s in entry.seen):
                return "duplicate"
            if ((reading.environment_type, reading.environment_id, reading.resource)
                    != (about.environment_type, about.environment_id, about.resource)
                    or about.environment_type == "twin"):
                return "wrong-scope"
            if reading.source_ids:
                return "derived"
            if (reading.metric, reading.unit) not in {(e.metric, e.unit) for e in about.expect}:
                return "not-expected"
            if not about.at < reading.measured_at <= now or now >= reading.valid_until:
                return "stale"
            if reading.measured_at > about.until:
                return "late"
            receipt = entry.receipt
            if receipt and (reading.source_id == receipt.source
                            or reading.producer == receipt.producer):
                return "not-independent"
            if len(entry.seen) >= LIMIT:
                return "full"
            seen = Seen(reading.observation_id, reading.source_id, reading.producer,
                        reading.metric, reading.value, reading.measured_at, reading.valid_until)
            self._entries[run] = replace(entry, seen=(*entry.seen, seen))
            return "accepted"

    def _find(self, run, correlation):
        entry = self._entries.get(run)
        if entry is None:
            return None, "unknown-run"
        if entry.revoked:
            return None, "revoked"
        if entry.run.correlation != correlation:
            return None, "wrong-correlation"
        return entry, None

    def revoke(self, run):
        """Keep the entry as history, but never use it for a reference or lesson again."""
        with self._transaction():
            if run not in self._entries:
                return "unknown-run"
            self._entries[run] = replace(self._entries[run], revoked=True)
            return "accepted"

    def delete(self, *runs):
        """Delete these entries, or everything if none is named. Return how many went."""
        with self._transaction():
            gone = [k for k in (runs or tuple(self._entries)) if k in self._entries]
            for key in gone:
                del self._entries[key]
            if not runs:
                self._rulings, self._dropped = [], 0
            return len(gone)

    def entries(self):
        with self._transaction():
            return tuple(self._entries.values())

    def export(self):
        """Return everything as JSON text, with the state of each run."""
        with self._transaction():
            found = self._payload()
            for item, entry in zip(found["runs"], self._entries.values()):
                item["state"] = entry.state
            return json.dumps(dict(found, namespace=NAMESPACE), sort_keys=True)

    # Learning

    def lessons(self):
        """Count verified outcomes for each exact version. Unknown outcomes teach nothing."""
        with self._transaction():
            return self._lessons()

    def _lessons(self):
        counts, runs = {}, {}
        for entry in self._entries.values():
            if entry.revoked or entry.state == "unknown":
                continue
            for used in entry.run.used:
                counts.setdefault(used, Counter())[entry.state] += 1
                runs.setdefault(used, []).append((entry.run.run, entry.state))
        return tuple(Lesson(used, tuple(sorted(found.items())),
                            hashlib.sha256(json.dumps(sorted(runs[used])).encode()).hexdigest())
                     for used, found in counts.items())

    def rule(self, lesson, reviewer, ruling):
        """Record a person's ruling on exactly this lesson. It takes effect nowhere."""
        with self._transaction() as now:
            _require(lesson in self._lessons(), "the lesson has changed")
            found = Ruling(lesson.used, lesson.basis, reviewer, ruling, now)
            self._rulings = [*self._rulings, found][-LIMIT:]
            return found

    @property
    def rulings(self):
        with self._transaction():
            return tuple(self._rulings)


def references(journal, book, space, *, confidence=1.0):
    """Return a source for Exact: only recent, conclusive outcomes of goals that still stand."""

    def read():
        found = {}
        for entry in journal.entries():
            run = entry.run
            if (entry.revoked or entry.state not in ("satisfied", "failed")
                    or (run.environment_type, run.environment_id)
                    != (space.environment_type, space.environment_id)):
                continue
            try:
                view = book.inspect(run.goal)
            except KeyError:  # the journal can outlive the goals
                continue
            if view.goal.state != "active" or view.revision != run.revision:
                continue
            item = max(entry.decisive().values(), key=lambda s: s.measured_at)
            found[item.ref] = Reference(
                space.orchestrator, space.environment_type, space.environment_id, run.goal,
                run.resource, item.ref, run.run, "evidence", item.measured_at,
                min(item.valid_until, item.measured_at + MAX_AGE), confidence, item.source,
                False)
        newest = sorted(found.values(), key=lambda r: r.observed_at, reverse=True)
        return tuple(newest[:LIMIT])

    return read
