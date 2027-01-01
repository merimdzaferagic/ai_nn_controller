"""Hands a suggestion to the separate guard. Nothing here calls an app or approves anything.

The suggestion becomes a request that the guard understands. An operator gives it to the guard and
approves it there. Before the guard sends it, it asks here whether the request still stands.
"""

from .actions import RequestDesk
from .cycle import Outcome, Stage


class GuardDesk(RequestDesk):
    """The requests for the guard. names maps (operation, node) to the name of an action in its file."""

    def __init__(self, book, collector, desk, needs, names, *, path, clock):
        super().__init__(book, collector, desk, needs, path=path, clock=clock)
        self._names, self._about = names, {}    # {goal: the suggestion of its request}
        self._candidates = None

    def join(self, candidates):
        self._candidates = candidates

    def request(self, turn, units):
        """Return (request, ID of its suggestion), or (None, reason). The same suggestion keeps its request while that stands."""
        one, name = turn.candidate, self._names.get((turn.candidate.operation, turn.candidate.node))
        if name is None:
            return None, "not-named"
        if set(one.open) != {"action", "expires_at"} or one.kind != "operation":
            return None, "not-an-operation"    # the app has to check the action itself, or the guard refuses
        reason = self._candidates.objection(one)
        if reason:
            return None, reason
        known, about = self._requests.get(one.goal), self._about.get(one.goal)
        if known and about.what == one.what and self.confirm(known["id"]):
            return known, about.id
        record, _ = self._desk.draft(turn.review, "review")
        if record is None:
            return None, "goal"
        offer = {"action": name, "parameters": one.values,
                 "expect": [{"metric": m, "unit": units[m], "low": low, "high": high} for m, low, high in one.expect]}
        found = self._written(one.goal, one.revision, record, offer, one.valid_until)
        self._about = {goal: c for goal, c in self._about.items() if goal in self._requests} | {one.goal: one}
        return found, one.id

    def confirm(self, key):
        about = next((self._about.get(goal) for goal, r in self._requests.items() if r["id"] == key), None)
        return super().confirm(key) if about and self._candidates.objection(about) is None else None


class GuardStage(Stage):
    name, mode, seconds = "execution", "guard", 5

    def __init__(self, desk, units):
        self._desk, self._units = desk, units

    async def run(self, turn):
        if turn.candidate is None:
            return Outcome("skipped")
        request, about = self._desk.request(turn, self._units)
        return Outcome("held-back", about) if request is None else Outcome("handed-over", None, {"request": request, "candidate": about})
