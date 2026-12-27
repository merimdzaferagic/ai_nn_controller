"""Owner-side stop, re-enable and fallback rules for the offline dummy exercise."""

from dataclasses import dataclass, field
from threading import Lock

from ..assurance.shadow_admission import Assessment
from .dummy_reconciliation import Episode, Outcome, Reader, Receipt, Request
from .guarded_dummy import DummyFixture


MODES = ("off", "observe", "shadow", "guarded")
CAPACITY = 32


@dataclass(frozen=True, slots=True)
class Withdrawal:
    """Why authority ended. This never describes the effect of submitted work."""

    reason: str
    at: int
    submitted: bool


@dataclass(frozen=True, slots=True)
class Entry:
    request: Request
    generation: int
    mode: str
    withdrawal: Withdrawal | None
    outcome: Outcome


@dataclass(frozen=True, slots=True)
class Attempt:
    status: str
    receipt: Receipt | None = None


@dataclass(frozen=True, slots=True)
class KnownGood:
    """Separately owned synthetic candidate, checked by the independent observer."""

    owner: str
    source: str
    environment: str
    target: str
    score: int
    at: int
    feasible: bool
    healthy: bool


@dataclass(frozen=True, slots=True)
class Fallback:
    action: str
    reason: str
    candidate: KnownGood | None = None
    authorized: bool = field(default=False, init=False)


class _Exercise:
    """One request, one fixture and one episode. Never reopened or reused."""

    def __init__(self, request: Request, mode: str, generation: int, now: int):
        self.fixture = DummyFixture(mode)
        self.fixture.update(None, now=now)
        self.episode = Episode(self.fixture, request)
        self.mode = mode
        self.generation = generation
        self.expires_at: int | None = None
        self.withdrawal: Withdrawal | None = None
        self.started = False
        self.busy = False

    @property
    def outcome(self) -> Outcome:
        return Reader(self.episode).outcome

    @property
    def unresolved(self) -> bool:
        # Check busy first. A running submission holds the episode lock.
        return self.busy or self.outcome.state in ("unknown", "delivered", "partial")

    def withdraw(self, reason: str, now: int) -> None:
        # The fixture lock orders this against the only toy mutation.
        self.fixture.revoke()
        if self.withdrawal is None:
            self.withdrawal = Withdrawal(reason, now, self.started)


class Lifecycle:
    """Trusted local owner. Holds the mode, clock, pending work and journal."""

    def __init__(self, mode: str = "off", *, now: int = 0,
                 fallback_owner: str | None = None):
        if type(mode) is not str or mode not in MODES:
            raise ValueError("unknown mode")
        if type(now) is not int or now < 0:
            raise ValueError("expected synthetic time")
        # Never held while a submission runs, so a stop can always overtake it.
        self._lock = Lock()
        self._mode = mode
        self._now = now
        self._generation = 1
        self._fallback_owner = fallback_owner
        self._exercises: dict[str, _Exercise] = {}

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @property
    def now(self) -> int:
        with self._lock:
            return self._now

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def set_mode(self, mode: str) -> None:
        """Start a generation without authority. An unknown mode means off."""
        valid = type(mode) is str and mode in MODES
        with self._lock:
            self._mode = mode if valid else "off"
            self._generation += 1
            reason = "disabled" if self._mode == "off" else "mode-change"
            for exercise in self._exercises.values():
                if not exercise.started or exercise.unresolved:
                    exercise.withdraw(reason, self._now)
        if not valid:
            raise ValueError("unknown mode")

    def advance(self, now: int) -> None:
        """Move the clock. Expire approvals and discard evidence in use."""
        with self._lock:
            if type(now) is not int or now < self._now:
                raise ValueError("expected monotonic synthetic time")
            if now == self._now:
                return
            self._now = now
            for exercise in self._exercises.values():
                if exercise.started and not exercise.busy:
                    continue
                exercise.fixture.update(None, now=now)
                if exercise.expires_at is not None and now >= exercise.expires_at:
                    exercise.withdraw("expired", now)

    def queue(self, request: Request) -> bool:
        """Record a proposal without approving it."""
        with self._lock:
            if self._mode == "off":
                return False
            if type(request) is not Request:
                raise ValueError("expected a synthetic request")
            if len(self._exercises) >= CAPACITY:
                raise ValueError("journal full")
            if (request.request_id in self._exercises
                    or any(e.episode.request.correlation_id == request.correlation_id
                           for e in self._exercises.values())):
                raise ValueError("expected a new identity")
            self._exercises[request.request_id] = _Exercise(
                request, self._mode, self._generation, self._now)
            return True

    def approve(self, request_id: str, *, expires_at: int) -> bool:
        """Independent owner approval for one pending request in this generation."""
        with self._lock:
            exercise = self._exercises[request_id]
            if (exercise.withdrawal or exercise.started or exercise.expires_at is not None
                    or type(expires_at) is not int or expires_at <= self._now):
                return False
            exercise.fixture.approve(exercise.episode.request.intent, expires_at=expires_at)
            exercise.expires_at = expires_at
            return True

    def cancel(self, request_id: str, *, revoke: bool = False) -> Withdrawal | None:
        """End authority. Settled work has none left and keeps its record."""
        with self._lock:
            exercise = self._exercises[request_id]
            if not exercise.started or exercise.unresolved:
                exercise.withdraw("revoked" if revoke else "cancelled", self._now)
            return exercise.withdrawal

    def submit(self, request_id: str, checks: Assessment | None, *,
               drop: bool = False) -> Attempt:
        """Try one pending request once. The fixture rechecks authority at commit."""
        with self._lock:
            exercise = self._exercises[request_id]
            if exercise.withdrawal:
                return Attempt("withdrawn")
            if exercise.started:
                return Attempt("replay")
            if any(other.unresolved for other in self._exercises.values()):
                return Attempt("held")
            exercise.started = exercise.busy = True
            now = self._now
        receipt = None
        try:
            receipt = exercise.episode.submit(checks, now=now, available=True, drop=drop)
        except ValueError:
            # The clock moved after the check above. Nothing reached the application.
            pass
        finally:
            exercise.fixture.revoke()  # one attempt, even after an unexpected error
            with self._lock:
                exercise.busy = False
                if exercise.outcome.state == "idle":
                    exercise.withdraw("stale", self._now)
        state = exercise.outcome.state
        return Attempt("withdrawn" if state == "idle" else state, receipt)

    def reader(self, request_id: str) -> Reader:
        """Reconciliation stays available in every mode and permits no action."""
        with self._lock:
            return Reader(self._exercises[request_id].episode)

    def score(self, request_id: str) -> int:
        """Meter input for the owner. It is never copied into an outcome here."""
        with self._lock:
            fixture = self._exercises[request_id].fixture
        return fixture.score

    def inspect(self, request_id: str) -> Entry:
        with self._lock:
            exercise = self._exercises[request_id]
            withdrawal = exercise.withdrawal
        return Entry(exercise.episode.request, exercise.generation, exercise.mode,
                     withdrawal, exercise.outcome)

    def fallback(self, request_id: str, candidate: KnownGood | None) -> Fallback:
        """Advise only. A missing record or open outcome needs a person."""
        with self._lock:
            exercise = self._exercises.get(request_id)
            if exercise is None:
                return Fallback("escalate", "no-record")
            if exercise.unresolved:
                return Fallback("escalate", "unresolved")
            if self._mode == "off":
                return Fallback("hold", "off")
            reason = self._reject(exercise.episode.request, candidate)
            seen = exercise.outcome.observation
            if reason is None and seen is not None and candidate.at < seen.at:
                reason = "evidence"  # predates the reconciled effect
            if reason:
                return Fallback("hold", reason)
            return Fallback("recommend", "known-good", candidate)

    def _reject(self, request: Request, candidate: KnownGood | None) -> str | None:
        if type(candidate) is not KnownGood:
            return "unavailable"
        owner = self._fallback_owner
        roles = (request.orchestrator, request.client, request.application, request.observer)
        if (type(owner) is not str or not owner.strip() or owner in roles
                or candidate.owner != owner):
            return "ownership"
        if candidate.source != request.observer:
            return "source"
        if (candidate.environment, candidate.target) != (
                request.intent.environment, request.intent.target):
            return "scope"
        if (type(candidate.at) is not int
                or not 0 <= candidate.at <= self._now < candidate.at + 5):
            return "evidence"
        if candidate.healthy is not True or candidate.feasible is not True:
            return "degraded"
        if type(candidate.score) is not int or candidate.score not in (7, 8):
            return "unsupported"
        return None
