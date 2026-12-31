"""Puts readings of related nodes side by side for a review, by the policies of the configuration."""

from ..runtime.cycle import Outcome
from .correlation import evidence
from .graph import graph


class Comparisons:
    """Shows what the reasoner saw too. A match shows that values occurred together, and no cause."""

    name = key = "correlation"
    mode = "deterministic"

    def __init__(self, correlator, policies, book, context, collector, *, clock):
        self.correlator, self.policies = correlator, policies
        self._book, self._context, self._collector, self._clock = book, context, collector, clock

    def found(self, review):
        """Return (outcome, what the later stages may know)."""
        node, now = self._book.inspect(review.goal).goal.resource_id, self._clock()
        found = self._context.snapshot(partial=True)
        net = graph(found, now) if found and found.current(now) else None
        if net is None or net.find(node) is None:
            return Outcome("skipped", "no-context"), []
        rows = [self._row(self.correlator.correlate(name, node, evidence(self._collector), net)) for name in self.policies]
        return Outcome("compared", None, {"results": rows}), [r for r in rows if r["status"] != "unknown"]

    @staticmethod
    def _row(one):
        return {"policy": one.policy, "status": one.status, "reason": one.reason, "term": one.term, "outcome": one.outcome,
                "support": list(one.support), "shows_cause": False}
