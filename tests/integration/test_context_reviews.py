"""The review loop with the network context: from a goal to what came of it. DUMMY data only, and nothing is ever sent."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import wraps
import json
import subprocess
import sys
import time

import pytest

from agentic_orchestrator.context.discovery import App, Tool
from agentic_orchestrator.context.semantics import SemanticCatalogue
from agentic_orchestrator.context.service import Limits, NetworkContextService
from agentic_orchestrator.context_example import prepare as example
from agentic_orchestrator.context_example.main import SKILLS
from agentic_orchestrator.context_example.model import answer
from agentic_orchestrator.goal_lifecycle.goals import GoalBook, Proposal
from agentic_orchestrator.observation.metrics import MetricObservation, NoSample
from agentic_orchestrator.observation.sources import SourceRegistry
from agentic_orchestrator.reasoning.planner import Review
from agentic_orchestrator.reasoning.reasoner import NoAdvice, NoReply, Reply, Usage
from agentic_orchestrator.reasoning.context_reasoner import ContextProvider
from agentic_orchestrator.runtime import context_reviews as cr
from agentic_orchestrator.runtime.coordinator import ADVISERS, configure as coordinate
from test_context_bindings import app
from test_context_refresh import DOWN, Site, seen
from test_context_service import Server, config, finish, save, world
from test_coordinator import document as plain, eventually, inspect
from test_decision_records import Local
from test_operator_intake import client, entry, launch, write

FLOW, HEAT = example.FLOW, example.HEAT
VALUES = {("94", "gain"): 60, ("94", "queue"): 7, ("95", "gain"): 55, ("95", "queue"): 4, ("96", "warmth"): 21}
QUICK = {"pause": 0.05, "gap": 0.01, "poll": 0.1, "timeout": 5, "retry": 0.1}


def schema(high=100):
    return json.dumps({"properties": {
        "action": {"type": "string", "description": "ID of the approved action"},
        "expires_at": {"type": "number", "description": "Unix time in seconds"},
        "node_id": {"type": "integer", "enum": [94, 95]}, "gain": {"type": "number", "minimum": 0, "maximum": high}},
        "required": ["action", "expires_at", "node_id", "gain"], "type": "object"}, sort_keys=True, separators=(",", ":"))


def flow(high=100, state="running", **more):
    found = app("FlowDemo", state, n94=("gain", "queue"), n95=("gain", "queue"))
    tools = (*found.tools, Tool("FlowDemo_set_gain_once", "agent_controlled", schema(high)))
    return seen(App(found.name, found.state, found.reads, found.controls, tools), name="flow", **more)


def heat(*apps, **more):
    return seen(*(apps or (app("HeatDemo", n96=("warmth",)),)), name="heat", **more)


AWAY = seen(gaps=("connection",), run=None, status="unavailable", name="heat")


class Plant:
    """The DUMMY nodes behind the controllers. A sample keeps its identity until the next tick."""

    def __init__(self):
        self.values, self.ticks, self.at, self.reads, self.origins = dict(VALUES), 1, time.time(), [], set()

    def tick(self, **changes):
        self.values |= {tuple(k.split("_")[1:]): v for k, v in changes.items()}
        self.ticks, self.at = self.ticks + 1, time.time()

    def source(self, source, options, clock):
        self.origins.add(options["origin"])
        plant = self

        class Meter:
            closed = False

            async def discover(self): return source.metrics
            async def health(self): raise AssertionError("not needed")
            async def close(self): self.closed = True

            async def read(self, selection):
                plant.reads.append((source.source_id, selection.metrics))
                found = []
                for metric in source.metrics:
                    for place in source.resources:
                        value = plant.values.get((place.node, options["fields"][metric.key]))
                        if metric.key not in (selection.metrics or (metric.key,)) or place not in (selection.resources or (place,)):
                            continue
                        found.append(NoSample("unknown", source.source_id, metric.key, place, "no-sample", clock()) if value is None else
                                     MetricObservation(f"{source.source_id}-{place.node}-{metric.key}-{plant.ticks}", source.source_id,
                                                       "dummy", "synthetic", "lab", place.node, place.resource, metric.key,
                                                       metric.unit, value, plant.at, plant.at, plant.at + metric.max_age))
                return tuple(found)
        meter = Meter()
        meter.source = source
        return meter


class Model(ContextProvider):
    """The DUMMY model of the example, asked without a network."""

    external = True

    def __init__(self):
        self.seen, self.during, self.down, self.usage = [], None, False, Usage(900, 90, 0)

    async def complete(self, request):
        view = json.loads(request.view.encode())
        self.seen.append(view)
        if self.during:
            await self.during(len(self.seen))
        if self.down:
            raise NoReply("unreachable", sent=False)
        return Reply(json.dumps(answer(view) | {
            "schema": "reasoning-response/2", "request_id": request.request_id, "goal": request.view.goal,
            "revision": request.view.revision, "generation": request.view.generation}), self.usage)


class Rig:
    """The files of the example with stand-ins for the controllers, the model and the reviewer's process.

    The nodes report again and again. A sample that comes during a review rightly ends its admission, so a
    test that needs an admitted review takes beat=False. Then there is one sample until the test calls tick().
    """

    def __init__(self, folder, *found, change=None, allowed=None, clock=time.time, skills=SKILLS, make=True, beat=True):
        self.beats = beat
        self.folder, self.plant, self.model, self.lines, self.clock = folder, Plant(), Model(), [], clock
        self.files = {k.split("/")[1].split(".")[0]: deepcopy(v) for k, v in example.documents("t" * 40, ("http://a",) * 3).items()}
        self.loop_doc, self.doc = self.files["coordinator"], self.files["reviews"]
        self.loop_doc |= {"limits": dict(QUICK), "assurance": {"type": "local"}}
        self.doc["limits"] |= {"every": 0.05, "seconds": 3}
        self.loop_doc["journal"]["path"], self.doc["feedback"]["path"] = str(folder / "journal"), str(folder / "feedback")
        for name in ("journal", "feedback"):
            (folder / name).mkdir(exist_ok=True)
        if change:
            change(self)
        self.calendar = lambda: datetime.fromtimestamp(self.clock(), timezone.utc)
        self.sites = [Site(clock, f, f.controller.name) for f in (found or (flow(), heat()))]
        for site in self.sites:
            self.place(site)
        catalogue = SemanticCatalogue.build(example.domains(), [
            (example.encode(self.files[f"{n}-profile"]), example.hashlib.sha256(example.encode(self.files[f"{n}-profile"])).hexdigest())
            for n in example.NODES])
        self.context = NetworkContextService(self.sites, catalogue, environment=("synthetic", "lab"), clock=clock, chance=lambda: 0.0,
                                             limits=Limits(attempts=3, retry=0.05, every=1000, most=1000))
        self.book = GoalBook(self.calendar, {"alice": ("operator", {("lab", p) for p in example.PLACES})})
        self.reviewer = Local(allowed or self.files["rules"], clock=clock)
        self.parts = cr.configure(self.doc, self.loop_doc, self.book, self.context, clock=clock, skills=skills, make=self.plant.source if make else None,
                                  providers=lambda registry: registry.register("dummy-model", lambda: self.model))
        self.loop = coordinate(self.loop_doc, self.book, clock=clock, log=self.lines.append, sources=SourceRegistry({"rest": self.plant.source}),
                               advisers={**ADVISERS, "context": self.parts}, assurance={"local": lambda: self.reviewer}, observer=self.parts)

    @staticmethod
    def place(site):
        """The shared answers are made for another environment."""
        site.now = replace(site.now, controller=replace(site.now.controller, environment_id="lab"))

    def goal(self, key="g1", place=FLOW, **changes):
        now = self.calendar()
        self.book.create("alice", Proposal(key, "alice", "operator", "lab", place, "Private words", (), 1, 50, 60, now,
                                           now + timedelta(hours=1), *["operator-draft-1"] * 3, "active"), f"create-{key}")

    async def see(self, *found):
        """Let the controllers answer something new, and wait until the context knows."""
        for site, now in zip(self.sites, found):
            site.now = now
            self.place(site)
        await self.context.renewed()

    @property
    def results(self):
        return self.loop.status()["results"]

    async def until(self, check, seconds=8):
        end = time.monotonic() + seconds
        while not (found := check()):
            assert time.monotonic() < end, json.dumps([self.results[-3:], self.parts.status(), self.context.status()], default=str)
            assert not any(t.done() for t in self.tasks), self.tasks
            await asyncio.sleep(0.01)
        return found

    async def result(self, goal="g1", reason="proposed", check=lambda r: True):
        return (await self.until(lambda: [r for r in self.results if (r["goal"], r["reason"]) == (goal, reason) and check(r)]))[-1]

    async def __aenter__(self):
        self.others = asyncio.all_tasks()
        self.tasks = [asyncio.create_task(part.run()) for part in (self.context, self.parts, self.loop)]
        self.beat = asyncio.create_task(self._beat())
        await asyncio.wait_for(self.context.first(), 5)
        if not self.beats:
            await self.still()
        return self

    async def still(self):
        """Stop the reports after one more. Only a sample that is newer than the readers counts."""
        self.beat.cancel()
        await self.until(lambda: self.parts.status()["bound"] == 5)
        self.plant.tick()

    async def newer(self):
        """Let the nodes report again, and wait until the loop has read it."""
        self.plant.tick()
        name = f"flow-meter-94-gain-{self.plant.ticks}"
        await self.until(lambda: name in {getattr(r, "observation_id", None) for r in self.loop._collector.shown})

    async def _beat(self):
        """Nodes report again and again, mostly the same."""
        while True:
            await asyncio.sleep(0.2)
            self.plant.tick()

    async def __aexit__(self, *_):
        self.beat.cancel()
        began = time.monotonic()
        for task in self.tasks:
            task.cancel()
        await asyncio.wait(self.tasks, timeout=5)
        assert all(t.cancelled() for t in self.tasks) and time.monotonic() - began < 3
        await asyncio.sleep(0.01)
        assert asyncio.all_tasks() <= self.others


def scenario(test):
    @wraps(test)
    def wrapped(tmp_path, *args, **kwargs):
        asyncio.run(asyncio.wait_for(test(tmp_path, *args, **kwargs), 30))
    wrapped.__signature__ = __import__("inspect").signature(test)
    return wrapped


# The whole way

@scenario
async def test_a_goal_leads_to_a_reviewed_recommendation_and_what_came_of_it(tmp_path):
    async with Rig(tmp_path, beat=False) as w:
        w.goal()
        entry = await w.result()
        found = entry["context"]
        assert (found["reason"], [r["decision"] for r in found["rounds"]]) == ("answered", ["observe", "plan"])
        assert sorted(tuple(r) for r in found["rounds"][0]["requests"]) == [
            ("observation", "queue", "found"), ("skill", "dummy-gain-check", "found")]
        first, second = w.model.seen
        assert {"skill", "correlation", "relation"} <= {i["kind"] for i in first["items"]}
        assert "guidance" in {i["kind"] for i in second["items"]}
        assert sum(i["kind"] == "evidence" for i in second["items"]) == 1 + sum(i["kind"] == "evidence" for i in first["items"])
        one, = found["recommendations"]
        row = one["recommendation"]
        assert (row["status"], row["action"], row["parameters"], row["authorized"]) == ("linked", "set-gain-94", [["gain", 50]], False)
        assert one["request"] == entry["action"] and one["authorized"] is False
        assert entry["decision"]["verdict"] == "admit" and found["noted"] == "accepted"
        told, = w.parts.feedback.history(w.context.snapshot())
        assert (told.episode.run, told.episode.action, told.outcome, told.stands) == (entry["run"], "set-gain-94", "unknown", True)
        assert dict(told.episode.skills).keys() == {"dummy-gain-check"}


@scenario
async def test_the_log_has_no_words_values_or_addresses(tmp_path):
    async with Rig(tmp_path, beat=False) as w:
        w.goal()
        await w.result()
        line = next(json.loads(x) for x in w.lines if '"proposed"' in x)
        assert line["context"] == {"reason": "answered", "decision": "plan", "noted": "accepted", "recommendations": [
            {"id": w.results[-1]["context"]["recommendations"][0]["recommendation"]["id"], "status": "linked", "reason": None}]}
        text = "".join(w.lines)
        assert not any(word in text for word in ("Private", "DUMMY", "http", "FlowDemo", "queue", '"value"'))
        asked = json.dumps(w.model.seen)
        assert not any(word in asked for word in ("Private", "http", "FlowDemo", "HeatDemo", "node:flow", "alice"))


@scenario
async def test_the_reviewer_and_the_desk_see_the_readings_of_the_loop_only(tmp_path):
    async with Rig(tmp_path, beat=False) as w:
        w.goal()
        entry = await w.result()
        assert all(ref.startswith("flow-meter-") for ref in entry["evidence"] + [ref for ref, _ in entry["action"]["evidence"]])
        assert "context" not in json.dumps(w.reviewer.seen)
        assert {name for name, _ in w.plant.reads} == {"flow-meter", "heat-meter", "flow-context", "heat-context"}


@scenario
async def test_what_came_of_it_reaches_a_later_turn_as_history(tmp_path):
    async with Rig(tmp_path, beat=False) as w:
        w.goal()
        run = (await w.result())["run"]
        w.plant.tick(v_94_gain=50)
        reading = await w.until(lambda: next((r for r in w.loop._collector.shown if getattr(r, "value", None) == 50), None))
        assert w.parts.journal.observe(run, reading, run) == "accepted"
        told, = w.parts.feedback.history(w.context.snapshot())
        assert told.outcome == "satisfied"
        await w.result(check=lambda r: r["run"] != run)
        assert "history" in {i["kind"] for i in w.model.seen[-1]["items"]}


@pytest.mark.parametrize("moment, verdict, reason", [("answer", "abstain", "evidence"), ("review", "deny", "superseded")])
@scenario
async def test_a_newer_sample_during_a_review_ends_its_admission(tmp_path, moment, verdict, reason):
    # The wait below must not become a timeout of the reviewer.
    async with Rig(tmp_path, change=lambda rig: rig.loop_doc["limits"].update(assure=5), beat=False) as w:
        async def during(turn):
            if turn == 2:
                await w.newer()

        async def wait():
            w.reviewer.wait = None
            await w.newer()
        if moment == "answer":
            w.model.during = during
        else:
            w.reviewer.wait = wait
        w.goal()
        entry = await w.result()
        assert (entry["decision"]["verdict"], entry["decision"]["reason"]) == (verdict, reason)
        assert entry["decision"]["authorized"] is False and "action" not in entry
        one, = entry["context"]["recommendations"]
        assert (one["request"], one["reason"], one["authorized"]) == (None, "no-request", False)
        w.plant.tick(v_94_gain=80)    # a real change is reviewed again, now without a newer sample
        later = await w.result(check=lambda r: r["run"] != entry["run"])
        assert later["decision"]["verdict"] == "admit" and later["action"]


# The network changes

@scenario
async def test_an_app_that_appears_later_is_used_without_a_new_configuration(tmp_path):
    def absent(rig):
        del rig.plant.values["96", "warmth"]
    async with Rig(tmp_path, flow(), AWAY, change=absent) as w:
        w.goal("late", HEAT)
        await asyncio.sleep(0.3)
        assert w.model.seen == [] and not [r for r in w.results if r["reason"] == "proposed"]
        assert w.parts.status()["unbound"]
        w.plant.tick(v_96_warmth=21)
        await w.see(flow(), heat())
        entry = await w.result("late")
        assert entry["context"]["reason"] == "answered" and w.parts.status()["unbound"] == []
        kinds = {i["kind"] for i in w.model.seen[-1]["items"]}
        assert "relation" not in kinds and "recommendations" not in entry["context"]


@scenario
async def test_an_unknown_topology_stays_unknown(tmp_path):
    async with Rig(tmp_path) as w:
        w.goal("warm", HEAT)
        entry = await w.result("warm")
        view = w.model.seen[-1]
        links = [i for i in view["items"] if i["kind"] == "correlation"]
        assert not [i for i in links if i.get("status") == "matched"]
        assert "96" not in json.dumps([i for i in view["items"] if i["kind"] == "relation"]) and entry["context"]["reason"] in ("answered", "no-progress")


@scenario
async def test_a_changed_schema_ends_the_recommendation_and_is_not_linked_again(tmp_path):
    async with Rig(tmp_path) as w:
        w.goal()
        await w.result()
        assert [r["reason"] for r in w.parts.status()["open"]] == [None]
        await w.see(flow(high=90), heat())
        assert [r["reason"] for r in w.parts.status()["open"]] == ["context-changed"]
        w.goal("again")
        row, = (await w.result("again"))["context"]["recommendations"]
        assert (row["recommendation"]["status"], row["recommendation"]["reason"], row["request"]) == ("advisory", "changed-schema", None)


@scenario
async def test_an_answer_about_a_network_that_has_changed_is_dropped(tmp_path):
    async with Rig(tmp_path) as w:
        async def during(turn):
            if turn == 2:
                await w.see(flow(high=90), heat())
        w.model.during = during
        w.goal()
        failed = await w.result(reason="failed")
        assert failed["context"]["reason"] in ("context-changed", "stale") and "recommendations" not in failed["context"]
        assert "run" not in failed and "action" not in failed
        entry = await w.result()    # it is asked again
        assert entry["context"]["recommendations"][0]["recommendation"]["reason"] == "changed-schema"


@scenario
async def test_only_the_controllers_of_the_loop_are_read(tmp_path):
    async with Rig(tmp_path, make=False) as w:
        await w.until(lambda: w.parts.status()["bound"] == 5)
        moved = flow(run="run-2")
        moved = replace(moved, controller=replace(moved.controller, origin="http://elsewhere"))
        await w.see(moved, heat())
        await w.until(lambda: w.parts.status()["state"] == "failed")
        w.goal()
        assert (await w.result(reason="failed"))["context"] == {"reason": "no-evidence"} and w.model.seen == []


# Failures and limits

@scenario
async def test_without_a_model_the_rule_answers(tmp_path):
    async with Rig(tmp_path) as w:
        w.model.down = True
        w.goal()
        found = (await w.result())["context"]
        assert {r["provider"] for r in found["rounds"]} == {"deterministic"} and "recommendations" not in found


@scenario
async def test_without_a_context_there_is_no_advice_and_no_guess(tmp_path):
    async with Rig(tmp_path, seen(gaps=("connection",), run=None, status="unavailable", name="flow"), AWAY) as w:
        w.goal()
        entry = await w.result(reason="failed")
        assert entry["context"] == {"reason": "no-context"} and w.model.seen == [] and w.parts.status()["state"] == "waiting"


@scenario
async def test_only_the_next_observation_can_take_the_result_of_the_same_review(tmp_path):
    adviser = Rig(tmp_path).parts  # before the first context is available
    review = Review("g1", 1, "goal", "synthetic", "lab", time.time(), ())
    unanswered = ({"reason": "unanswered"},) * 2

    with pytest.raises(NoAdvice, match="no-context"):
        await adviser(review)
    assert adviser.observe(review) == ({"reason": "no-context"},) * 2
    assert adviser.observe(review) == unanswered

    with pytest.raises(NoAdvice, match="no-context"):
        await adviser(review)
    assert adviser.observe(replace(review)) == unanswered
    assert adviser.observe(review) == unanswered


@scenario
async def test_a_feedback_store_that_fails_changes_no_review(tmp_path):
    async with Rig(tmp_path, change=lambda rig: rig.doc["feedback"].update(history=False), beat=False) as w:
        (tmp_path / "feedback").rename(tmp_path / "gone")
        w.goal()
        entry = await w.result(check=lambda r: "noted" in r["context"])
        assert entry["context"]["noted"] == "failed" and entry["decision"]["verdict"] == "admit" and entry["action"]
        assert w.parts.status()["feedback"] == {"available": False}
        (tmp_path / "gone").rename(tmp_path / "feedback")


@scenario
async def test_the_reviewer_has_the_last_word(tmp_path):
    allowed = example.rules()
    allowed["rules"][0]["limits"][0]["high"] = 40
    async with Rig(tmp_path, allowed=allowed, beat=False) as w:
        w.goal()
        entry = await w.result()
        assert entry["decision"]["verdict"] != "admit" and "action" not in entry
        one, = entry["context"]["recommendations"]
        assert (one["request"], one["reason"], one["recommendation"]["status"]) == (None, "no-request", "linked")


@scenario
async def test_a_source_that_is_not_released_is_not_read_on_request(tmp_path):
    def change(rig):
        rig.doc["request"] = []
    async with Rig(tmp_path, change=change) as w:
        w.goal()
        found = (await w.result())["context"]
        assert ["observation", "queue", "not-allowed"] in [list(r) for r in found["rounds"][0]["requests"]]


@scenario
async def test_a_stop_ends_a_question_that_is_still_open(tmp_path):
    async with Rig(tmp_path) as w:
        begun = asyncio.Event()

        async def during(turn):
            begun.set()
            await asyncio.sleep(60)
        w.model.during = during
        w.goal()
        await asyncio.wait_for(begun.wait(), 5)


@scenario
async def test_a_restart_keeps_what_happened_but_no_recommendation(tmp_path):
    async with Rig(tmp_path) as w:
        w.goal()
        run = (await w.result())["run"]
    async with Rig(tmp_path) as w:
        assert [t.episode.run for t in w.parts.feedback.history()] == [run]
        assert w.parts.status()["open"] == [] and w.model.seen == []


@scenario
async def test_the_budget_outlives_every_change_of_the_network(tmp_path):
    def change(rig):
        rig.doc["reasoning"] |= {"allowance": {"input_tokens": 60000, "output_tokens": 1000, "cost_micros": 0},
                                 "budget": {"input_tokens": 200000, "output_tokens": 4000, "cost_micros": 0}}
        rig.loop_doc["policies"] = {"trigger": {"name": "period", "options": {"every": 0.1}}}
    async with Rig(tmp_path, change=change) as w:
        w.model.usage = Usage(50000, 900, 0)
        w.goal()
        for n in range(12):
            await w.see(flow(high=80 + n), heat())
            w.plant.tick()
            await asyncio.sleep(0.05)
        await w.still()    # with this trigger, every newer sample makes an answer stale
        await w.until(lambda: any(["dummy-model", "budget"] in r.get("context", {}).get("answer", {}).get("tried", []) for r in w.results))
        assert 1 <= len(w.model.seen) <= 4


@scenario
async def test_long_use_keeps_everything_bounded(tmp_path):
    def change(rig):
        rig.loop_doc["policies"] = {"trigger": {"name": "change", "options": {"low": 5, "high": 10, "debounce": 0.01, "tolerant": True}}}
        rig.loop_doc["journal"]["runs"], rig.doc["feedback"]["episodes"], rig.loop_doc["limits"]["results"] = 8, 8, 8
        rig.loop_doc["actions"]["lifetime"] = 1
    async with Rig(tmp_path, change=change) as w:
        for n in range(6):
            w.goal(f"g{n}")
        # Six seconds. A busy computer delays the ticks and the reviews alike, so it may take as many ticks.
        began = time.monotonic()
        for n in range(1, 201):
            if time.monotonic() - began >= 6 and len(w.model.seen) > 20:
                break
            w.plant.tick(v_94_gain=60 + 20 * (n % 2), v_95_gain=50 + n % 9)
            if n % 10 == 0:
                await w.see(flow(high=90 + n % 3), heat())
            await asyncio.sleep(0.03)
        status = w.parts.status()
        assert len(w.model.seen) > 20 and len(w.results) <= 8 and len(status["open"]) <= cr.SHOWN
        assert status["feedback"]["episodes"] <= 8 and len(json.dumps(status)) < 20000
        assert (tmp_path / "feedback" / "feedback.json").stat().st_size < 60000
        assert len(asyncio.all_tasks()) < 20


# Configuration

@pytest.mark.parametrize("change", [
    lambda r: r.doc.update(version=2), lambda r: r.doc.update(version=True), lambda r: r.doc.update(other=1),
    lambda r: r.doc.pop("rules"), lambda r: r.doc.pop("views"), lambda r: r.doc.update(partial=1),
    lambda r: r.doc.update(rules=[]), lambda r: r.doc.update(views={}), lambda r: r.doc.update(correlations={}),
    lambda r: r.doc.update(correlations=[]), lambda r: r.doc.update(skills={"version": 1, "skills": [1]}),
    lambda r: r.doc["skills"]["skills"][0].update(skill="another"), lambda r: r.doc.update(request=["flow-meter"]),
    lambda r: r.doc.update(request="flow-context"), lambda r: r.doc["reasoning"].update(provider={"name": "other"}),
    lambda r: r.doc["reasoning"].update(history=True), lambda r: r.doc.update(limits=[]), lambda r: r.doc["limits"].update(x=1),
    lambda r: r.doc["limits"].update(every=0), lambda r: r.doc["limits"].update(every=61), lambda r: r.doc["limits"].update(rounds=0),
    lambda r: r.doc["limits"].update(seconds=6), lambda r: r.doc.update(actions={}), lambda r: r.doc["feedback"].update(x=1),
    lambda r: r.doc["feedback"].update(history=1), lambda r: r.doc["feedback"].update(path="relative"),
    lambda r: r.doc["feedback"].update(path=str(r.folder / "none")), lambda r: r.loop_doc.pop("journal"),
    lambda r: r.doc["rules"]["readers"][0].update(resource="node:"), lambda r: r.doc["rules"]["readers"].pop(),
    lambda r: r.loop_doc["needs"][0].update(metrics=["queue2"]), lambda r: r.loop_doc.update(adviser="mock"),
    lambda r: r.loop_doc.pop("adviser")])
def test_a_wrong_configuration_is_refused(tmp_path, change):
    async def go():
        Rig(tmp_path)    # everything else is fine
        with pytest.raises((OSError, ValueError)):
            Rig(tmp_path, change=change)
    asyncio.run(go())


def test_only_the_rules_and_views_are_needed(tmp_path):
    def change(rig):
        for key in rig.doc.keys() - {"version", "rules", "views", "limits"}:
            del rig.doc[key]

    async def go():
        async with Rig(tmp_path, change=change) as w:
            w.goal()
            entry = await w.result()
            assert entry["context"] == {"reason": "no-progress" if entry["intent"] == "observe" else "answered",
                                        "rounds": [{"provider": "deterministic", "decision": "review", "requests": []}],
                                        "answer": entry["context"]["answer"]}
            assert "feedback" not in w.parts.status()
    asyncio.run(asyncio.wait_for(go(), 20))


# The service

def files(tmp_path, origin, **changes):
    """A context and a loop over the same DUMMY controller, which knows nothing of the example."""
    reader = {"source_id": "c", "controller": "lab", "producer": "dummy", "trusted_time": True, "options": {"sampled_on_send": True},
              "metrics": [{"key": "gain", "field": "gain", "type": "number", "unit": "dB"}]}
    loop = plain(adviser="context", limits={"pause": 0.1, "gap": 0.05, "poll": 0.1, "timeout": 5})
    loop["sources"][0]["source"]["resources"] = [{"node": "3", "resource": "node:lab:3"}]
    loop["needs"] = [{"resource": "node:lab:3", "metrics": ["gain"]}]
    reviews = {"version": 1, "rules": {"version": 1, "readers": [reader]}, "views": {"version": 1, "local": {}}, "limits": {"seconds": 3}}
    context = config(origin, environment={"type": "synthetic", "id": "lab"})
    return {"AGENTIC_NETWORK_CONTEXT": save(tmp_path / "context.json", context),
            "AGENTIC_GOAL_INTAKE": write(tmp_path / "operators.json", entry(resources=("node:lab:3",))),
            "AGENTIC_COORDINATOR": save(tmp_path / "loop.json", loop),
            "AGENTIC_CONTEXT_REVIEWS": save(tmp_path / "reviews.json", {**reviews, **changes}), "AGENTIC_INSPECTION": "true"}


def test_the_service_runs_the_loop_with_the_context_and_stops_cleanly(tmp_path):
    with Server(world()) as stub:
        process = launch(tmp_path, **files(tmp_path, stub.origin))
        try:
            eventually(lambda: inspect(process)["context"]["state"] in ("ready", "partial"))
            assert inspect(process)["reviews"]["context"]["state"] in ("waiting", "ready", "failed")
        finally:
            finish(process)
    assert {method for method, _ in stub.calls} == {"GET"}


def test_every_part_is_needed_and_nothing_is_guessed(tmp_path):
    full = files(tmp_path, "http://127.0.0.1:1")
    for missing, text in (("AGENTIC_NETWORK_CONTEXT", "AGENTIC_CONTEXT_REVIEWS needs"), ("AGENTIC_COORDINATOR", "AGENTIC_CONTEXT_REVIEWS needs"),
                          ("AGENTIC_CONTEXT_REVIEWS", "Invalid coordinator configuration")):
        process = launch(tmp_path, wait=False, **{k: v for k, v in full.items() if k != missing})
        out, err = process.communicate(timeout=10)
        assert (process.returncode, out) == (2, "") and text in err and "Traceback" not in err
    for path in ("relative.json", str(tmp_path / "none"), save(tmp_path / "bad.json", {"version": 2})):
        process = launch(tmp_path, wait=False, **full | {"AGENTIC_CONTEXT_REVIEWS": path})
        assert "Invalid coordinator configuration" in process.communicate(timeout=10)[1] and process.returncode == 2


def test_without_the_file_the_loop_and_its_results_are_as_before(tmp_path):
    env = files(tmp_path, "http://127.0.0.1:1")
    del env["AGENTIC_CONTEXT_REVIEWS"], env["AGENTIC_NETWORK_CONTEXT"]
    env["AGENTIC_COORDINATOR"] = save(tmp_path / "plain.json", plain())
    env["AGENTIC_GOAL_INTAKE"] = write(tmp_path / "o.json", entry())
    process = launch(tmp_path, **env)
    try:
        assert "context" not in inspect(process)["reviews"] and "context" not in inspect(process)
    finally:
        finish(process)
    code = ("import sys\nsys.path.insert(0, '.')\nfrom agentic_orchestrator.runtime import service, coordinator\n"
            "assert not [m for m in sys.modules if 'orchestrator.context' in m or 'context_' in m and 'orchestrator' in m]")
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0
