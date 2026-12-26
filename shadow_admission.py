"""Offline Amp1 shadow review. No controller, planner, transport or execution API."""

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Intent:
    schema: int
    goal: str
    environment: str
    target: str
    action: str
    policy: str

    def well_formed(self) -> bool:
        return (type(self.schema) is int and self.schema == 1
                and all(type(value) is str and value.strip()
                        for value in (self.goal, self.environment, self.target,
                                      self.action, self.policy)))


@dataclass(frozen=True, slots=True)
class Grant:
    issuer: str
    intent: Intent
    expires_at: int
    revoked: bool


@dataclass(frozen=True, slots=True)
class Assessment:
    """Independent synthetic verifier snapshot for exactly one proposed intent."""

    schema: int
    intent: Intent
    path: str
    goal_active: bool
    goal_expires_at: int
    source: str
    observed_at: int
    expected_score: int
    fallback: str
    valid: bool
    safe: bool
    conflict: bool


@dataclass(frozen=True, slots=True)
class Decision:
    verdict: str
    reason: str
    authorized: bool = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class ShadowAdmission:
    """Fixture owner supplies grant, assessment, mode and clock. Planner supplies only a dict."""

    grant: Grant | None = None
    assessment: Assessment | None = None
    mode: str = "off"

    def evaluate(self, proposal: dict, *, now: int) -> Decision:
        if self.mode == "off":
            return Decision("abstain", "off")
        if self.mode != "shadow":
            return Decision("deny", "mode")
        if type(now) is not int or now < 0:
            return Decision("abstain", "clock")
        if type(proposal) is not dict or any(type(k) is not str for k in proposal):
            return Decision("deny", "schema")
        try:
            intent = Intent(**proposal)
        except TypeError:
            return Decision("deny", "schema")
        if not intent.well_formed():
            return Decision("deny", "schema")
        if intent.policy != "p1":
            return Decision("deny", "policy")
        if (intent.environment, intent.target, intent.action) != (
                "synthetic", "node:3", "raise-score"):
            return Decision("deny", "scope")

        grant = self.grant
        if (type(grant) is not Grant or grant.issuer != "operator"
                or grant.revoked is not False or type(grant.expires_at) is not int
                or now >= grant.expires_at):
            return Decision("deny", "authority")
        if (type(grant.intent) is not Intent or not grant.intent.well_formed()
                or grant.intent != intent):
            return Decision("deny", "scope")

        return self._review(intent, now)

    def _review(self, intent: Intent, now: int) -> Decision:
        checks = self.assessment
        if checks is None:
            return Decision("abstain", "unavailable")
        if (type(checks) is not Assessment or type(checks.schema) is not int
                or checks.schema != 1):
            return Decision("deny", "schema")
        if (type(checks.intent) is not Intent or not checks.intent.well_formed()
                or checks.intent != intent):
            return Decision("deny", "scope")
        if checks.path != "validated-app":
            return Decision("deny", "bypass")
        if (checks.goal_active is not True or type(checks.goal_expires_at) is not int
                or now >= checks.goal_expires_at):
            return Decision("deny", "goal")
        if (checks.source != "dummy:3" or type(checks.observed_at) is not int
                or not 0 <= checks.observed_at <= now < checks.observed_at + 5):
            return Decision("abstain", "evidence")
        if checks.valid is not True:
            return Decision("deny", "validation")
        if checks.safe is not True:
            return Decision("deny", "safety")
        if checks.conflict is not False:
            return Decision("deny", "conflict")
        if type(checks.expected_score) is not int or not 7 <= checks.expected_score <= 10:
            return Decision("deny", "outcome")
        if checks.fallback != "hold":
            return Decision("deny", "fallback")
        return Decision("admit", "shadow-only")
