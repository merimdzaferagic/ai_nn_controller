"""What later reviews may learn from judged outcomes. The way to learn can be replaced.

A strategy returns findings and never changes anything itself. A lesson goes to the memory, with a
version. A proposal waits for a person, and also an accepted one changes no rule, model, simulation
or setting: somebody has to do that by hand, in a reviewed version of the file.
"""

from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import re
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.metrics import _require

KINDS = "lesson", "proposal"
RULINGS = "accept", "reject"
MAX_PROPOSALS = 32
MAX_FINDINGS = 8
MAX_TEXT = 1024
ORIGIN = "evaluation"
_TARGET = re.compile(r"[a-z][a-z0-9_]*(\.[A-Za-z0-9_-]+|\[\d{1,2}\]){1,12}")


@dataclass(frozen=True, slots=True)
class Finding:
    """name identifies what it is about, so a newer one takes the place of an older one. target is a setting."""

    kind: str
    name: str
    text: str
    target: str | None = None

    def __post_init__(self):
        _require(self.kind in KINDS and type(self.text) is str and 0 < len(self.text) <= MAX_TEXT, "invalid finding")
        _identifier(self.name)
        _require((self.target is not None) is (self.kind == "proposal")
                 and (self.target is None or type(self.target) is str and _TARGET.fullmatch(self.target)), "invalid target")


class Strategy(ABC):
    @abstractmethod
    def learn(self, trial, same) -> tuple[Finding, ...]:
        """Return what follows. same holds all judged trials of the same operation and values at this node, newest first."""


class Lessons(Strategy):
    """Counts what came of the same operation. Nothing else is concluded."""

    def learn(self, trial, same):
        counts = Counter(t.outcome for t in same)
        what = f"{trial.candidate['operation']} with {json.dumps(trial.candidate['values'], sort_keys=True)}"
        shown = ", ".join(f"{m} {trial.before.get(m, '?')} -> {trial.after.get(m, '?')} (expected {low:g} to {high:g})"
                          for m, _, low, high in trial.expect) if trial.after is not None else "no readings"
        key = hashlib.sha256(json.dumps([trial.what, trial.resource]).encode()).hexdigest()[:16]
        return (Finding("lesson", f"outcome-{key}", f"{what}: {', '.join(f'{n} {name}' for name, n in sorted(counts.items()))}. "
                        f"Last: {shown}. What caused it is not known."[:MAX_TEXT]),)


class Learning:
    """Applies one strategy: lessons to the memory, proposals to a list that only a person can rule on."""

    def __init__(self, strategy, memory, *, log, clock=time.time):
        self._strategy, self._memory, self._log, self._clock = strategy, memory, log, clock
        self._proposals = {}

    def learn(self, trial, same):
        found = self._strategy.learn(trial, same)
        _require(type(found) is tuple and len(found) <= MAX_FINDINGS and all(type(f) is Finding for f in found), "invalid findings")
        for one in found:
            if one.kind == "lesson":
                self._memory.revise(one.name, "lesson", one.text, ORIGIN, resource=trial.resource)
            else:
                self._propose(one, trial)

    def _propose(self, one, trial):
        key = hashlib.sha256(json.dumps([one.name, one.target, one.text, trial.resource]).encode()).hexdigest()[:24]
        if key not in self._proposals:
            self._proposals[key] = {"id": key, "name": one.name, "target": one.target, "text": one.text, "because": trial.id,
                                    "resource": trial.resource, "at": self._clock(), "state": "open", "by": None}
            while len(self._proposals) > MAX_PROPOSALS:
                del self._proposals[next(iter(self._proposals))]

    def _shown(self, operator):
        places = {resource for _, resource in operator.scopes}
        return [p for p in self._proposals.values() if p["resource"] in places]

    async def proposals(self, operator, request, mine):
        _require(request.keys() == {"action"}, "invalid request")
        return {"proposals": [dict(p) for p in self._shown(operator)]}

    async def rule(self, operator, request, mine):
        _require(request.keys() == {"action", "id", "ruling"} and request["ruling"] in RULINGS, "invalid request")
        found = next((p for p in self._shown(operator) if p["id"] == request["id"]), None)
        if found is None:
            raise KeyError(request["id"])
        found |= {"state": request["ruling"], "by": f"operator:{operator.name}"}
        self._log(json.dumps({"audit": "proposal", "at": self._clock(), "id": found["id"], "ruling": found["state"], "by": found["by"]}, sort_keys=True))
        return {"id": found["id"], "state": "accepted. Change the file by hand and check it again" if found["state"] == "accept" else "rejected by hand"}
