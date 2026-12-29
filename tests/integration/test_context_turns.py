"""One turn with the network context: checked before it starts and again before its answer counts."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from agentic_orchestrator.context.builder import ContextBuilder, Refused, ViewPolicy
from agentic_orchestrator.context.correlation import Correlator
from agentic_orchestrator.goal_lifecycle.goals import GoalBook, Proposal
from agentic_orchestrator.observation.collector import Collector, Need
from agentic_orchestrator.observation.metrics import MetricObservation, Resource, Source
from agentic_orchestrator.reasoning.context import TurnContext
from agentic_orchestrator.reasoning.planner import ReviewPlanner
from agentic_orchestrator.reasoning.policies import Registry
from agentic_orchestrator.reasoning.reasoner import Mock, Reasoner
from agentic_orchestrator.retrieval.memory import Exact, Namespace, Reference
from test_context_refresh import DOWN, World, app, run, seen
from test_review_planner import GAIN, Feed

NODE = "node:lab:3"


class Turn(World):
    """A service, a collector, a goal and its open review, on one clock."""

    def __init__(self, *first, builder=None, memory=None, place=NODE, resources=None, **options):
        super().__init__(*(first or (seen(app()),)))
        clock = lambda: datetime.fromtimestamp(self.clock(), timezone.utc)
        self.book = GoalBook(clock, {"alice": ("operator", {("bench", place)})})
        self.goal = Proposal("a", "alice", "operator", "bench", place, "Review", (), 1, 50, 30, clock(), clock() + timedelta(hours=1),
                             "v", "c", "l", "active")
        self.book.create("alice", self.goal, "create")
        feed = Feed()
        feed.source = Source("probe", "dummy", "synthetic", "bench", (GAIN,), (Resource("3", place),), trusted_time=True)
        self.collector = Collector("synthetic", "bench", (feed,), self.clock)
        self.planner = ReviewPlanner(self.book, self.collector, self.clock, Registry().build({"version": 1}))
        self.planner.track("a", (Need("gain"),))
        self.place, self.count = place, 0
        self.sample()
        self.review = self.planner.next().review
        self.turns = TurnContext(self.book, self.service, self.collector, builder or ContextBuilder(ViewPolicy()),
                                 clock=self.clock, memory=memory, resources=resources, **options)

    def sample(self, value=10):
        self.count += 1
        now = self.clock()
        self.collector.accept("probe", MetricObservation(f"s{self.count}", "probe", "dummy", "synthetic", "bench", "3", self.place,
                                                         "gain", "dB", value, now, now, now + 5))

    async def refused(self, reason, **options):
        with pytest.raises(Refused) as caught:
            await self.turns.prepare(self.review, **options)
        assert caught.value.reason == reason


def test_a_turn_gets_the_current_context_and_stands():
    async def go():
        async with Turn() as w:
            found = await w.turns.prepare(w.review)
            doc = json.loads(found.view.encode())
            assert (doc["goal"], doc["revision"], doc["generation"]) == ("a", 1, 1)
            assert [i["kind"] for i in doc["items"]] == ["node", "evidence", "application", "measurement", "operation"]
            assert w.turns.objection(found) is None and w.sites[0].asked == 1
    run(go())


def test_a_goal_may_name_its_node_in_its_own_way():
    async def go():
        async with Turn(place="bench-three", resources={"bench-three": NODE}) as w:
            assert dict((await w.turns.prepare(w.review)).view.refs)["n1"] == NODE
        async with Turn(place="bench-three") as w:
            await w.refused("unknown-node")
    run(go())


@pytest.mark.parametrize("change,reason", [
    (lambda w: w.book.cancel("alice", "a", 1, "gone"), "goal"),
    (lambda w: w.book.update("alice", replace(w.goal, objective="Other"), 1, "revise"), "goal"),
    (lambda w: w.collector.revoke("probe", NODE), "stale-evidence"), (lambda w: w.sample(11), "stale-evidence"),
    (lambda w: setattr(w.clock, "now", w.clock.now + 5), "stale-evidence")])
def test_what_changes_before_or_during_a_turn_ends_it(change, reason):
    async def before():
        async with Turn() as w:
            change(w)
            await w.refused(reason)

    async def during():
        async with Turn() as w:
            found = await w.turns.prepare(w.review)
            change(w)
            assert w.turns.objection(found) == reason
    run(before())
    run(during())


@pytest.mark.parametrize("now,reason", [
    (seen(app(hold='{"properties":{"x":{"type":"number"}},"required":[],"type":"object"}')), None),    # names no node, so it is not in the view
    (seen(app(), run="run-2"), "context-changed"), (seen(app("Other")), "context-changed"), (DOWN, "context-changed"),
    (seen(app(), app("New", "4")), None)])
def test_a_refresh_ends_a_turn_only_if_it_concerns_it(now, reason):
    async def go():
        async with Turn() as w:
            found = await w.turns.prepare(w.review)
            await w.see(now)
            assert w.turns.objection(found) == reason
    run(go())


def test_a_context_that_is_about_to_expire_is_renewed_first():
    async def go():
        async with Turn(margin=20, wait=2) as w:
            w.clock.now += 50
            w.sample(10)
            w.review = replace(w.review, readings=(w.collector.current("s2"),))
            found = await w.turns.prepare(w.review)
            assert found.view.generation == 2 and w.sites[0].asked == 2
    run(go())


def test_without_a_context_a_turn_waits_only_for_a_while():
    async def go():
        async with Turn(DOWN, wait=0.2) as w:
            await w.refused("no-context")
            w.sites[0].now = seen(app())
            assert (await w.turns.prepare(w.review)).view.generation == 1
        async with Turn(wait=0.1, margin=50) as w:
            w.sites[0].gate = asyncio.Event()
            w.clock.now += 1
            assert (await w.turns.prepare(w.review)).view.generation == 1    # it is still current
    run(go())


def test_a_context_that_is_off_is_not_waited_for():
    async def go():
        async with Turn(wait=30) as w:
            w.service._enabled = False
            async with asyncio.timeout(1):
                await w.refused("no-context")
    run(go())


def test_a_partial_context_needs_a_choice():
    partial = seen(app(), gaps=("application:lab:Demo=unlisted-tools",))

    async def go():
        async with Turn(partial, wait=0.1) as w:
            await w.refused("no-context")
        async with Turn(partial, wait=0.1, partial=True) as w:
            found = await w.turns.prepare(w.review)
            assert ("a1", "unlisted-tools") in found.view.open and w.turns.objection(found) is None
    run(go())


def test_history_is_that_of_the_goal_and_must_still_stand():
    rows = [Reference("o", "synthetic", "bench", goal, NODE, f"e-{goal}", "hold", "lesson", 999.0, 1004.0, 0.5, "meter", False)
            for goal in ("a", "b")]

    async def go():
        async with Turn() as w:
            w.turns._memory = Exact(Namespace("o", "synthetic", "bench"), lambda: tuple(rows),
                                    lambda: datetime.fromtimestamp(w.clock(), timezone.utc))
            found = await w.turns.prepare(w.review)
            assert dict(found.view.refs)["h1"] == "history:e-a" and "h2" not in dict(found.view.refs) and w.turns.objection(found) is None
            rows.clear()
            assert w.turns.objection(found) == "history"
    run(go())


def test_named_correlations_are_asked_again_for_each_turn():
    terms = [{"name": n, "metric": m, "unit": "dB"} for n, m in (("one", "gain"), ("two", "other"))]
    raw = json.dumps({"version": 1, "units": [], "policies": [
        {"name": "pair", "method": "together", "window": 2, "max_age": 5, "terms": terms}]})

    async def go():
        async with Turn(correlator=Correlator.read(raw), policies=("pair",)) as w:
            found = await w.turns.prepare(w.review)
            assert ["pair", "no-sample"] in json.loads(found.view.encode())["unknown"]
    run(go())


def test_a_view_for_outside_needs_its_own_policy():
    async def go():
        async with Turn() as w:
            await w.refused("not-shared", external=True)
    run(go())


def test_the_earlier_reasoner_sees_nothing_of_it():
    async def go():
        async with Turn() as w:
            requests = []

            class Seen(Mock):
                async def complete(self, request):
                    requests.append(request)
                    return await super().complete(request)
            reasoner = Reasoner(w.book, {"p": Seen()}, clock=w.clock)
            before = await reasoner(w.review)
            await w.turns.prepare(w.review)
            after = await reasoner(w.review)
            assert before.reason == after.reason == "answered"
            one, two = (replace(r, request_id="x") for r in requests)
            assert one == two and one.schema == "reasoning-request/1"
    run(go())
