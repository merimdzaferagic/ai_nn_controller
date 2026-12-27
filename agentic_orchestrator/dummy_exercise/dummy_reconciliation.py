"""One offline request, with a retained journal and replaceable reader."""

from dataclasses import asdict, dataclass, replace
from threading import Lock

from ..assurance.shadow_admission import Assessment, Intent
from .guarded_dummy import DummyFixture


@dataclass(frozen=True, slots=True)
class Request:
    intent: Intent
    correlation_id: str
    request_id: str
    orchestrator: str
    client: str
    application: str
    observer: str

    def __post_init__(self):
        roles = (self.orchestrator, self.client, self.application, self.observer)
        for value in (*roles, self.correlation_id, self.request_id):
            if type(value) is not str or not value or value.strip() != value:
                raise ValueError("expected nonempty synthetic identifiers")
        if len(set(roles)) != len(roles):
            raise ValueError("expected distinct instances")
        if (type(self.intent) is not Intent or not self.intent.well_formed()
                or self.intent.environment != "synthetic"):
            raise ValueError("expected synthetic intent")


@dataclass(frozen=True, slots=True)
class Receipt:
    request: Request
    source: str
    at: int


@dataclass(frozen=True, slots=True)
class Observation:
    request: Request
    source: str
    at: int
    score: int


@dataclass(frozen=True, slots=True)
class Outcome:
    state: str
    receipt: Receipt | None = None
    observation: Observation | None = None
    timed_out: bool = False


class Episode:
    """Trusted owner retains this object and the single-use fixture across reads."""

    def __init__(self, owner: DummyFixture, request: Request):
        if type(owner) is not DummyFixture or type(request) is not Request:
            raise ValueError("expected the local dummy fixture and request")
        self._owner = owner
        self._request = request
        self._lock = Lock()
        self._sent_at: int | None = None
        self._now = 0
        self._issued: Receipt | None = None
        self._outcome = Outcome("idle")

    @property
    def request(self) -> Request:
        return self._request

    def submit(self, checks: Assessment | None, *, now: int,
               available: bool = False, drop: bool = False) -> Receipt | None:
        """Simulate a single client handoff. The reader may never get the ACK."""
        with self._lock:
            if self._outcome.state != "idle":
                return None
            self._owner.update(checks, now=now)
            # Mint a local request instance so pre-submission events cannot match.
            self._request = replace(self._request)
            self._outcome = Outcome("unknown")
            if self._owner.score != 7:
                raise ValueError("expected an unused fixture")
            self._sent_at = self._now = now
            if available is not True or type(drop) is not bool:
                self._owner.revoke()
                self._outcome = Outcome("no-delivery")
                return None
            if drop:
                self._owner.revoke()
                return None

            result = self._owner.application.raise_score(asdict(self.request.intent))
            if not result.acknowledged:
                self._owner.revoke()
                self._outcome = Outcome("no-delivery")
                return None
            # Never copy application readback or verdict into independent evidence.
            self._issued = Receipt(self.request, self.request.application, now)
            return self._issued


class Reader:
    """A session can disconnect without losing the episode or reopening submission."""

    def __init__(self, episode: Episode):
        self._episode = episode
        self._connected = True

    @property
    def outcome(self) -> Outcome:
        with self._episode._lock:
            return self._episode._outcome

    def disconnect(self) -> None:
        """Simulate a reply timeout. Keep any already measured result."""
        e = self._episode
        with e._lock:
            if self._connected and e._outcome.state == "unknown":
                e._outcome = replace(e._outcome, timed_out=True)
            self._connected = False

    def receive(self, receipt: Receipt) -> bool:
        e = self._episode
        with e._lock:
            previous = e._outcome
            # Only the actual ACK issued for this attempt can be delivered.
            if (not self._connected or receipt is None or receipt is not e._issued
                    or previous.receipt is not None):
                return False
            state = "delivered" if previous.observation is None else previous.state
            e._outcome = replace(previous, state=state, receipt=receipt)
            return True

    def observe(self, sample: Observation, *, now: int) -> bool:
        """Reconcile a separate meter input against current toy state."""
        e = self._episode
        with e._lock:
            previous = e._outcome
            if (not self._connected or e._sent_at is None or type(now) is not int
                    or now < e._now or previous.state in ("verified", "no-delivery")):
                return False
            e._now = now
            if (type(sample) is not Observation or sample.request is not e.request
                    or type(sample.source) is not str or sample.source != e.request.observer
                    or type(sample.at) is not int or not e._sent_at < sample.at <= now
                    or now >= sample.at + 5 or type(sample.score) is not int
                    or sample.score not in (7, 8)):
                return False
            if previous.observation and sample.at <= previous.observation.at:
                return False

            # Only this closed, initially-seven fixture has no other writers
            # or pending work. Silence alone cannot establish non-delivery.
            score = e._owner.score
            if sample.score == score == 8:
                state = "verified"
            elif sample.score == score == 7 and e._issued is None:
                state = "no-delivery"
            else:
                state = "partial"
            e._outcome = replace(previous, state=state, observation=sample)
            return True
