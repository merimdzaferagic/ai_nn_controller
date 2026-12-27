"""One local, synthetic review. No transport, persistence or execution."""

import asyncio
from dataclasses import dataclass, fields, replace
from typing import Protocol

from ..goal_lifecycle.goals import Scope, _identifier
from ..observation.evidence import MAX_AGE, _number
from ..reasoning.scheduler import Request, Scheduler
from ..retrieval.memory import Namespace


@dataclass(frozen=True, slots=True)
class Message:
    session: object
    message_id: str
    sequence: int
    sender: str
    target: str
    role: str
    goal: str
    revision: int
    environment: str
    resource: str
    claim: str
    correlation: str
    source: str
    provenance: str
    issued: float
    expires: float
    remaining: int
    hops: int
    intent: str


class Planner(Protocol):
    capabilities: tuple[str, ...]

    async def plan(self, request: Request, prior: Message | None) -> str: ...


@dataclass(frozen=True, slots=True, eq=False)
class Peer:
    """Trusted local binding. Only the fixture owner holds this handle."""

    name: str
    target: str
    scope: Scope
    planner: Planner
    goal: str
    sensor: str
    budget: int = 1


class Exchange:
    """Single event loop, one outstanding delivery and at most two scheduler calls."""

    authorized = False

    def __init__(self, goals, ledger, book, clock, claim, source, peers, *,
                 enabled=False, budget=2, timeout=1):
        if (type(enabled) is not bool or type(peers) is not tuple or len(peers) not in (1, 2)
                or type(budget) is not int or not 0 <= budget <= 2
                or not _number(timeout) or not 0 < timeout <= MAX_AGE):
            raise ValueError("invalid review bounds")
        _identifier(claim)
        _identifier(source)
        self._goals, self._ledger, self._book, self._clock = goals, ledger, book, clock
        self._peers, self._budget, self._timeout = peers, budget, timeout
        self._session = object()
        self._pending = None
        self._busy = False
        self._journal: tuple[Message, ...] = ()
        self._spent = 0
        self._reason = "off"
        if enabled:
            self._reason = "waiting"
            try:
                self._last = clock()
                self._record = book.inspect(claim)
                self._sample = ledger.current(source).evidence
                self._view = goals.inspect(self._record.claim.goal_id)
                goal = self._view.goal
                self._end = min(self._last + timeout, self._sample.valid_until,
                                self._sample.observed_at + goal.freshness_seconds,
                                goal.expires_at.timestamp(), self._record.claim.end.timestamp())
                self._check()
            except Exception:
                self._stop("unavailable")

    @property
    def reason(self):
        return self._reason

    @property
    def journal(self):
        return self._journal

    @property
    def spent(self):
        return self._spent

    def _stop(self, reason):
        self._pending = None
        self._reason = reason

    def disable(self):
        self._stop("off")

    def disconnect(self, peer):
        if any(peer is p for p in self._peers):
            self._stop("disconnected")

    def _check(self):
        """Recheck both participants and independent records around every handoff."""
        if self.reason != "waiting":
            return False
        claim = self._record.claim
        goal = self._view.goal
        try:
            now = self._clock()
            if not _number(now) or not self._last <= now < self._end:
                self._stop("timeout")
            elif len(self._peers) > min(self._budget, goal.budget):
                self._stop("budget")
            elif not all(self._qualified(i, p) for i, p in enumerate(self._peers)):
                self._stop("ineligible")
            elif (self._record.state != "proposed" or not self._book.enabled
                  or self._book.inspect(claim.claim_id) != self._record
                  or self._goals.inspect(claim.goal_id) != self._view
                  or self._view.revision != claim.goal_revision
                  or self._view.preferred_id != claim.goal_id
                  or goal.scope != claim.scope
                  or self._ledger.current(self._sample.source_ref).evidence != self._sample):
                self._stop("stale")
            else:
                advice = self._book.review(claim.claim_id)
                if advice.verdict != "recommend":
                    self._stop(advice.reason)
                self._last = now
        except Exception:
            self._stop("unavailable")
        return self.reason == "waiting"

    def _qualified(self, index, peer):
        _identifier(peer.name)
        _identifier(peer.target)
        other = self._peers[1 - index] if len(self._peers) == 2 else None
        return (peer.name != "desk" and peer.target != peer.name
                and peer.target == (other.name if other else "desk")
                and (other is None or peer.planner is not other.planner)
                and peer.goal == self._record.claim.goal_id
                and peer.sensor == self._sample.source_id
                and peer.scope == self._record.claim.scope
                and type(peer.budget) is int and peer.budget == 1
                and peer.planner.capabilities == ("review",))

    async def step(self) -> Message | None:
        """Charge once before calling a planner. Never retry a missing reply."""
        if self._busy or not self._check() or self._pending is not None:
            return None
        self._busy = True
        index = self._spent
        peer = self._peers[index]
        prior = self._journal[0] if index else None
        claim = self._record.claim
        sample = self._sample

        async def ask(request):
            return await peer.planner.plan(request, replace(prior) if prior else None)

        try:
            space = Namespace(peer.name, "synthetic", claim.environment)
            scheduler = Scheduler(self._goals, self._ledger, space, self._clock,
                                  adapter=ask, capacity=1, tokens=2,
                                  timeout=min(self._timeout, self._end - self._last))
            if scheduler.offer(claim.goal_id, sample.source_ref) != "queued":
                self._stop("stale")
                return None
            self._spent += 1
            result = await scheduler.step()
            if not self._check():
                return None
            if result.reason != "proposed":
                self._stop(result.reason)
                return None
            self._pending = Message(
                self._session, f"reply-{self._spent}", self._spent, peer.name, peer.target,
                "reviewer" if index else "planner", claim.goal_id, claim.goal_revision,
                *claim.scope, claim.claim_id, claim.correlation_id, sample.source_ref,
                sample.provenance, self._last, self._end, self._budget - self._spent,
                1, result.intent,
            )
            return replace(self._pending)
        except asyncio.CancelledError:
            self._stop("cancelled")
            raise
        except Exception:
            self._stop("unavailable")
        finally:
            self._busy = False

    def receive(self, peer, message):
        """Check the trusted origin separately. Receipt only records a proposal."""
        if not self._check():
            return False
        expected = self._pending
        if (expected is None or peer is not self._peers[len(self._journal)]
                or type(message) is not Message or message.session is not self._session
                or any(type(getattr(message, f.name, None)) is not type(getattr(expected, f.name))
                       for f in fields(Message))
                or message != expected):
            self._stop("invalid")
            return False
        self._pending = None
        self._journal += (expected,)
        if len(self._journal) == len(self._peers):
            self._stop(message.intent if self._journal[0].intent == message.intent else "conflict")
        return True
