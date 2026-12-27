"""Advisory records for bounded local reservations. No dispatch, transport or permission."""

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from threading import Lock
from typing import Callable, Mapping

from ..goal_lifecycle.goals import Scope, Snapshot, _identifier, _positive, _timestamp

LIMIT = 32
_OPEN = ("proposed", "committed")
_SETTLED = ("verified", "no-delivery")
_UNSETTLED = ("unknown", "delivered", "partial")


@dataclass(frozen=True, slots=True)
class Claim:
    """One goal revision asks for units of a resource during [start, end)."""

    claim_id: str
    goal_id: str
    goal_revision: int
    owner: str
    app: str
    environment: str
    resource_id: str
    start: datetime
    end: datetime
    units: int
    policy_version: str
    correlation_id: str

    @property
    def scope(self) -> Scope:
        return self.environment, self.resource_id

    def validate(self):
        for value in (self.claim_id, self.goal_id, self.owner, self.app, *self.scope,
                      self.policy_version, self.correlation_id):
            _identifier(value)
        _positive(self.goal_revision)
        _positive(self.units)
        if _timestamp(self.start) >= _timestamp(self.end):
            raise ValueError("invalid window")


@dataclass(frozen=True, slots=True)
class Capacity:
    """Independent limit for one scope. None means the verifier does not know."""

    environment: str
    resource_id: str
    units: int | None
    exclusive: bool | None
    version: int
    source: str
    policy_version: str
    observed_at: datetime
    valid_until: datetime

    @property
    def scope(self) -> Scope:
        return self.environment, self.resource_id

    def validate(self):
        for value in (*self.scope, self.source, self.policy_version):
            _identifier(value)
        _positive(self.version)
        if self.units is not None and (type(self.units) is not int or self.units < 0):
            raise ValueError("invalid capacity")
        if self.exclusive is not None and type(self.exclusive) is not bool:
            raise ValueError("invalid exclusivity")
        if _timestamp(self.observed_at) >= _timestamp(self.valid_until):
            raise ValueError("invalid interval")


@dataclass(frozen=True, slots=True)
class Settlement:
    """Independent reading of one submission whose outcome is still open."""

    claim_id: str
    correlation_id: str
    source: str
    state: str
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class Commitment:
    """Planning state and submission outcome are separate facts."""

    claim: Claim
    priority: int
    revision: int = 1
    state: str = "proposed"
    reason: str | None = None
    outcome: str | None = None
    submitted_at: datetime | None = None
    evidence: Capacity | None = None

    @property
    def occupies(self) -> bool:
        return self.state == "committed" or self.outcome in ("unresolved", "verified")

    def overlaps(self, start, end) -> bool:
        # An unresolved effect has no known end.
        return self.claim.start < end and (self.outcome == "unresolved" or start < self.claim.end)


@dataclass(frozen=True, slots=True)
class Advice:
    verdict: str
    reason: str
    claim_id: str
    revision: int = 0
    conflicts: tuple[tuple[str, int], ...] = ()
    evidence: Capacity | None = None
    authorized: bool = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class _Frame:
    """One time sample and one reading of each goal per operation."""

    now: datetime
    goals: dict[str, Snapshot | None]


class CommitmentBook:
    """Trusted callers supply the actor, goals, app owners, clock and evidence."""

    def __init__(self, clock: Callable[[], datetime], goals, apps: Mapping[str, str],
                 verifier: str, *, enabled: bool = False):
        self._apps = dict(apps)
        for value in (verifier, *self._apps, *self._apps.values()):
            _identifier(value)
        if verifier in self._apps or verifier in self._apps.values():
            raise ValueError("verifier must be independent")
        if type(enabled) is not bool:
            raise ValueError("expected boolean")
        self._clock, self._goals, self._verifier = clock, goals, verifier
        self._enabled = enabled
        self._lock = Lock()
        self._last: datetime | None = None
        self._records: dict[str, Commitment] = {}
        self._capacity: dict[Scope, Capacity] = {}

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        """Start clean on every call. Open outcomes stay. No clock or goal is needed."""
        valid = type(enabled) is bool
        with self._lock:
            self._enabled = enabled if valid else False
            reason = "restarted" if self._enabled else "disabled"
            for key, record in self._records.items():
                if record.state in _OPEN:
                    self._change(key, state="closed", reason=reason)
            # Keep only the version, so that old evidence cannot be replayed.
            for scope, item in self._capacity.items():
                self._capacity[scope] = replace(item, units=None)
        if not valid:
            raise ValueError("expected boolean")

    def qualify(self, capacity: Capacity) -> None:
        """Accept a newer limit from the independent verifier."""
        if type(capacity) is not Capacity:
            raise ValueError("expected Capacity")
        capacity.validate()
        if capacity.source != self._verifier:
            raise PermissionError("wrong verifier")
        with self._lock:
            old = self._capacity.get(capacity.scope)
            if old is None and len(self._capacity) >= LIMIT:
                raise ValueError("too many scopes")
            if old and (capacity.version <= old.version
                        or capacity.observed_at < old.observed_at):
                raise ValueError("stale evidence")
            self._capacity[capacity.scope] = capacity

    def propose(self, actor: str, claim: Claim) -> Advice:
        """Record a request. It reserves nothing until it is committed."""
        if type(claim) is not Claim:
            raise ValueError("expected Claim")
        claim.validate()
        if actor != claim.owner or self._apps.get(claim.app) != actor:
            raise PermissionError("wrong owner or app")
        with self._transaction() as frame:
            if not self._enabled:
                return Advice("hold", "off", claim.claim_id)
            if any(claim.claim_id == r.claim.claim_id
                   or claim.correlation_id == r.claim.correlation_id
                   for r in self._records.values()):
                raise ValueError("expected a new identity")
            if len(self._records) >= LIMIT:
                return Advice("hold", "full", claim.claim_id)
            view = self._read(claim.goal_id)
            if view is None:
                return Advice("hold", "goal", claim.claim_id)
            if view.goal.owner != actor:
                raise PermissionError("wrong goal owner")
            if not self._supports(view, claim, frame.now):
                return Advice("refuse", "goal", claim.claim_id)
            if not frame.now < claim.end <= view.goal.expires_at:
                return Advice("refuse", "window", claim.claim_id)
            self._records[claim.claim_id] = Commitment(claim, view.goal.priority)
            frame.goals[claim.goal_id] = view
            return self._judge(claim.claim_id, frame)

    def commit(self, actor: str, claim_id: str, expected_revision: int,
               capacity_version: int) -> Advice:
        """Recheck everything and reserve in one step, or change nothing."""
        _positive(capacity_version)
        with self._transaction() as frame:
            record = self._owned(actor, claim_id, expected_revision)
            if record.state != "proposed" or record.outcome:
                raise ValueError("not a pending proposal")
            advice = self._judge(claim_id, frame)
            if advice.verdict != "recommend":
                return advice
            if advice.evidence.version != capacity_version:
                return replace(advice, verdict="hold", reason="evidence")
            record = self._change(claim_id, state="committed", evidence=advice.evidence)
            return replace(advice, revision=record.revision)

    def cancel(self, actor: str, claim_id: str, expected_revision: int,
               *, revoke: bool = False) -> Commitment:
        """End the plan. This does not undo or settle submitted work."""
        if type(revoke) is not bool:
            raise ValueError("expected boolean revoke")
        with self._transaction():
            record = self._owned(actor, claim_id, expected_revision)
            if record.state not in _OPEN:
                raise ValueError("already closed")
            return self._change(claim_id, state="closed",
                                reason="revoked" if revoke else "cancelled")

    def report_submitted(self, actor: str, claim_id: str, expected_revision: int) -> Commitment:
        """Note that work was sent elsewhere. Allowed in any state since it only adds a hold."""
        with self._transaction() as frame:
            record = self._owned(actor, claim_id, expected_revision)
            if record.outcome:
                raise ValueError("already submitted")
            return self._change(claim_id, outcome="unresolved", submitted_at=frame.now)

    def settle(self, item: Settlement) -> Commitment:
        """Apply independent evidence. Anything short of a settled state keeps the hold."""
        if type(item) is not Settlement or type(item.state) is not str:
            raise ValueError("expected Settlement")
        if item.state not in _SETTLED + _UNSETTLED:
            raise ValueError("unknown outcome")
        if item.source != self._verifier:
            raise PermissionError("wrong verifier")
        with self._transaction() as frame:
            record = self._records[item.claim_id]
            if record.outcome != "unresolved" or item.correlation_id != record.claim.correlation_id:
                raise ValueError("no matching open outcome")
            if not record.submitted_at < _timestamp(item.observed_at) <= frame.now:
                raise ValueError("evidence outside the submission interval")
            if item.state in _UNSETTLED:
                return record
            # One submission per claim. A verified effect still occupies its window.
            return self._change(item.claim_id, state="closed",
                                reason=record.reason or "settled", outcome=item.state)

    def review(self, claim_id: str) -> Advice:
        with self._transaction() as frame:
            return self._judge(claim_id, frame)

    def inspect(self, claim_id: str) -> Commitment:
        with self._transaction():
            return self._records[claim_id]

    def entries(self) -> tuple[Commitment, ...]:
        with self._transaction():
            return tuple(self._records.values())

    @contextmanager
    def _transaction(self):
        with self._lock:
            now = _timestamp(self._clock())
            if self._last is not None and now < self._last:
                raise ValueError("clock moved back")
            self._last = now
            yield self._refresh(now)

    def _refresh(self, now):
        frame = _Frame(now, {})
        for key, record in self._records.items():
            if record.state not in _OPEN:
                continue
            claim = record.claim
            if now >= claim.end:
                self._change(key, state="closed", reason="expired")
                continue
            if claim.goal_id not in frame.goals:
                frame.goals[claim.goal_id] = self._read(claim.goal_id)
            view = frame.goals[claim.goal_id]
            # An unreadable goal is not proof that its commitment has ended.
            if view is not None and not self._supports(view, claim, now):
                self._change(key, state="closed", reason="goal")
        return frame

    def _read(self, goal_id):
        try:
            view = self._goals.inspect(goal_id)
        except Exception:  # noqa: BLE001 - fail closed across the injected goal store
            return None
        return view if type(view) is Snapshot else None

    @staticmethod
    def _supports(view, claim, now):
        goal = view.goal
        return (view.terminal_reason is None and goal.state == "active"
                and view.revision == claim.goal_revision and goal.owner == claim.owner
                and goal.scope == claim.scope and goal.policy_version == claim.policy_version
                and goal.created_at <= now < goal.expires_at)

    def _owned(self, actor, claim_id, expected):
        _positive(expected)
        record = self._records[claim_id]
        if actor != record.claim.owner:
            raise PermissionError("wrong owner")
        if expected != record.revision:
            raise ValueError("revision conflict")
        return record

    def _change(self, key, **changes):
        record = self._records[key]
        self._records[key] = replace(record, revision=record.revision + 1, **changes)
        return self._records[key]

    def _evidence(self, claim, frame):
        """Current limit that this claim's goal and policy accept, or None."""
        item, view = self._capacity.get(claim.scope), frame.goals.get(claim.goal_id)
        if (item is None or view is None or item.units is None or item.exclusive is None
                or item.policy_version != claim.policy_version
                or not item.observed_at <= frame.now < item.valid_until
                or (frame.now - item.observed_at).total_seconds() >= view.goal.freshness_seconds):
            return None
        return item

    @staticmethod
    def _blockers(claim, holders, capacity, now):
        """Holders that leave too little room at some instant still ahead."""
        start = max(claim.start, now)
        near = [h for h in holders if h.overlaps(start, claim.end)]
        unresolved = [h for h in near if h.outcome == "unresolved"]
        if unresolved or capacity.exclusive:
            return unresolved or near
        found = {}
        # Demand only rises when a claim starts.
        for instant in {start, *(h.claim.start for h in near if h.claim.start > start)}:
            present = [h for h in near if h.claim.start <= instant < h.claim.end]
            if sum(h.claim.units for h in present) + claim.units > capacity.units:
                found.update((h.claim.claim_id, h) for h in present)
        return list(found.values())

    def _judge(self, key, frame):
        record = self._records[key]
        claim = record.claim
        evidence = self._evidence(claim, frame)

        def advice(verdict, reason, blockers=()):
            peers = tuple(sorted((b.claim.claim_id, b.revision) for b in blockers))
            return Advice(verdict, reason, key, record.revision, peers, evidence)

        if record.outcome == "unresolved":
            return advice("hold", "unresolved")
        if record.state not in _OPEN:
            return advice("refuse", record.reason)
        if frame.goals.get(claim.goal_id) is None:
            return advice("hold", "goal")
        if evidence is None:
            return advice("hold", "evidence")
        if claim.units > evidence.units:
            return advice("refuse", "capacity")

        peers = [r for k, r in self._records.items() if k != key and r.claim.scope == claim.scope]
        holders = [r for r in peers if r.occupies]
        blockers = self._blockers(claim, holders, evidence, frame.now)
        if blockers:
            unresolved = any(b.outcome == "unresolved" for b in blockers)
            return advice("hold", "unresolved" if unresolved else "commitment", blockers)
        if record.state == "proposed":
            ahead = holders + self._preferred(record, peers, holders, frame)
            blockers = self._blockers(claim, ahead, evidence, frame.now)
            if blockers:
                return advice("hold", "precedence", blockers)
        return advice("recommend", "compatible")

    def _preferred(self, record, peers, holders, frame):
        """Pending claims that go first and would fit, in a fixed order."""
        def order(item):
            return -item.priority, item.claim.goal_id, item.claim.claim_id

        chosen = []
        for peer in sorted(peers, key=order):
            if peer.state != "proposed" or peer.outcome or order(peer) > order(record):
                continue
            limit = self._evidence(peer.claim, frame)
            if (limit and peer.claim.units <= limit.units
                    and not self._blockers(peer.claim, holders + chosen, limit, frame.now)):
                chosen.append(peer)
        return chosen
