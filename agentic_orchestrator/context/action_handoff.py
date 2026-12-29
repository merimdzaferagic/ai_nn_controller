"""Shows a recommendation next to the action request that the configuration already led to.

The request comes only from the action desk: one configured action with fixed values, after the
independent reviewer admitted the facts. A recommendation neither makes nor changes one. The two
belong together only if they say exactly the same. Otherwise there is just a report. A person
gives the unchanged request to the separate guard, which checks it on its own.
"""

from dataclasses import dataclass, field
from hashlib import sha256
import json

from ..observation.metrics import _require, load
from .action_planning import MAX_CONFIG, ActionPlanner, Recommendation
from .contracts import canonical

SCHEMA = "action-handoff/1"
REQUEST = "action-request/1"
_KEYS = {"schema", "id", "goal", "revision", "decision", "evidence", "environment_type", "environment_id",
         "resource", "action", "parameters", "expect", "created_at", "expires_at"}


@dataclass(frozen=True, slots=True)
class Handoff:
    """One recommendation and the request it agrees with, as canonical JSON, or why there is none."""

    recommendation: Recommendation
    reason: str | None
    valid_until: float
    request: str | None = None
    authorized: bool = field(default=False, init=False)

    @property
    def ready(self):
        """Say whether a person can look at both. It is not an approval."""
        return self.request is not None

    def encode(self):
        return canonical({
            "schema": SCHEMA, "recommendation": json.loads(self.recommendation.encode()),
            "request": self.request and json.loads(self.request), "reason": self.reason,
            "valid_until": self.valid_until, "authorized": self.authorized})

    def explain(self):
        """Describe the facts for a person, without any words of the provider."""
        end = (f"Request: {json.loads(self.request)['id']}\nIt still has to be approved with the guard."
               if self.request else f"No request ({self.reason}).")
        return f"{self.recommendation.explain()}\n{end}"


class ActionHandoff:
    """Compares recommendations with a request. It keeps nothing and sends nothing.

    confirm is ActionDesk.confirm. It gives a request with current facts, or None if it lapsed.
    """

    def __init__(self, planner, confirm):
        _require(type(planner) is ActionPlanner and callable(confirm), "expected a planner and a desk")
        self._planner, self._confirm = planner, confirm

    def report(self, advice, request=None, others=()):
        """Return one handoff for each step of a plan. request is what the desk offered, if anything."""
        _require(request is None or type(request) is dict and request.keys() == _KEYS
                 and request["schema"] == REQUEST, "unsupported request")
        found = []
        for row in self._planner.recommend(advice, others):
            reason = row.reason or self._differs(row, request)
            until = row.valid_until if reason else min(row.valid_until, request["expires_at"])
            found.append(Handoff(row, reason, until, None if reason else canonical(request)))
        return tuple(found)

    def objection(self, found, target=None):
        """Say why a handoff must not be used any more, or return None. None permits nothing.

        target is what the guard shows the approver now. Without it the guard's side is not compared.
        """
        _require(type(found) is Handoff, "expected handoff")
        if not found.ready:
            return "not-ready"
        row, request = found.recommendation, load(found.request, MAX_CONFIG)
        reason = self._planner.objection(row) or self._differs(row, request)
        if reason:
            return reason
        if found.valid_until != min(row.valid_until, request["expires_at"]):
            return "altered"
        if target is not None and sha256(canonical(target).encode()).hexdigest() != row.link:
            return "target-changed"
        return None

    def _differs(self, row, request):
        """Say why a request is not what a linked recommendation is about, or return None."""
        if request is None:
            return "no-request"
        known = self._confirm(request["id"])
        if known is None:
            return "lapsed"
        if canonical(known["request"]) != canonical(request):
            return "altered"
        if (row.goal, row.revision, *row.environment, row.resource, row.action) != tuple(
                request[k] for k in ("goal", "revision", "environment_type", "environment_id", "resource", "action")):
            return "another-request"
        same = _values(row.parameters) == _values(request["parameters"].items())
        return None if same and _expected(request["expect"]) == sorted(row.expect) else "other-values"


def _values(pairs):
    # True equals 1 in Python, but it is another value for the guard.
    return {name: (type(value) is bool, value) for name, value in pairs}


def _expected(items):
    try:
        return sorted((i["metric"], i["unit"], i["low"], i["high"]) for i in items)
    except (KeyError, TypeError):
        return None
