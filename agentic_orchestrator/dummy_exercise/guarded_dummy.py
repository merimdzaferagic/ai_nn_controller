"""One offline score change per fixture. Only the application sees planner input."""

from dataclasses import dataclass
from threading import Lock

from ..assurance.shadow_admission import Assessment, Grant, Intent, ShadowAdmission


@dataclass(frozen=True, slots=True)
class SyntheticApproval:
    """Owner-only scope for one operation in this fixture."""

    intent: Intent
    expires_at: int


@dataclass(frozen=True, slots=True)
class Result:
    status: str
    acknowledged: bool = False
    observed_score: int | None = None


class DummyFixture:
    """Trusted local owner. Synthetic time advances only through update()."""

    def __init__(self, mode: str = "off"):
        self._lock = Lock()
        self._mode = mode
        self._now = 0
        self._checks: Assessment | None = None
        self._approval: SyntheticApproval | None = None
        self._closed = False
        self._score = 7
        self.application = DummyApplication(self)

    @property
    def score(self) -> int:
        with self._lock:
            return self._score

    def approve(self, intent: Intent, *, expires_at: int) -> None:
        with self._lock:
            if self._closed or self._approval is not None:
                raise ValueError("one approval per fixture")
            self._approval = SyntheticApproval(intent, expires_at)

    def update(self, assessment: Assessment | None, *, now: int) -> None:
        with self._lock:
            if type(now) is not int or now < self._now:
                raise ValueError("expected monotonic synthetic time")
            self._now = now
            self._checks = assessment

    def revoke(self) -> None:
        with self._lock:
            self._closed = True

    def _readback(self) -> int | None:
        """Sample local state after the operation, independently of its receipt."""
        return self._score


class DummyApplication:
    """The entire planner interface. No command, endpoint or verifier parameters."""

    __slots__ = ("__owner",)

    def __init__(self, owner: DummyFixture):
        self.__owner = owner

    def raise_score(self, proposal: dict) -> Result:
        owner = self.__owner
        with owner._lock:
            mode = owner._mode
            if type(mode) is not str or mode not in ("observe", "shadow", "guarded"):
                return Result("off")
            if mode == "observe":
                return Result("observe")

            approval = owner._approval
            if owner._closed or approval is None or type(approval.expires_at) is not int:
                return Result("denied")
            if owner._now >= approval.expires_at:
                return Result("denied")

            # Reuse the independent p1 constraints, never a submitted verdict.
            checks = owner._checks
            grant = Grant("operator", approval.intent, approval.expires_at, revoked=False)
            review = ShadowAdmission(grant, checks, mode="shadow")
            if review.evaluate(proposal, now=owner._now).verdict != "admit":
                return Result("denied")
            if mode == "shadow":
                return Result("shadow")

            # Only the fixed 7 -> 8 transition is supported, even within p1.
            if checks is None or owner._score != 7 or checks.expected_score != 8:
                return Result("denied")
            owner._closed = True
            owner._score += 1
            try:
                observed = owner._readback()
            except OSError:
                observed = None
            if type(observed) is not int or observed != checks.expected_score:
                return Result("uncertain", acknowledged=True, observed_score=observed)
            return Result("verified", acknowledged=True, observed_score=observed)
