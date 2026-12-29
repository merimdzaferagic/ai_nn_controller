"""Gives one review its view of the network, and checks it again before an answer counts.

Everything is read anew for each turn: the goal, the evidence, the context, the correlations, the
fitting skills and the history. A turn is only advice, and its view permits nothing.
"""

import asyncio
from dataclasses import dataclass, replace
import time

from ..context.builder import ContextBuilder, ContextView, Refused, Turn
from ..context.correlation import evidence
from ..context.graph import graph
from ..context.refresh import Basis
from ..observation.evidence import _number
from ..observation.metrics import _require
from ..retrieval.memory import Exact
from .contract import Past
from .planner import Review
from .reasoner import recall, standing

MAX_WAIT = 60


@dataclass(frozen=True, slots=True)
class Prepared:
    """A view together with everything that must still stand when its answer arrives."""

    view: ContextView
    review: Review
    basis: Basis
    history: tuple[Past, ...]


class TurnContext:
    """Prepares turns for one session.

    resources maps resource names of goals to nodes of the context. Without an entry, the resource
    must have the reference of its node as its name. partial accepts a context with gaps, which
    the view then states. A context that ends within margin seconds is renewed first, for at most
    wait seconds.

    By default a newer sample of a reading ends a turn. changed(before, after) can say that it makes
    no difference, for example the method of a Watch of the policies for reviews.
    """

    def __init__(self, book, context, collector, builder, *, clock=time.time, resources=None,
                 correlator=None, policies=(), selector=None, memory=None, partial=False, margin=5, wait=5,
                 changed=None):
        _require(type(builder) is ContextBuilder, "expected builder")
        _require(type(partial) is bool and all(_number(v) and 0 <= v <= MAX_WAIT for v in (margin, wait)),
                 "invalid limits")
        _require(type(policies) is tuple and (correlator is not None or not policies),
                 "correlations need a correlator")
        _require(memory is None or isinstance(memory, Exact), "expected memory")
        self._book, self._context, self._collector, self._builder = book, context, collector, builder
        self._clock, self._resources = clock, dict(resources or {})
        self._correlator, self._policies, self._selector = correlator, policies, selector
        self._memory, self._partial, self._margin, self._wait = memory, partial, margin, wait
        _require(changed is None or callable(changed), "expected a policy for changes")
        self._changed = changed

    @property
    def collector(self):
        return self._collector

    @property
    def wait(self):
        """The longest time that the preparation of one turn may take, in seconds."""
        return self._wait

    async def renew(self):
        """Have the context read again. What is there stays usable if that takes too long."""
        try:
            async with asyncio.timeout(self._wait):
                await self._context.renewed()
        except TimeoutError:
            pass

    async def prepare(self, review, *, external=False, guidance=(), absent=()):
        """Return what one open review may know, or raise Refused with the reason.

        guidance and absent are what earlier turns brought, as in a Turn.
        """
        _require(type(review) is Review, "expected review")
        self._goal(review)
        found = self._context.snapshot(self._partial)
        if found is None or found.valid_until - self._clock() <= self._margin:
            await self.renew()
        # Nothing below waits, so all of it belongs to one moment.
        goal, now = self._goal(review), self._clock()
        found = self._context.snapshot(self._partial)
        if found is None:
            raise Refused("no-context")
        readings = self._readings(review, goal, now)
        node = self._resources.get(goal.resource_id, goal.resource_id)
        history = recall(self._memory, self._place(review), goal)
        net = graph(found, now)
        known = net.find(node) is not None
        view = self._builder.build(Turn(
            review.goal, review.revision, node, self._place(review), readings,
            tuple(dict(review.missing).items()),
            tuple(self._correlator.correlate(name, node, evidence(self._collector), net)
                  for name in self._policies) if known else (),
            self._select(readings, found, now, node), history, guidance, absent), found, now, external=external)
        try:
            basis = self._context.basis(*view.basis, partial=self._partial)
        except ValueError:
            raise Refused("no-context") from None
        return Prepared(view, review, basis, history)

    def _select(self, readings, found, now, node):
        return tuple(m for m in self._selector.select(readings, found, now)
                     if m.node == node) if self._selector else ()

    def matches(self, review):
        """Return how the declared skills fit the node of a review now."""
        goal, now, found = self._goal(review), self._clock(), self._context.snapshot(self._partial)
        node = self._resources.get(goal.resource_id, goal.resource_id)
        return self._select(self._readings(review, goal, now), found, now, node) if found else ()

    def node(self, review):
        """Return the reference of the node that the goal of a review is about."""
        place = self._goal(review).resource_id
        return self._resources.get(place, place)

    def expires(self, review):
        """Return when the goal of a review ends."""
        return self._goal(review).expires_at.timestamp()

    def snapshot(self):
        return self._context.snapshot(self._partial)

    def basis(self, *refs):
        return self._context.basis(*refs, partial=self._partial)

    def moved(self, basis):
        """Say whether something has changed that a basis rests on."""
        return bool(self._context.objections(basis, partial=self._partial))

    def usable(self, review, reading):
        """Say whether a sample is fresh enough for the goal of this review."""
        goal, now = self._goal(review), self._clock()
        return reading.measured_at <= now < min(reading.valid_until, reading.measured_at + goal.freshness_seconds)

    def latest(self, review, more=()):
        """Return the review with the newest sample of each reading, or None if one has none.

        more are readings that were asked for later. They are left out if they have ended.
        """
        try:
            newest = {r.series: r for r in evidence(self._collector) if r.raw and self.usable(review, r)}
        except Refused:
            return None
        added = {r.series for r in more}
        base = [r.series for r in review.readings if r.series not in added]
        if not base or not newest.keys() >= set(base):
            return None
        rows = tuple(newest[key] for key in (*base, *(r.series for r in more)) if key in newest)
        there = {r.metric for r in rows}
        return replace(review, readings=rows, missing=tuple(m for m in review.missing if m[0] not in there))

    def objection(self, prepared, *, readings=True):
        """Say why an answer to this turn must not be used any more, or return None.

        Without readings, ask only about the goal, the context and the history.
        """
        _require(type(prepared) is Prepared, "expected prepared turn")
        review = prepared.review
        try:
            goal, now = self._goal(review), self._clock()
            if readings:
                self._readings(review, goal, now)
        except Refused as no:
            return no.reason
        if self._context.objections(prepared.basis, partial=self._partial):
            return "context-changed"
        if recall(self._memory, self._place(review), goal) != prepared.history:
            return "history"
        if not readings:
            return None
        return None if prepared.view.issued_at <= now < prepared.view.valid_until else "expired"

    @staticmethod
    def _place(review):
        return review.environment_type, review.environment_id

    def _goal(self, review):
        places = {r.resource for r in review.readings}
        if len(places) != 1:
            raise Refused("no-evidence" if not places else "foreign-evidence")
        goal = standing(self._book, review.goal, review.revision, review.environment_id, *places)
        if goal is None:
            raise Refused("goal")
        return goal

    def _readings(self, review, goal, now):
        """Return the readings while each of them is still evidence and fresh enough for the goal."""
        rows = tuple(replace(r, valid_until=min(r.valid_until, r.measured_at + goal.freshness_seconds))
                     for r in review.readings)
        if not all(map(self._stands, review.readings)) or not all(
                r.measured_at <= now < r.valid_until for r in rows):
            raise Refused("stale-evidence")
        return rows

    def _stands(self, reading):
        """Say whether this sample is still evidence, or only replaced by one that changes nothing."""
        if self._collector.current(reading.observation_id) == reading:
            return True
        newer = tuple(r for r in evidence(self._collector) if r.raw and r.series == reading.series)
        return bool(self._changed and newer) and self._changed((reading,), newer) is False
