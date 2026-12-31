"""Reads described values of the nodes in scope while a controller advertises them.

The sources are fixed from the start and belong to one collector, which the reviews and the
context share. What the controllers advertise decides at every reading which series are real, so an
app that comes, goes or restarts needs no new source. The rest has a stated reason.
"""

import json
import time

from ..observation.metrics import Metric, NoSample, Resource, Source
from .bindings import Plan, Rule, plan


def rules(controller):
    """Return the rules of one configured controller, one for each way in which time is known."""
    groups = {}
    for one in controller.metrics:
        groups.setdefault((one.time, one.time_field, one.identity_field), []).append(one)
    found = []
    for (way, when, identity), metrics in groups.items():
        options = {"sent": {"sampled_on_send": True}, "node": {"time": when, "identity": identity}}.get(way, {})
        found.append(Rule(
            f"readings-{controller.name}" + (f"-{len(found) + 1}" if found else ""), controller.name, "controller",
            tuple(Metric(m.label, m.type, m.unit, m.minimum, m.maximum, m.states, max_age=m.max_age) for m in metrics),
            tuple(m.field for m in metrics), way != "unknown", json.dumps(options)))
    return tuple(found)


class DiscoveredReadings:
    """Answers what is bound now. It takes the place of an ObservationBinder with its own collector."""

    def __init__(self, context, found, *, clock=time.time):
        self._context, self.rules, self._clock = context, tuple(found), clock

    @property
    def plan(self):
        found = self._context.snapshot(partial=True)
        return plan(found, self.rules, self._clock()) if found else Plan()

    @property
    def bindings(self):
        return self.plan.bindings

    @property
    def collector(self):
        """Say whether anything is known at all. The shared collector itself never changes."""
        return self._context.snapshot(partial=True)

    async def update(self):
        """Nothing to do. Every reading looks at the current context."""

    async def close(self):
        """Nothing to do. The loop closes the shared collector."""

    def sources(self, controllers, make):
        """Return one source per rule. make builds the real one, for example rest_sources(origins)."""
        places = {c.name: (c.origin, c.nodes) for c in controllers}
        found = []
        for rule in self.rules:
            origin, nodes = places[rule.controller]
            source = Source(rule.source_id, rule.producer, *self._context.environment, rule.metrics,
                            tuple(Resource(node, rule.prefix + node) for node in nodes), rule.trusted_time)
            fields = {m.key: field for m, field in zip(rule.metrics, rule.fields)}
            options = rule.settings | {"origin": origin, "fields": fields}
            found.append(_WhileAdvertised(self, make(source, options, self._clock), self._clock))
        return tuple(found)


class _WhileAdvertised:
    """One source. A series that nobody advertises now is absent, whatever the node still sends."""

    def __init__(self, readings, item, clock):
        self._readings, self._item, self._clock, self.source = readings, item, clock, item.source

    async def discover(self):
        return await self._item.discover()

    def _bound(self):
        now = self._readings.plan
        mine = self.source.source_id
        reasons = {(u.metric, u.node): u.reason for u in now.unbound if u.source_id == mine}
        return {(b.metric, b.place) for b in now.bindings if b.source_id == mine}, reasons

    async def read(self, selection):
        bound, _ = self._bound()
        wanted = [(m.key, place) for m in self.source.metrics if m.key in (selection.metrics or (m.key,))
                  for place in selection.resources or self.source.resources]
        selection.check(self.source)
        rows = await self._item.read(selection) if bound & set(wanted) else ()
        bound, reasons = self._bound()    # the context can have changed while the controller answered
        found = [r for r in rows if (r.metric, r.place) in bound]
        for metric, place in wanted:
            if (metric, place) not in bound:
                reason = reasons.get((metric, place.node)) or reasons.get((metric, None)) or "not-advertised"
                found.append(NoSample("unavailable", self.source.source_id, metric, place, reason, self._clock()))
        return tuple(found)

    async def health(self):
        return await self._item.health()

    async def close(self):
        await self._item.close()
