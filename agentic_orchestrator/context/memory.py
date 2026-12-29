"""Remembers which contexts there were, and which reviewed profiles were in use.

This is history. Every record is marked unavailable and expired before it is stored, so nothing
that is read back can pass for the current network, also not right after a restart. Measured
values are never part of it. Only a revoked profile has an effect: it stays revoked.
"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import json
import math
from threading import RLock
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import _number
from ..observation.metrics import _environment, _require, _tuple
from .contracts import RECORDS, Gap, Snapshot, _name, canonical, decode
from .refresh import _content
from .semantics import _DIGEST, Profile
from .storage import NAMESPACE, ContextStore, MemoryStore

SCHEMA = 1
MAX_REVISIONS = 64
MAX_PROFILES = 256
MAX_KEEP = 366 * 86400
MAX_STORED = 16 << 20
SEEN = 300    # seconds between two notes that nothing has changed
CHANGES = "added", "changed", "removed"


def _times(*values):
    _require(all(_number(v) and v >= 0 for v in values if v is not None), "invalid time")


def _digest(value):
    _require(type(value) is str and _DIGEST.fullmatch(value), "invalid digest")


def _aged(found):
    """Return a snapshot in which nothing is current at any later time."""
    def age(row):
        return row if type(row) is Gap else replace(
            row, claim=replace(row.claim, availability="unavailable"))
    return replace(found, valid_until=math.nextafter(found.created_at, math.inf),
                   **{name: tuple(map(age, getattr(found, name))) for name in RECORDS})


@dataclass(frozen=True, slots=True)
class Revision:
    """What was known from first_seen to last_seen. digest is that of the original context.

    changes compares it with the revision before. out_of_reach names what was only last known.
    """

    digest: str
    first_seen: float
    last_seen: float
    changes: tuple[tuple[str, int], ...]
    out_of_reach: tuple[str, ...]
    snapshot: Snapshot

    def __post_init__(self):
        _digest(self.digest)
        _times(self.first_seen, self.last_seen)
        _require(self.first_seen <= self.last_seen, "invalid period")
        _require(all(kind in CHANGES and type(count) is int and count > 0
                     for kind, count in self.changes), "invalid changes")
        for reference in self.out_of_reach:
            _identifier(reference)
        _require(type(self.snapshot) is Snapshot and _aged(self.snapshot) == self.snapshot,
                 "a stored context cannot be current")


@dataclass(frozen=True, slots=True)
class Reviewed:
    """An exact profile that was configured here. The digest identifies its content."""

    name: str
    revision: str
    controller: str
    digest: str
    approved_at: float
    withdrawn_at: float | None = None    # no longer configured
    revoked_at: float | None = None      # must not be used again

    def __post_init__(self):
        _identifier(self.name)
        _identifier(self.controller)
        _name(self.revision)
        _digest(self.digest)
        _times(self.approved_at, self.withdrawn_at, self.revoked_at)


def _plain(value):
    return json.loads(json.dumps(value, allow_nan=False))


class ContextMemory:
    """Bounded history of one environment. Every change is stored before it is returned."""

    def __init__(self, environment, store=None, *, clock=time.time, revisions=16, keep=30 * 86400):
        _environment(*environment)
        _require(type(revisions) is int and 1 <= revisions <= MAX_REVISIONS, "invalid number of revisions")
        _require(_number(keep) and 0 < keep <= MAX_KEEP, "invalid retention")
        self._store = MemoryStore() if store is None else store
        _require(isinstance(self._store, ContextStore), "invalid store")
        self._environment, self._clock = tuple(environment), clock
        self._limit, self._keep, self._lock = revisions, keep, RLock()
        self._revisions, self._profiles, self._dropped = [], {}, 0
        self._refused = set()    # revoked here, even if that could not be stored
        self._status = {}
        with self._transaction():
            pass    # refuse an unusable store before anything relies on it

    # Storage

    @contextmanager
    def _transaction(self):
        """Work on what the store has now. If anything fails, this object stays as it was."""
        with self._lock:
            before = self._revisions, self._profiles, self._dropped
            try:
                with self._changes() as now:
                    yield now
            except BaseException:
                self._revisions, self._profiles, self._dropped = before
                raise
            last = self._revisions[-1] if self._revisions else None
            self._status = {"revisions": len(self._revisions), "dropped": self._dropped,
                            "digest": last and last.digest, "last_seen": last and last.last_seen}

    @contextmanager
    def _changes(self):
        with self._store.transaction():
            rows = self._store.read(NAMESPACE)
            try:
                self._restore(*rows)
            except (AttributeError, KeyError, TypeError, RecursionError, OverflowError) as exc:
                raise ValueError("invalid context history") from exc
            now = self._clock()
            _times(now)
            _require(all(r.last_seen <= now for r in self._revisions)
                     and all(p.approved_at <= now for p in self._profiles.values()), "invalid clock")
            yield now
            kept = [r for r in self._revisions if now - r.last_seen < self._keep][-self._limit:]
            self._dropped += len(self._revisions) - len(kept)
            self._revisions = kept
            current = self._payload()
            while len(self._revisions) > 1 and len(canonical(current)) > MAX_STORED:
                self._dropped += 1
                del self._revisions[0]
                current = self._payload()
            if rows != [current]:
                self._store.write(NAMESPACE, current)

    def _restore(self, payload=None):
        revisions, profiles, dropped = [], {}, 0
        if payload is not None:
            _require(type(payload["schema"]) is int and payload["schema"] == SCHEMA,
                     "unsupported version")
            _require(payload["environment"] == list(self._environment), "another environment")
            _require(len(payload["revisions"]) <= MAX_REVISIONS
                     and len(payload["profiles"]) <= MAX_PROFILES, "too much history")
            revisions = [Revision(**item | {
                "changes": tuple(map(tuple, item["changes"])), "out_of_reach": tuple(item["out_of_reach"]),
                "snapshot": decode(canonical(item["snapshot"]))}) for item in payload["revisions"]]
            profiles = {item["digest"]: Reviewed(**item) for item in payload["profiles"]}
            dropped = payload["dropped"]
            _require(type(dropped) is int and dropped >= 0, "invalid count")
        self._revisions, self._profiles, self._dropped = revisions, profiles, dropped
        _require(payload is None or payload == self._payload(), "invalid context history")

    def _payload(self):
        return _plain({"schema": SCHEMA, "environment": self._environment,
                       "revisions": [asdict(r) for r in self._revisions],
                       "profiles": [asdict(p) for p in self._profiles.values()],
                       "dropped": self._dropped})

    # Revisions

    def record(self, found):
        """Remember a context. Return "same" if its content is that of the latest revision."""
        _require(type(found) is Snapshot and all(
            (c.environment_type, c.environment_id) == self._environment for c in found.controllers),
            "another environment")
        with self._lock:
            digest = found.digest
            last = self._revisions[-1] if self._revisions else None
            if last and last.digest == digest and 0 <= self._clock() - last.last_seen < SEEN:
                return "same"
            with self._transaction() as now:
                last = self._revisions[-1] if self._revisions else None
                if last and last.digest == digest:
                    self._revisions[-1] = replace(last, last_seen=now)
                    return "same"
                away = tuple(row.ref for row in found.records()
                             if type(row) is not Gap and row.claim.availability != "available")
                self._revisions.append(Revision(digest, now, now, _compare(last, found), away, _aged(found)))
                return "new"

    def revisions(self):
        """Return the history, oldest first."""
        with self._transaction():
            pass
        return tuple(self._revisions)

    # Reviewed profiles

    def approve(self, profiles):
        """Note which profiles are configured now. Those that were before are withdrawn."""
        profiles = {p.digest: p for p in _tuple(tuple(profiles), Profile, MAX_PROFILES)}
        with self._transaction() as now:
            for digest, profile in profiles.items():
                known = self._profiles.get(digest)
                if known is None:
                    self._profiles[digest] = Reviewed(profile.name, profile.revision,
                                                      profile.controller, digest, now)
                elif known.withdrawn_at is not None:
                    self._profiles[digest] = replace(known, withdrawn_at=None)
            for digest, known in self._profiles.items():
                if digest not in profiles and known.withdrawn_at is None:
                    self._profiles[digest] = replace(known, withdrawn_at=now)
            for digest in [d for d, p in self._profiles.items() if p.withdrawn_at is not None
                           and p.revoked_at is None][:max(0, len(self._profiles) - MAX_PROFILES)]:
                del self._profiles[digest]
            _require(len(self._profiles) <= MAX_PROFILES, "too many profiles")

    def revoke(self, digest):
        """Never use this exact profile again, also not after a restart.

        If storing that fails, it raises and holds only until this process ends.
        """
        if digest in self._profiles:
            self._refused.add(digest)
        with self._transaction() as now:
            known = self._profiles.get(digest)
            if known is None:
                return "unknown-profile"
            if known.revoked_at is not None:
                return "duplicate"
            self._profiles[digest] = replace(known, revoked_at=now)
            return "accepted"

    @property
    def revoked(self):
        stored = {d for d, p in tuple(self._profiles.items()) if p.revoked_at is not None}
        return frozenset(stored | self._refused)

    def profiles(self):
        with self._transaction():
            pass
        return tuple(self._profiles.values())

    # Everything

    def status(self):
        """Describe what is stored, without reading the store again."""
        return dict(self._status)

    def export(self):
        with self._transaction():
            pass
        return canonical(self._payload())

    def delete(self):
        """Delete all revisions and return their number. Profiles stay, so none is un-revoked."""
        with self._transaction():
            count = len(self._revisions)
            self._revisions, self._dropped = [], 0
            return count


def _compare(last, found):
    """Count the differences to the revision before. The first one has none."""
    if last is None:
        return ()
    old, new = ({row.ref: "" if type(row) is Gap else _content(row) for row in s.records()}
                for s in (last.snapshot, found))
    counts = (len(new.keys() - old.keys()), sum(old[k] != new[k] for k in old.keys() & new.keys()),
              len(old.keys() - new.keys()))
    return tuple((kind, count) for kind, count in zip(CHANGES, counts) if count)
