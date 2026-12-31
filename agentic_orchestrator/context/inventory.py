"""Reports whether the controllers list the nodes in scope, as qualified observations.

This is what a review can always rest on: the time and the origin of a listing are known, while a
metric needs a person to say what it means. A listed node is not shown to be connected.
"""

import hashlib
import time

from ..observation.metrics import Metric, MetricObservation, NoSample, Resource, Source, _require
from ..observation.sources import Health
from .contracts import ref

LISTED = "inventory.listed"


class InventorySource:
    """Speaks for one controller. It reads the current network context and asks nobody itself."""

    def __init__(self, context, controller, nodes, *, max_age, clock=time.time):
        self._context, self._clock, self._closed = context, clock, False
        self._owner = ref("controller", controller)
        self._places = {ref("node", controller, node): Resource(node, ref("node", controller, node)) for node in nodes}
        self.source = Source(f"inventory-{controller}", "agentic-orchestrator", *context.environment,
                             (Metric(LISTED, "boolean", "1", max_age=max_age),),
                             tuple(self._places.values()), trusted_time=True)

    async def discover(self):
        return self.source.metrics

    async def read(self, selection):
        _require(not self._closed, "source is closed")
        selection.check(self.source)
        found, now = self._context.snapshot(partial=True), self._clock()
        wanted = selection.resources or self.source.resources
        return tuple(self._record(found, key, place, now) for key, place in self._places.items() if place in wanted)

    def _record(self, found, key, place, now):
        if found is None:
            return NoSample("unavailable", self.source.source_id, LISTED, place, "no-context", now)
        node = found.find(key)
        if node is None or not node.claim.current(now):
            return NoSample("unknown", self.source.source_id, LISTED, place, "not-listed", now)
        # The same answer of a controller is the same sample, however often it is read here.
        owner = found.find(self._owner)
        name = repr((owner and owner.instance, key, node.claim.at)).encode()
        metric, at = self.source.metrics[0], node.claim.at
        return MetricObservation(
            hashlib.sha256(name).hexdigest()[:32], self.source.source_id, self.source.producer, *self._context.environment,
            place.node, place.resource, LISTED, metric.unit, True, at, now, at + metric.max_age)

    async def health(self):
        return Health("closed" if self._closed else "ready", "context", self._clock())

    async def close(self):
        self._closed = True
