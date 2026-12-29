"""A model may ask for more, and the framework decides what it gets. Local DUMMY parts only."""

import asyncio
from dataclasses import replace
import json

import pytest

from agentic_orchestrator.catalogue.consultant import ContextSkillConsultant
from agentic_orchestrator.context.bindings import Binding
from agentic_orchestrator.context.builder import ContextBuilder, ViewPolicy
from agentic_orchestrator.context.consultation import ContextConsultation, Limits, Mediator
from agentic_orchestrator.context.skill_selection import SkillSelector
from agentic_orchestrator.observation.collector import Collector, Need
from agentic_orchestrator.observation.metrics import MetricObservation, NoSample, Resource, Source
from agentic_orchestrator.reasoning.consult import Consultant
from agentic_orchestrator.reasoning.context import TurnContext
from agentic_orchestrator.reasoning.context_reasoner import ContextReasoner, ContextRule
from agentic_orchestrator.reasoning.planner import ReviewPlanner
from agentic_orchestrator.reasoning.policies import Registry
from agentic_orchestrator.reasoning.reasoner import Budget, NoAdvice, Usage
import test_context_skills as packages
from test_context_reasoner import Described, Scripted, respond
from test_context_refresh import app, run, seen
from test_context_service import Clock
from test_context_turns import NODE, Turn
from test_review_planner import GAIN, TEMP

PLACE = Resource("3", NODE)
HEAT, LEVEL, OTHER = (f"measurement:lab:Demo:3:{name}" for name in ("heat", "level", "other"))
SKILL = {"skill": "look", "version": "1.0.0", "scope": f"bench/{NODE}", "sha256": "0" * 64, "handler": "look@1.0.0",
         "domains": ["dummy"], "capabilities": [{"kind": "measurement", "name": "level"}], "evidence": [{"metric": "gain", "unit": "dB"}],
         "outputs": ["review"]}
ALL = {"heat", "level", "other"}


def demo(*names):
    return replace(app(), reads=(("3", tuple(sorted(names or ALL))),))


class Probe:
    """A read-only source that says what was asked of it."""

    source = Source("probe", "dummy", "synthetic", "bench", (GAIN, TEMP), (PLACE,), trusted_time=True)

    def __init__(self, clock):
        self.clock, self.asked, self.count, self.ended = clock, [], 0, 0
        self.values, self.during = {"gain": 10, "temp": 40}, None

    def record(self, metric, value):
        self.count += 1
        now, unit = self.clock(), {"gain": "dB", "temp": "C"}[metric]
        return MetricObservation(f"s{self.count}", "probe", "dummy", "synthetic", "bench", "3", NODE, metric, unit, value, now, now, now + 5)

    async def read(self, selection):
        self.asked.append(selection)
        try:
            if self.during:
                await self.during()
            self.clock.now += 0.01
            return tuple(self.record(m, self.values[m]) if m in self.values else NoSample("unknown", "probe", m, PLACE, "none", self.clock())
                         for m in selection.metrics or ("gain", "temp"))
        finally:
            self.ended += 1

    async def discover(self):
        return (GAIN, TEMP)

    async def health(self):
        raise AssertionError("not needed")

    async def close(self):
        pass


class Skill(Consultant):
    kind = "context-skills"

    def __init__(self, answer=None, during=None, **changes):
        self.answer, self.during, self.changes, self.asked = answer, during, changes, 0

    async def consult(self, review, now, deadline):
        self.asked += 1
        if self.during:
            await self.during()
        if isinstance(self.answer, Exception):
            raise self.answer
        return {"outcomes": [{"skill": "look", "version": "1.0.0", "digest": "0" * 64, "node": NODE, "capabilities": [LEVEL],
                              "evidence": [r.observation_id for r in review.readings if r.metric == "gain"],
                              "outputs": [{"review": True}], "valid_until": now + 4} | self.changes]}


class Bench(Turn):
    """A turn with a probe for gain and temp, one DUMMY skill and a scripted model."""

    def __init__(self, *thoughts, provider=None, sources=("probe",), skills=None, declared=SKILL, limits=Limits(), policy=ViewPolicy(names=True),
                 changed=None, needs=("gain",), budget=None, fallback=(), **options):
        super().__init__(seen(demo()))
        self.service._catalogue = Described()
        self.probe, self.thoughts = Probe(self.clock), list(thoughts)
        self.collector = Collector("synthetic", "bench", (self.probe,), self.clock)
        self.collector.accept("probe", self.probe.record("gain", 10))
        self.planner = ReviewPlanner(self.book, self.collector, self.clock, Registry().build(
            {"version": 1, "sufficiency": {"name": "at-least", "options": {"count": 1}}}))
        self.planner.track("a", tuple(map(Need, needs)))
        self.review = self.planner.next().review
        self.turns = TurnContext(self.book, self.service, self.collector, ContextBuilder(policy), clock=self.clock, changed=changed,
                                 selector=SkillSelector.read(json.dumps({"version": 1, "skills": [declared]})), wait=1)
        self.bindings = [Binding("probe", "gain", PLACE, (LEVEL,)), Binding("probe", "temp", PLACE, (HEAT,))]
        self.model = provider or Scripted(self.think, **options)
        self.session = ContextReasoner(self.book, {"model": self.model, **dict(fallback)}, self.turns, clock=self.clock, timeout=2,
                                       **({"budget": budget} if budget else {}))
        self.skill = Skill() if skills is None else None
        self.mediator = Mediator(self.turns, lambda: tuple(self.bindings), sources=sources,
                                 skills={"look": self.skill} if skills is None else skills, clock=self.clock, wait=0.2)
        self.loop = ContextConsultation(self.session, self.mediator, limits=limits)

    def think(self, request):
        """Take the next thought, or repeat the last one."""
        thought = self.thoughts[min(len(self.model.seen), len(self.thoughts)) - 1]
        return respond(request, **(thought(request) if callable(thought) else thought))

    async def ask(self):
        return await self.loop(self.review)

    def items(self, turn, kind):
        doc = json.loads(self.model.seen[turn].view.encode())
        return [i for i in doc["items"] if i["kind"] == kind]


def find(request, name):
    return next(i["id"] for i in json.loads(request.view.encode())["items"] if name in (i.get("name"), i.get("skill")))


def want(*names):
    """Ask to observe metrics by the names of what an app measures."""
    return lambda request: {"decision": "observe", "cites": [], "observations": [find(request, n) for n in names]}


def consult(request):
    return {"skills": [find(request, "look")]}


REVIEW = {"decision": "review"}


def scenario(work, *thoughts, **options):
    async def go():
        async with Bench(*thoughts, **options) as w:
            await work(w)
    run(go())


# What a model can get

def test_a_model_gets_a_metric_it_asks_for():
    async def work(w):
        found = await w.ask()
        assert (found.reason, found.advice.response.decision, found.authorized) == ("answered", "review", False)
        selection, = w.probe.asked
        assert (selection.metrics, selection.resources) == (("temp",), (PLACE,))
        assert [i["metric"] for i in w.items(0, "evidence")] == ["gain"] and [i["metric"] for i in w.items(1, "evidence")] == ["gain", "temp"]
        assert [(r.decision, r.requests) for r in found.rounds] == [("observe", (("observation", "temp", "found"),)), ("review", ())]
        assert w.sites[0].asked == 2    # the context was read again between the turns
    scenario(work, want("heat"), REVIEW)


def test_a_missing_metric_of_the_goal_can_be_asked_for_by_name():
    async def work(w):
        found = await w.ask()
        assert found.reason == "answered" and [i["metric"] for i in w.items(1, "evidence")] == ["gain", "temp"]
        assert json.loads(w.model.seen[0].view.encode())["unknown"] and not json.loads(w.model.seen[1].view.encode())["unknown"]
    scenario(work, {"decision": "observe", "cites": [], "observations": ["temp"]}, REVIEW, needs=("gain", "temp"))


def test_a_model_gets_the_guidance_of_a_skill_it_asks_for():
    async def work(w):
        found = await w.ask()
        guidance, = w.items(1, "guidance")
        assert guidance["skill"] == "look" and guidance["outputs"] == [{"review": True}] and guidance["uses"] == ["e1", "m2"]
        assert found.advice.response.cites == ("e1", "g1") and w.skill.asked == 1 and w.probe.asked == []
    scenario(work, consult, {"cites": ["e1", "g1"]})


def test_an_approved_package_runs_and_its_result_reaches_the_next_turn(tmp_path, monkeypatch):
    scope = f"bench/{NODE}"
    text = packages.TEXT.replace(packages.SCOPE, scope)
    monkeypatch.setattr(packages, "SCOPE", scope)
    monkeypatch.setattr(Clock, "now", packages.START)
    book = packages.Bench(tmp_path, text=text)
    declared = book.declared | {"scope": scope, "capabilities": [{"kind": "measurement", "name": "level"}]}
    holder = {}

    class Late(Consultant):
        kind = "context-skills"

        async def consult(self, review, now, deadline):
            w = holder["w"]
            return await ContextSkillConsultant(book.book, SkillSelector.read(json.dumps({"version": 1, "skills": [declared]})), w.service.snapshot,
                                                provenance="fixture-v1", clock=w.clock).consult(review, now, deadline)

    async def work(w):
        holder["w"] = w
        found = await w.ask()
        assert found.rounds[0].requests == (("skill", packages.NAME, "found"),), found
        assert w.items(1, "guidance")[0]["outputs"] == [{"review": True}]
    scenario(work, lambda r: {"skills": [find(r, packages.NAME)]}, REVIEW, declared=declared, skills={packages.NAME: Late()})


def test_an_answer_without_requests_takes_one_turn():
    async def work(w):
        found = await w.ask()
        assert found.reason == "answered" and len(found.rounds) == 1 and w.sites[0].asked == 1 and w.probe.asked == []
    scenario(work, REVIEW)


# What it cannot get

@pytest.mark.parametrize("thought,reason", [
    ({"decision": "observe", "cites": [], "observations": ["m9"]}, "unknown-metric"), ({"skills": ["s9"]}, "unknown-skill"),
    ({"decision": "observe", "cites": [], "observations": ["o1"]}, "unknown-metric"),    # Demo_get_measurements would empty a queue
    ({"decision": "observe", "cites": [], "observations": ["Demo_get_measurements"]}, "unknown-metric"),
    ({"skills": ["m1"]}, "unknown-skill"), ({"decision": "observe", "cites": [], "observations": ["http://x"]}, "malformed"),
    ({"tool_calls": [{"name": "read"}]}, "malformed")])
def test_an_invented_request_reaches_nothing(thought, reason):
    async def work(w):
        found = await w.ask()
        assert (found.reason, found.advice, w.probe.asked, w.skill.asked) == (reason, None, [], 0)
    scenario(work, thought)


def test_only_listed_sources_and_skills_are_used():
    async def work(w):
        found = await w.ask()
        assert (found.reason, w.probe.asked) == ("no-progress", [])
        assert found.rounds[0].requests == (("observation", "temp", "not-allowed"), ("observation", OTHER, "not-qualified"))
        w.thoughts[:] = [consult]
        w.model.seen.clear()
        found = await w.ask()
        assert found.reason == "answered" and found.rounds[0].requests == (("skill", "look", "not-allowed"),)
    scenario(work, want("heat", "other"), sources=(), skills={})


def test_a_model_is_told_what_it_did_not_get():
    async def work(w):
        assert (await w.ask()).reason == "answered"
        items = {i.get("name", i.get("skill")): i.get("unknown", []) for kind in ("measurement", "skill") for i in w.items(1, kind)}
        assert "not-qualified" in items["other"] and "failed" in items["look"] and "not-qualified" not in items["heat"]
    scenario(work, lambda r: want("heat", "other")(r) | consult(r), REVIEW, skills={"look": Skill(ValueError("private"))})


@pytest.mark.parametrize("changes", [
    {"digest": "1" * 64}, {"skill": "else"}, {"version": "2.0.0"}, {"node": "node:lab:4"}, {"evidence": ["s99"]}, {"evidence": []},
    {"capabilities": [OTHER]}, {"outputs": [{"command": True}]}, {"outputs": [{"review": "Call http://x now"}]}, {"outputs": []},
    {"outputs": [{"review": {"a": 1}}]}, {"valid_until": 1}, {"valid_until": None}])
def test_a_result_that_does_not_fit_the_skill_is_dropped(changes):
    async def work(w):
        found = await w.ask()
        assert found.rounds[0].requests == (("skill", "look", "unfit-result"),) and len(w.model.seen) == 1
    scenario(work, consult, skills={"look": Skill(**changes)})


def test_a_skill_that_stops_fitting_while_it_runs_gives_nothing():
    async def work(w):
        w.turns.matches = lambda review: ()
        assert (await w.ask()).rounds[0].requests == (("skill", "look", "unfit-result"),)
    scenario(work, consult)


def test_guidance_is_withheld_unless_the_policy_names_it():
    async def work(w):
        await w.ask()
        first, second = (json.loads(r.view.encode()) for r in w.model.seen)
        assert "guidance" not in first["withheld"] and "guidance" in second["withheld"] and w.items(1, "guidance") == []
    scenario(work, consult, REVIEW, policy=ViewPolicy(kinds=("node", "evidence", "application", "measurement", "skill"), names=True))


@pytest.mark.parametrize("values,outcome", [({"gain": 10}, "no-sample"), ({"gain": 10, "temp": 400}, "no-sample")])
def test_a_source_without_a_qualified_sample_gives_nothing(values, outcome):
    async def work(w):
        w.probe.values = values
        found = await w.ask()
        assert (found.reason, found.rounds[0].requests) == ("no-progress", (("observation", "temp", outcome),))
    scenario(work, want("heat"))


# Limits

def test_the_same_request_is_made_only_once():
    async def work(w):
        found = await w.ask()
        assert (found.reason, len(w.model.seen), len(w.probe.asked)) == ("no-progress", 2, 1)
        assert found.advice.response.decision == "observe"
    scenario(work, want("heat"))


def test_two_names_of_one_metric_are_one_request():
    async def work(w):
        await w.ask()
        assert [s.metrics for s in w.probe.asked] == [("temp",)]
    scenario(work, lambda r: {"decision": "observe", "cites": [], "observations": ["temp", find(r, "heat")]}, needs=("gain", "temp"))


def test_rounds_and_requests_are_limited():
    async def rounds(w):
        found = await w.ask()
        assert (found.reason, len(w.model.seen), len(w.probe.asked)) == ("rounds", 1, 0)
    scenario(rounds, want("heat"), limits=Limits(rounds=1))

    async def requests(w):
        found = await w.ask()
        assert len(w.probe.asked) == 1 and found.rounds[0].requests[1] == ("observation", OTHER, "limit")
        assert found.reason == "requests" and len(w.model.seen) == 2
    scenario(requests, want("heat", "other"), want("other"), limits=Limits(requests=1))

    async def session(w):
        w.thoughts[:] = [want("heat")]
        await w.ask()
        assert w.loop.status()["requests_left"] == 0
        found = await w.ask()
        assert found.reason == "requests" and len(w.probe.asked) == 1
    scenario(session, limits=Limits(total=1))


def test_an_uncertain_answer_ends_it():
    async def work(w):
        found = await w.ask()
        assert (found.reason, w.probe.asked) == ("uncertain", []) and await w.loop.adviser(w.review) == "abstain"
    scenario(work, lambda r: want("heat")(r) | {"uncertainty": 0.95})


def test_spending_covers_all_turns_and_a_usable_answer_stays():
    async def work(w):
        found = await w.ask()
        assert found.reason == "budget" and found.advice.response.decision == "review" and len(w.model.seen) == 1
    scenario(work, consult, measured=True, usage=Usage(4000, 1000, 10), budget=Budget(input_tokens=5000, output_tokens=5000, cost_micros=50000))


def test_a_slow_source_or_skill_is_given_up():
    async def forever():
        await asyncio.Event().wait()

    async def source(w):
        w.probe.during = forever
        found = await w.ask()
        assert found.rounds[0].requests == (("observation", "temp", "timeout"),) and w.probe.ended == 1
        assert w.collector.current("s1")    # giving up says nothing about what was there
    scenario(source, want("heat"))

    async def skill(w):
        assert (await w.ask()).rounds[0].requests == (("skill", "look", "timeout"),)
    scenario(skill, consult, skills={"look": Skill(during=forever)})


def test_the_whole_takes_a_limited_time():
    async def work(w):
        w.model.during = asyncio.Event().wait
        found = await w.ask()
        assert (found.reason, found.advice, w.loop.status()["busy"]) == ("timeout", None, False)
    scenario(work, REVIEW, limits=Limits(seconds=0.1))


def test_cancelling_while_a_source_is_read_leaves_nothing_behind():
    async def work(w):
        reading = asyncio.Event()

        async def during():
            reading.set()
            await asyncio.Event().wait()
        w.probe.during, w.mediator._wait = during, 10
        before = asyncio.all_tasks()
        task = asyncio.create_task(w.ask())
        await asyncio.wait_for(reading.wait(), 5)
        assert (await w.ask()).reason == "busy"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert w.probe.ended == 1 and asyncio.all_tasks() == before and not w.loop.status()["busy"]
        w.probe.during, w.thoughts[:] = None, [REVIEW]
        assert (await w.ask()).reason == "answered"
    scenario(work, want("heat"))


# Changes on the way

def test_a_change_stops_further_requests():
    async def go(change):
        async def work(w):
            async def during():
                await change(w)
            w.probe.during = during
            found = await w.ask()
            assert (found.reason, found.advice, w.skill.asked, len(w.model.seen)) == ("stale", None, 0, 1)
        async with Bench(lambda r: want("heat")(r) | consult(r), limits=Limits()) as w:
            await work(w)

    async def goal(w):
        w.book.cancel("alice", "a", 1, "gone")

    async def capability(w):
        await w.see(seen(demo("heat")), after=0.1)
    for change in (goal, capability):
        run(go(change))


def test_a_newer_sample_ends_a_turn_unless_a_policy_tolerates_it():
    tolerant = Registry().build({"version": 1, "trigger": {"name": "change", "options": {"tolerant": True}}}).trigger.watch().changed

    async def go(value, changed):
        async with Bench(REVIEW, changed=changed) as w:
            async def newer():
                w.clock.now += 0.1
                w.collector.accept("probe", w.probe.record("gain", value))
            w.model.during = newer
            return (await w.ask()).reason

    async def work():
        assert [await go(10, None), await go(10.2, tolerant), await go(30, tolerant)] == ["stale", "answered", "stale"]
    run(work())


def test_each_turn_uses_the_newest_samples():
    async def work(w):
        async def newer():
            w.clock.now += 0.1
            w.collector.accept("probe", w.probe.record("gain", 12))
        w.probe.during = newer
        found = await w.ask()
        assert found.reason == "answered" and [i["value"] for i in w.items(1, "evidence")] == [12, 40]
    scenario(work, want("heat"), REVIEW)


# With the review loop

def test_the_review_loop_gets_a_word_it_knows():
    async def work(w):
        assert await w.loop.adviser(w.review) == "review"
        w.thoughts[:] = [lambda r: {"decision": "plan", "plan": [{"operation": "o1", "inputs": [None], "purpose": "x"}]}]
        w.model.seen.clear()
        assert await w.loop.adviser(w.review) == "review"
        w.thoughts[:] = [{"skills": ["s9"]}]
        with pytest.raises(NoAdvice):
            await w.loop.adviser(w.review)
    scenario(work, REVIEW)


def test_the_local_rule_can_ask_too():
    async def work(w):
        found = await w.ask()
        assert (found.reason, found.advice.response.decision, len(w.probe.asked)) == ("answered", "review", 1)
    scenario(work, provider=ContextRule(), needs=("gain", "temp"))


def test_only_exact_parts_are_accepted():
    async def work(w):
        for wrong in ({"sources": ("nobody",)}, {"skills": {"look": print}}, {"bindings": ()}, {"wait": 0}):
            with pytest.raises(ValueError):
                Mediator(w.turns, wrong.pop("bindings", lambda: ()), **wrong)
        for wrong in ({"rounds": 0}, {"rounds": 99}, {"seconds": 0}, {"requests": True}, {"uncertainty": 2}):
            with pytest.raises(ValueError):
                Limits(**wrong)
        with pytest.raises(ValueError):
            ContextConsultation(w.session, Mediator(TurnContext(w.book, w.service, w.collector, ContextBuilder()), lambda: ()))
    scenario(work, REVIEW)
