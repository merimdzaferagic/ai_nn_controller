"""Shows an operator what is known about the network now, and how that has changed if a history is kept."""

from ..observation.evidence import _number
from ..observation.metrics import _require

SHOWN = 64


class ContextOverview:
    """Answers one request about the current context. Measured values are not part of the context."""

    def __init__(self, context):
        self._context = context

    async def answer(self, operator, request, mine):
        _require({"action"} <= request.keys() <= {"action", "since", "until"}, "invalid request")
        since, until = request.get("since", 0), request.get("until", float("inf"))
        _require(_number(since) and (until == float("inf") or _number(until)), "invalid time")
        places = {resource for _, resource in operator.scopes}
        history = self._context.history
        return {"current": self._current(places), "history": [
            {"digest": r.digest, "first_seen": r.first_seen, "last_seen": r.last_seen, "changes": dict(r.changes),
             "out_of_reach": list(r.out_of_reach)}
            for r in (history.revisions() if history else ()) if r.last_seen >= since and r.first_seen <= until]}

    def _current(self, places):
        found = self._context.snapshot(partial=True)
        if found is None:
            return {"state": self._context.state}
        nodes = {(n.controller, n.node): n.ref for n in found.nodes if n.ref in places}
        members = {}
        for row in found.memberships:
            if (row.controller, row.node) in nodes:
                members.setdefault((row.controller, row.app), []).append(row.node)
        return {
            "state": self._context.state, "generation": found.generation, "at": found.created_at, "until": found.valid_until,
            "digest": found.digest, "nodes": sorted(nodes.values()),
            "applications": [{"app": a.name, "controller": a.controller, "state": a.state, "nodes": sorted(members[a.controller, a.name])}
                             for a in found.applications if (a.controller, a.name) in members],
            "measurements": sorted({m.ref for m in found.measurements if (m.controller, m.node) in nodes})[:SHOWN],
            "gaps": [{"subject": g.subject, "reason": g.reason} for g in found.gaps[:SHOWN]]}
