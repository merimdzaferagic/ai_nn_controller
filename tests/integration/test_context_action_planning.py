"""A plan becomes a recommendation that a person can review. DUMMY operations only, and nothing is sent."""

from dataclasses import fields, replace
import hashlib
import json

import pytest

from agentic_orchestrator.context.action_planning import ActionPlanner, Recommendation, read_actions
from agentic_orchestrator.context.builder import ContextBuilder, ViewPolicy
from agentic_orchestrator.context.contracts import Claim, Meaning
from agentic_orchestrator.context.discovery import Tool
from agentic_orchestrator.reasoning.context_reasoner import ContextAdvice, ContextReasoner
from test_context_discovery import Stub as Controller, build as discovery, then
from test_context_reasoner import Scripted, respond
from test_context_refresh import EMPTY, app, run, seen
from test_context_turns import NODE, Turn
from test_guarded_execution import action as configured, settings

SCHEMA = json.dumps({"properties": {
    "action": {"type": "string", "description": "ID of the approved action"}, "expires_at": {"type": "number", "description": "Unix time"},
    "node_id": {"type": "integer", "enum": [3, 4]}, "level": {"type": "number", "minimum": 0, "maximum": 10}},
    "required": ["action", "expires_at", "node_id", "level"], "type": "object"}, sort_keys=True, separators=(",", ":"))
OPERATION = "operation:lab:Demo:Demo_set_level_once"
WANTED = {"metric": "gain", "unit": "dB", "parameter": "level", "within": 0.5}


def demo(schema=SCHEMA, *more, nodes=("3", "4"), state="running", commands=False):
    found = app("Demo", *nodes, state=state)
    tools = [Tool("Demo_set_level_once", "agent_controlled", schema), *more]
    if commands:
        tools.append(Tool("Demo_reboot", "control", EMPTY))
        found = replace(found, controls=tuple((n, ("REBOOT",)) for n in nodes))
    return replace(found, tools=(*found.tools, *tools))


def target(**changes):
    """What the separate guard shows for an action. It belongs to the guard and is only compared."""
    rows = {"name": "set", "app": "Demo", "operation": "set_level_once", "node": 3, "resource": NODE,
            "parameters": {"level": {"low": 0, "high": 8}}, "readings": {"gain": {"field": "level", "unit": "dB"}}}
    top = {"schema": "guard-target/1", "approver": "bob", "environment": {"type": "synthetic", "id": "bench"},
           "controller": {"host": "a", "port": 80}, "orchestrator": "/run/a.sock", "assurance": "/run/b.sock", "window": 15}
    return {**top, **{k: v for k, v in changes.items() if k in top}, "action": rows | {k: v for k, v in changes.items() if k in rows}}


class Meant:
    """A catalogue that says what the operation does."""

    profiles, effect = (), ("sets-level",)

    def apply(self, records, now, revoked=()):
        known = {o.ref for o in records["operations"]}
        return {**records, "relations": (), "meanings": tuple(
            Meaning(OPERATION, "effect", word, Claim(f"site{n}", "declared", now - 1, now + 3600))
            for n, word in enumerate(self.effect) if OPERATION in known)}


class Bench(Turn):
    def __init__(self, plan=None, apps=None, effect=("sets-level",), **options):
        super().__init__(seen(*(apps or (demo(),))), builder=ContextBuilder(ViewPolicy(names=True)), **options)
        self.service._catalogue = Meant()
        self.service._catalogue.effect = effect
        self.plan, self.kept = plan or [self.step()], None
        self.model = Scripted(lambda r: respond(r, **self.answer(r)))
        self.session = ContextReasoner(self.book, {"m": self.model}, self.turns, clock=self.clock, timeout=2)

    def step(self, level=5, node=3, name="Demo_set_level_once", action=None, until=None):
        return lambda ids: {"operation": ids[name], "inputs": [action, until, level, node], "purpose": "Hold the DUMMY level."}

    def answer(self, request):
        ids = {i.get("name"): i["id"] for i in json.loads(request.view.encode())["items"]}
        return {"decision": "plan", "uncertainty": 0.3, "rationale": "It drifts.", "plan": [p(ids) for p in self.plan]}

    def entry(self, **changes):
        operation = self.service.snapshot().find(OPERATION)
        return {"target": target(), "controller": "lab", "sha256": operation.digest, "effect": "sets-level", "requires": ["gain"],
                "expect": [WANTED], "lifetime": 60} | changes

    def desk(self, *entries):
        """Return the planner of this session, or a new one for other entries."""
        if self.kept is None or entries:
            entries = entries or [self.entry()]
            self.kept = ActionPlanner(self.turns, read_actions(json.dumps({"version": 1, "actions": entries})), clock=self.clock)
        return self.kept

    async def recommend(self, *entries, others=()):
        self.advice = await self.session(self.review)
        assert self.advice.reason == "answered", self.advice
        return self.desk(*entries).recommend(self.advice, others)


def scenario(work, *plan, **options):
    async def go():
        async with Bench(**options) as w:
            if plan:
                w.plan = [w.step(**p) for p in plan]
            await work(w)
    run(go())


def outcome(status, reason, *plan, entry=None, **options):
    """Expect one status and reason for the first step, and no link to an action unless it is linked."""
    async def work(w):
        found = (await w.recommend(*([w.entry(**entry)] if entry else [])))[0]
        assert (found.status, found.reason) == (status, reason), found
        assert (found.action is not None) == (status == "linked") and found.authorized is False
        assert (found.link is None) == (status != "linked")
        assert found.valid_until <= w.advice.prepared.view.valid_until if status == "advisory" else True
    scenario(work, *plan, **options)


# A plan that fits

def test_a_plan_is_linked_to_the_configured_action():
    async def work(w):
        found, = await w.recommend()
        assert (found.status, found.reason, found.action) == ("linked", None, "set")
        assert (found.operation, found.controller, found.app, found.node, found.resource) == (OPERATION, "lab", "Demo", "3", NODE)
        assert found.sha256 == w.service.snapshot().find(OPERATION).digest and found.environment == ("synthetic", "bench")
        assert (found.goal, found.revision, found.generation, found.effect) == ("a", 1, 1, "sets-level")
        assert found.parameters == (("level", 5),) and found.expect == (("gain", "dB", 4.5, 5.5),)
        assert found.prerequisites == (("application-running", True), ("evidence:gain", True))
        assert found.evidence == ("s1",) and found.uncertainty == 0.3 and found.valid_until == w.clock.now + 60
        assert w.desk().objection(found) is None
        doc = json.loads(found.encode())
        assert doc["schema"] == "action-recommendation/1" and doc["id"] == found.id and doc["authorized"] is False
        assert "bob" not in found.encode() and ".sock" not in found.encode()    # nothing about approval
        assert found.link == hashlib.sha256(json.dumps(target(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    scenario(work)


def test_the_providers_words_are_kept_apart():
    async def work(w):
        found, = await w.recommend()
        text = found.explain()
        assert "Demo_set_level_once" in text and "Nothing has been sent" in text and "drifts" not in text and "Hold the" not in text
        assert found.words == ("It drifts.", "Hold the DUMMY level.")
        assert replace(found, words=("a", "b")).id == found.id    # words are not part of what is reviewed
    scenario(work)


def test_the_same_plan_gives_the_same_recommendation():
    async def work(w):
        first, again = await w.recommend(), w.desk().recommend(w.advice)
        assert [r.encode() for r in first] == [r.encode() for r in again]
    scenario(work)


def test_the_limits_agree_with_the_real_guard_configuration():
    """The entry holds exactly what the guard of this repository resolves."""
    from agentic_orchestrator.guarded import guard
    found = guard.Config(settings(actions=[configured()])).target("set", "bob")
    entry = {"target": found, "controller": "lab", "sha256": "0" * 64, "effect": "x", "requires": [], "lifetime": 60,
             "expect": [{"metric": m, "unit": u["unit"], "low": 1, "high": 2} for m, u in found["action"]["readings"].items()]}
    known, = read_actions(json.dumps({"version": 1, "actions": [entry]}))
    assert known.name == "set" and known.link == guard.digest(found)


# What stays advice

@pytest.mark.parametrize("reason,options", [
    ("changed-schema", {"entry": {"sha256": "0" * 64}}), ("uncertain-effect", {"effect": ()}), ("uncertain-effect", {"effect": ("a", "sets-level")}),
    ("another-effect", {"effect": ("resets",)}), ("missing-evidence", {"entry": {"requires": ["gain", "temp"]}}),
    ("not-running", {"apps": (demo(state="stopped"),)}), ("unlisted", {"entry": {"target": target(node=4)}}),
    ("unlisted", {"entry": {"target": target(operation="other_one")}})])
def test_what_is_not_certain_stays_advice(reason, options):
    outcome("advisory", reason, **options)


def test_a_value_left_open_is_for_a_person():
    outcome("advisory", "open-parameter", {"level": None})


def test_an_unlisted_operation_stays_advice():
    async def work(w):
        w.plan = [lambda ids: {"operation": ids["Demo_other"], "inputs": [3], "purpose": "x"}]
        found, = await w.recommend()
        assert (found.status, found.reason, found.operation) == ("advisory", "unlisted", "operation:lab:Demo:Demo_other")
    other = json.dumps({"properties": {"node_id": {"enum": [3], "type": "integer"}}, "required": ["node_id"], "type": "object"}, separators=(",", ":"))
    scenario(work, apps=(demo(SCHEMA, Tool("Demo_other", "agent_controlled", other)),))


# What is refused

def test_a_direct_command_or_reader_is_never_recommended():
    async def work(w):
        w.plan = [lambda ids: {"operation": ids["Demo_reboot"], "inputs": [], "purpose": "x"}]
        assert [(r.status, r.reason) for r in await w.recommend()] == [("abstained", "direct-command")]
        w.plan = [lambda ids: {"operation": ids["Demo_get_measurements"], "inputs": [3], "purpose": "x"}]
        assert [(r.status, r.reason) for r in await w.recommend()] == [("abstained", "not-an-action")]
    scenario(work, apps=(demo(commands=True),))


@pytest.mark.parametrize("step,reason", [
    ({"level": 9}, "outside-limits"), ({"node": 4}, "another-node"), ({"action": "x"}, "reserved-input"), ({"until": 5}, "reserved-input")])
def test_values_outside_the_approved_limits_are_refused(step, reason):
    if step.get("action"):    # the contract refuses free text already
        async def work(w):
            assert (await w.session(w.review)).reason == "unfit-input"
        return scenario(work, step)
    outcome("abstained", reason, step)


@pytest.mark.parametrize("own,node,status", [
    (3, 3, "linked"), (3, None, "linked"), (3, 0, "abstained"), (3, 4, "abstained"),
    (0, 0, "linked"), (0, None, "linked"), (0, 3, "abstained"), (0, 4, "abstained")])
def test_node_zero_is_a_node_and_only_an_open_one_means_the_node_of_the_goal(own, node, status):
    place = f"node:lab:{own}"
    several = SCHEMA.replace('"enum":[3,4]', '"enum":[0,3,4]')
    assert several != SCHEMA
    outcome(status, None if status == "linked" else "another-node", {"node": node}, place=place,
            entry={"target": target(node=own, resource=place)}, apps=(demo(several, nodes=("0", "3", "4")),))


@pytest.mark.parametrize("changes", [
    {"environment": {"type": "physical", "id": "bench"}}, {"environment": {"type": "synthetic", "id": "other"}},
    {"controller": {"host": "b", "port": 80}}, {"controller": {"host": "a", "port": 81}}, {"resource": "node:lab:4"}])
def test_another_target_is_refused(changes):
    outcome("abstained", "another-target", entry={"target": target(**changes)})


def test_a_target_with_other_inputs_than_the_operation_is_refused():
    outcome("abstained", "another-target", entry={"target": target(parameters={"speed": {"low": 0, "high": 1}}), "expect": [
        {"metric": "gain", "unit": "dB", "low": 1, "high": 2}]})


def test_conflicting_recommendations_are_all_refused():
    async def work(w):
        assert [(r.status, r.reason) for r in await w.recommend()] == [("abstained", "conflicting")] * 2
        w.plan = w.plan[:1]
        first = await w.recommend()
        w.plan = [w.step(level=7)]
        assert [r.reason for r in await w.recommend(others=first)] == ["conflicting"]
        w.clock.now += 0.5
        assert [r.reason for r in await w.recommend(others=(replace(first[0], valid_until=w.clock.now),))] == [None]
    scenario(work, {"level": 5}, {"level": 6})


def test_a_repeated_step_is_recommended_once():
    async def work(w):
        assert [(r.status, r.reason) for r in await w.recommend()] == [("linked", None), ("abstained", "repeated")]
    scenario(work, {}, {})


def test_nothing_follows_from_an_answer_that_no_longer_stands():
    async def go(change):
        async with Bench() as w:
            advice = await w.session(w.review)
            planner = w.desk()
            await change(w)
            found, = planner.recommend(advice)
            assert found.status == "abstained" and found.action is None
            return found.reason

    async def goal(w):
        w.book.cancel("alice", "a", 1, "gone")

    async def context(w):
        await w.see(seen(demo(SCHEMA.replace('"maximum":10', '"maximum":9'))))

    async def reading(w):
        w.clock.now += 6

    async def work():
        assert [await go(c) for c in (goal, context, reading)] == ["goal", "context-changed", "stale-evidence"]
    run(work())


def test_only_a_plan_has_recommendations():
    async def work(w):
        advice = await w.session(w.review)
        with pytest.raises(ValueError):
            w.desk().recommend(advice.response)
        w.model.reply = respond
        assert w.desk().recommend(await w.session(w.review)) == ()
        assert w.desk().recommend(ContextAdvice("stale")) == ()
    scenario(work)


# While a person looks at it

def test_a_recommendation_is_checked_again_before_use():
    async def go(change, seconds=1):
        async with Bench() as w:
            planner = None
            found, = await w.recommend()
            planner = w.desk()
            w.clock.now += seconds
            if change:
                await change(w)
            return planner.objection(found)

    async def sample(w):
        w.sample(11)

    async def goal(w):
        w.book.cancel("alice", "a", 1, "gone")

    async def schema(w):
        w.sample()
        await w.see(seen(demo(SCHEMA.replace('"maximum":10', '"maximum":9'))))

    async def effect(w):
        w.sample()
        w.service._catalogue.effect = ("resets",)
        await w.see(seen(demo()))

    async def elsewhere(w):
        w.sample()
        await w.see(seen(demo(), app("Other")))

    async def work():
        assert await go(None) is None
        assert await go(sample, 20) is None    # newer evidence is there
        assert await go(None, 20) == "missing-evidence"
        assert await go(sample, 61) == "expired"
        assert await go(goal) == "goal"
        assert [await go(schema), await go(effect), await go(elsewhere)] == ["context-changed", "context-changed", None]
    run(work())


async def reading(found, states=("running", "running"), runs=("run-1", "run-1"), stall=None):
    """Read an app through the real discovery. Its state and the controller's run may change meanwhile."""
    tools = [{"name": t.name, "inputSchema": json.loads(t.schema)} for t in found.tools]
    lists = [{"apps": [{"name": found.name, "state": state}], "total": 1} for state in states]
    pages = {"/mcp/": {"name": "aic-controller", "version": "1.0.0", "stats": {"total_tools": len(tools)}},
             "/apps": lambda count: lists[count - 1], "/observations?limit=1": lambda count: {"instance": runs[count - 1]},
             f"/apps/{found.name}/info": {"app_name": found.name, "cell_ids": [int(n) for n in found.nodes], "control_functions": {},
                                          "read_measurements": {n: list(names) for n, names in found.reads}},
             f"/mcp/tools/{found.name}": {"app": found.name, "tools": tools, "count": len(tools)},
             **{f"/mcp/schema/{t.name}": {**doc, "app": found.name, "type": t.type} for t, doc in zip(found.tools, tools)}}
    if stall:
        pages[stall] = then(pages[stall](1), "hang")
    async with Controller() as stub:
        stub.pages = pages
        answer = await discovery(stub.origin, timeout=0.5 if stall else 2).discover()
    return replace(answer, controller=replace(answer.controller, origin="http://a"))


@pytest.mark.parametrize("stall", [None, "/apps", "/observations?limit=1"])
def test_a_restart_or_unfinished_check_invalidates_a_recommendation(stall):
    async def work(w):
        await w.see(await reading(demo()), after=0)
        assert w.service.state == "ready"
        found, = await w.recommend()
        planner, advice = w.desk(), w.advice
        assert found.status == "linked" and planner.objection(found) is None
        interrupted = await reading(demo(), runs=("run-1", "run-2"), stall=stall)
        await w.see(interrupted, after=0)
        assert planner.objection(found) == "context-changed"
        assert [(r.status, r.reason) for r in planner.recommend(advice)] == [("abstained", "context-changed")]
        assert (await w.session(w.review)).response is None
        await w.see(await reading(demo(), runs=("run-2", "run-2")), after=0)
        assert planner.objection(found) == "context-changed"
        assert [(r.status, r.authorized) for r in await w.recommend()] == [("linked", False)]
    scenario(work, partial=True)


@pytest.mark.parametrize("states", [("running", "stopped"), ("stopped", "running")])
def test_an_app_whose_state_changes_while_it_is_read_does_not_count_as_running(states):
    async def work(w):
        entry = w.entry()
        await w.see(await reading(demo(), states), after=0)
        found, = await w.recommend(entry)
        assert (found.status, found.reason, found.action) == ("advisory", "not-running", None)
        assert ("application-running", False) in found.prerequisites
        await w.see(await reading(demo()), after=0)
        assert [r.status for r in await w.recommend(entry)] == ["linked"]
    scenario(work, partial=True)


def test_a_changed_copy_or_another_mapping_does_not_stand():
    async def work(w):
        found, = await w.recommend()
        planner = w.desk()
        assert planner.objection(replace(found, parameters=(("level", 6),))) == "unknown"
        assert planner.objection(replace(found, valid_until=found.valid_until + 1)) == "unknown"
        assert planner.objection(found) is None and planner.objection(replace(found, action="other")) == "unknown"
        assert w.desk(w.entry()).objection(found) == "unknown"    # as after a restart
        advisory, = await w.recommend(w.entry(sha256="0" * 64))
        assert planner.objection(advisory) == "not-linked"
    scenario(work)


def test_it_has_no_way_to_approve_or_send():
    names = {f.name for f in fields(Recommendation)}
    assert not names & {"approver", "token", "origin", "url", "command", "orchestrator", "assurance"}
    public = {n for n in dir(ActionPlanner) if not n.startswith("_")}
    assert public == {"recommend", "objection"}
    with pytest.raises(TypeError):
        Recommendation(authorized=True)


@pytest.mark.parametrize("change", [
    {"extra": 1}, {"sha256": "x"}, {"effect": ""}, {"lifetime": 0}, {"lifetime": 4000}, {"expect": []}, {"requires": "gain"},
    {"expect": [WANTED | {"unit": "V"}]}, {"expect": [WANTED | {"parameter": "speed"}]}, {"expect": [WANTED | {"metric": "temp"}]},
    {"expect": [WANTED, WANTED]}, {"expect": [{"metric": "gain", "unit": "dB", "low": 2, "high": 1}]}, {"target": target(environment={"type": "twin", "id": "x"})},
    {"target": target() | {"schema": "guard-target/2"}}, {"target": target() | {"note": 1}}, {"target": target(node="3")},
    {"target": target(parameters={"level": {"low": 9, "high": 1}})}, {"target": target(parameters={"node_id": {"low": 0, "high": 1}})}])
def test_the_mapping_is_exact(change):
    entry = {"target": target(), "controller": "lab", "sha256": "0" * 64, "effect": "sets-level", "requires": ["gain"], "expect": [WANTED], "lifetime": 60}
    assert read_actions(json.dumps({"version": 1, "actions": [entry]}))
    for doc in ({"version": 1, "actions": [entry | change]}, {"version": 1, "actions": [entry, entry]}, {"version": 2, "actions": [entry]}):
        with pytest.raises(ValueError):
            read_actions(json.dumps(doc))
