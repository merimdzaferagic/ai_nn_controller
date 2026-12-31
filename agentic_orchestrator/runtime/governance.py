"""Says whether a suggestion may be put to a person as a recommendation: by policies, or by a person.

This is about the experiment. It replaces no check of a controller, and neither a policy nor an
approval in here carries anything out. A command still needs the separate guard and its own approval.
"""

from collections import deque
import time

from .cycle import Outcome, Stage

HOUR = 3600
WANTED = {"twin": ("supports", "not-simulated"), "assurance": ("admit", "not-reviewed")}


class PolicyGovernance(Stage):
    """The first policy that names the operation and node decides. Without one the answer is no."""

    name, mode, seconds = "governance", "deterministic", 5

    def __init__(self, policies, *, clock=time.time):
        self._policies, self._clock = tuple(policies), clock
        self._taken = {p.name: deque(maxlen=p.per_hour) for p in self._policies if p.per_hour}

    def passes(self, outcome):
        return outcome.status == "within-policy"

    async def run(self, turn):
        one = turn.candidate
        if one is None:
            return Outcome("skipped")
        policy = next((p for p in self._policies if (not p.operations or one.operation in p.operations)
                       and (not p.nodes or one.node in p.nodes)), None)
        reason = "no-policy" if policy is None else self._objection(policy, one, turn)
        return Outcome("against-policy" if reason else "within-policy", reason, {"policy": policy.name} if policy else None)

    def _objection(self, policy, one, turn):
        for stage in policy.needs:
            wanted, reason = WANTED[stage]
            if turn.said.get(stage) != wanted:
                return reason
        if policy.uncertainty is not None and (one.uncertainty is None or one.uncertainty > policy.uncertainty):
            return "uncertain"
        taken, now = self._taken.get(policy.name), self._clock()
        if taken is not None:
            if len(taken) == taken.maxlen and now - taken[0] < HOUR:
                return "too-often"
            taken.append(now)
        return None


class ManualGovernance(Stage):
    """A person approves or rejects each single suggestion."""

    name, mode, seconds = "governance", "manual", 5

    def __init__(self, signatures):
        self._signatures = signatures

    def passes(self, outcome):
        return outcome.status == "approved"

    async def run(self, turn):
        if turn.candidate is None:
            return Outcome("skipped")
        said = self._signatures.of(turn.candidate)
        return Outcome("waiting", "operator") if said is None else Outcome(said[0], None, {"by": said[1]})
