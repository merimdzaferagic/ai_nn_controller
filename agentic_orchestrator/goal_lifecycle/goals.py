"""Process-local advisory goals. No controller, transport or permission checks for tools."""

import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from threading import Lock
from typing import Callable, Mapping

Scope = tuple[str, str]
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def _identifier(value):
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError("invalid identifier")


def _timestamp(value):
    if type(value) is not datetime or type(value.tzinfo) is not timezone:
        raise ValueError("expected datetime with fixed UTC offset")
    return value


def _positive(value):
    if type(value) is not int or value <= 0:
        raise ValueError("expected positive integer")


@dataclass(frozen=True, slots=True)
class Proposal:
    record_id: str
    owner: str
    source: str
    environment: str
    resource_id: str
    objective: str
    constraints: tuple[str, ...]
    priority: int
    budget: int
    freshness_seconds: int
    created_at: datetime
    expires_at: datetime
    policy_version: str
    correlation_id: str
    lineage_id: str
    state: str

    @property
    def scope(self) -> Scope:
        return self.environment, self.resource_id

    def validate(self):
        for value in (self.record_id, self.owner, self.source, *self.scope,
                      self.policy_version, self.correlation_id, self.lineage_id):
            _identifier(value)
        if type(self.constraints) is not tuple or any(
            type(s) is not str or not s.strip() for s in (self.objective, *self.constraints)
        ):
            raise ValueError("invalid objective or constraints")
        if type(self.priority) is not int or not 0 <= self.priority <= 100:
            raise ValueError("priority must be an integer from 0 to 100")
        _positive(self.budget)
        _positive(self.freshness_seconds)
        if _timestamp(self.created_at) >= _timestamp(self.expires_at):
            raise ValueError("invalid interval")
        if type(self.state) is not str or self.state not in ("draft", "active"):
            raise ValueError("use cancel to withdraw")
        if self.source == "generated" and self.state != "draft":
            raise PermissionError("suggestions stay draft")


@dataclass(frozen=True, slots=True)
class Snapshot:
    goal: Proposal
    revision: int
    terminal_reason: str | None = None
    conflicts: tuple[str, ...] = ()
    preferred_id: str | None = None

    def advisory(self) -> dict:
        """Return a detached v1 Goal payload, excluding all local metadata."""
        data = asdict(self.goal)
        for key in ("owner", "budget", "freshness_seconds"):
            del data[key]
        return dict(data, schema_version="1.0")


class GoalBook:
    """Trusted callers supply actor identity separately from untrusted proposals."""

    def __init__(self, clock: Callable[[], datetime],
                 assignments: Mapping[str, tuple[str, set[Scope]]]):
        self._clock = clock
        self._assignments = {}
        for actor, (source, scopes) in assignments.items():
            _identifier(actor)
            if source not in ("operator", "generated"):
                raise ValueError("unknown source")
            self._assignments[actor] = source, frozenset(scopes)
        self._lock = Lock()
        self._records: dict[str, Snapshot] = {}
        self._retries: dict[str, tuple] = {}

    def _refresh(self):
        # One time sample per operation, including all overlapping goals.
        now = _timestamp(self._clock())
        for key, record in self._records.items():
            if not record.terminal_reason and now >= record.goal.expires_at:
                self._records[key] = self._withdraw(record, "expired")
        return now

    @staticmethod
    def _withdraw(record, reason):
        return Snapshot(replace(record.goal, state="withdrawn"), record.revision + 1, reason)

    def _view(self, key, now):
        record = self._records[key]
        if record.terminal_reason or now < record.goal.created_at:
            return record
        peers = sorted(
            (r.goal for r in self._records.values()
             if not r.terminal_reason and r.goal.scope == record.goal.scope
             and r.goal.created_at <= now),
            key=lambda g: (g.source != "operator", g.state != "active", -g.priority, g.record_id),
        )
        return replace(record,
                       conflicts=tuple(g.record_id for g in peers if g.record_id != key),
                       preferred_id=peers[0].record_id if peers[0].state == "active" else None)

    @contextmanager
    def _transaction(self):
        with self._lock:
            yield self._refresh()

    def inspect(self, record_id: str) -> Snapshot:
        _identifier(record_id)
        with self._transaction() as now:
            return self._view(record_id, now)

    def snapshots(self) -> tuple[Snapshot, ...]:
        with self._transaction() as now:
            return tuple(self._view(key, now) for key in self._records)

    def changes(self) -> int:
        """Count the accepted requests kept in the history."""
        with self._transaction():
            return len(self._retries)

    def accepted(self, retry_ids) -> dict:
        """Return the goal, or None for a withdrawal, of each of these accepted requests."""
        with self._transaction():
            return {retry: self._retries[retry][4] for retry in retry_ids
                    if retry in self._retries}

    def expire(self, record_id: str) -> Snapshot:
        result = self.inspect(record_id)
        if result.terminal_reason != "expired":
            raise ValueError("goal has not expired")
        return result

    def create(self, actor: str, goal: Proposal, retry_id: str) -> Snapshot:
        return self._write(actor, goal.record_id, retry_id, "create", None, goal)

    def update(self, actor: str, goal: Proposal, expected_revision: int, retry_id: str) -> Snapshot:
        return self._write(actor, goal.record_id, retry_id, "update", expected_revision, goal)

    def cancel(self, actor: str, record_id: str, expected_revision: int,
               retry_id: str, *, revoke: bool = False) -> Snapshot:
        if type(revoke) is not bool:
            raise ValueError("expected boolean revoke")
        return self._write(actor, record_id, retry_id, "revoked" if revoke else "cancelled",
                           expected_revision, None)

    def _write(self, actor, key, retry, operation, expected, goal):
        for value in (actor, key, retry):
            _identifier(value)
        if operation != "create":
            _positive(expected)
        if goal is not None:
            if type(goal) is not Proposal:
                raise ValueError("expected Proposal")
            goal.validate()
        request = (actor, key, operation, expected, goal)
        with self._transaction() as now:
            if retry in self._retries:
                if self._retries[retry] != request:
                    raise ValueError("retry ID conflict")
                return self._view(key, now)

            if goal is not None:
                source, scopes = self._assignments.get(actor, (None, ()))
                if actor != goal.owner or source != goal.source or goal.scope not in scopes:
                    raise PermissionError("unassigned owner, source or scope")
                if not goal.created_at <= now < goal.expires_at:
                    raise ValueError("outside validity interval")

            self._apply(retry, request)
            return self._view(key, now)

    def _apply(self, retry, request):
        """Reduce an accepted request locally. Never dispatch work here."""
        actor, key, operation, expected, goal = request
        if operation == "create":
            if key in self._records:
                raise ValueError("duplicate goal")
            result = Snapshot(goal, 1)
        else:
            current = self._records[key]
            previous = current.goal
            if actor != previous.owner:
                raise PermissionError("wrong owner")
            if expected != current.revision:
                raise ValueError("revision conflict")
            if current.terminal_reason:
                raise ValueError("terminal goal")
            if operation == "update":
                if (goal.scope != previous.scope or goal.created_at != previous.created_at
                        or goal.policy_version != previous.policy_version
                        or goal.lineage_id != previous.lineage_id):
                    raise ValueError("immutable goal metadata")
                if previous.state == "active" and goal.state != "active":
                    raise ValueError("cannot return to draft")
                result = Snapshot(goal, expected + 1)
            else:
                result = self._withdraw(current, operation)
        self._records[key] = result
        self._retries[retry] = request
