"""A recommendation next to the existing action request. The real desk, reviewer and guard decide, with DUMMY actions only."""

from contextlib import asynccontextmanager
from dataclasses import fields, replace
import json
import time

import pytest

from agentic_orchestrator.context.action_handoff import ActionHandoff, Handoff
from agentic_orchestrator.guarded import guard as guarded
from agentic_orchestrator.observation.collector import Need
from agentic_orchestrator.runtime.actions import ActionDesk
from agentic_orchestrator.runtime.decisions import DecisionDesk
from test_context_action_planning import OPERATION, SCHEMA, Bench, demo
from test_context_refresh import run, seen
from test_context_turns import NODE
from test_decision_records import Local, limit, rule, rules
from test_guarded_execution import World, action, settings

EXPECT = {"metric": "gain", "unit": "dB", "low": 4.5, "high": 5.5}
OFFER = {"action": "set", "parameters": {"level": 5}, "expect": [EXPECT]}
MAPPED = {"app": "Demo", "operation": "set_level_once", "node": 3, "resource": NODE, "parameters": {"level": {"low": 0, "high": 8}},
          "readings": {"gain": {"field": "level", "unit": "dB"}}}


def reviewer(**changes):
    return rules(rule(**{"environment_id": "bench", "resources": [NODE], **changes}))


class Site(World):
    """The DUMMY node behind the real guard. It counts what reaches the app."""

    def observations(self, app, node, after=0):
        assert (app, node) == ("Demo", 3)
        found = super().observations("App", 92, after)
        return found | {"rows": [r | {"node": 3} for r in found["rows"]]}

    def operation(self, app, tool, parameters):
        return tool == "Demo_set_level_once"


class Stand(Bench):
    """The context session, the existing action desk, an independent reviewer and the guard, on one clock."""

    def __init__(self, tmp=None, offer=OFFER, allowed=None, lifetime=300, **options):
        super().__init__(**options)
        self.reviewer = Local(allowed or reviewer(policy=self.goal.policy_version), clock=self.clock)
        self.records = DecisionDesk(self.book, self.collector, self.reviewer, clock=self.clock)
        self.actions = ActionDesk(self.book, self.collector, self.records, {NODE: (Need("gain"),)}, {NODE: offer}, clock=self.clock, lifetime=lifetime)
        self.doc = settings(environment={"type": "synthetic", "id": "bench"}, controller="http://a", actions=[action(**MAPPED)])
        self.site, self.guard = Site(self.clock), None
        if tmp:
            guarded.Ledger.create(tmp)
            self.folder = tmp
            self.start()

    def start(self):
        if self.guard:
            self.guard.close()
            self.guard._ledger.close()
        self.guard = guarded.Guard(guarded.Config(self.doc), guarded.Ledger(self.folder), self.site, clock=self.clock,
                                   log=lambda line: None, poll=0.01, asking=self.asked)

    def asked(self, path, question):
        if question["schema"] == "action-confirm/1":
            return json.loads(json.dumps(self.actions.confirm(question["id"])))
        found = self.reviewer.reviewer.review(question)
        return {"schema": "assurance-verdict/1", "candidate": question["candidate"]["id"], "verdict": found.verdict}

    def shown(self):
        return guarded.Config(self.doc).target("set", "bob")

    def entry(self, **changes):
        return super().entry(target=self.shown()) | changes

    def handoff(self):
        return ActionHandoff(self.desk(), self.actions.confirm)

    async def request(self, decision="review"):
        """Do what the review loop does: a record without any words of the provider, then the configured offer."""
        self.clock.now += 0.01    # the reviewer answers a record once
        self.record = await self.records.record(self.review, decision, None)
        return self.actions.offer(self.review, decision, self.record)

    async def report(self, *entries):
        await self.recommend(*entries)
        self.wanted = await self.request()
        return self.handoff().report(self.advice, self.wanted)

    def send(self, **asked):
        return self.guard.handle(json.dumps({"version": 1, "token": "t" * 40, "request": asked}))[0]

    def approve(self, found, **changes):
        return self.send(**{"action": "approve", "request": json.loads(found.request), "target": self.shown(), "expires_at": self.clock.now + 60} | changes)

    def end(self, key):
        for _ in range(500):
            found = self.send(action="show", id=key)
            if found.get("outcome"):
                return found
            time.sleep(0.01)


def scenario(work, *plan, **options):
    async def go():
        async with Stand(**options) as w:
            if plan:
                w.plan = [w.step(**p) for p in plan]
            await work(w)
            assert w.site.calls == [] or options.get("tmp")
    run(go())


# The report

def test_a_recommendation_is_shown_next_to_the_unchanged_request():
    async def work(w):
        found, = await w.report()
        assert (found.ready, found.reason, found.authorized) == (True, None, False)
        assert json.loads(found.request) == w.wanted and w.wanted["schema"] == "action-request/1"
        assert found.recommendation.operation == OPERATION and found.valid_until == found.recommendation.valid_until
        assert w.handoff().objection(found) is None and w.handoff().objection(found, w.shown()) is None
        doc = json.loads(found.encode())
        assert (doc["schema"], doc["request"]["id"], doc["recommendation"]["id"], doc["authorized"]) == (
            "action-handoff/1", w.wanted["id"], found.recommendation.id, False)
        text = found.explain()
        assert w.wanted["id"] in text and "approved" in text and "drifts" not in text
    scenario(work)


def test_the_request_is_the_same_without_a_recommendation():
    async def work(w):
        alone = await w.request()
        found, = await w.report()
        assert json.loads(found.request) == alone
        assert w.actions.status() == {"open": 1}
    scenario(work)


def test_the_reviewer_gets_facts_and_no_words_or_values_of_the_provider():
    async def work(w):
        await w.report()
        asked = json.dumps(w.reviewer.seen)
        assert w.record["candidate"]["draft_sha256"] is None and '"s1"' in asked
        for text in ("drifts", "Hold the", "set_level", "0.3", "uncertainty", "sets-level", "recommendation"):
            assert text not in asked
    scenario(work)


# Nothing is ready

@pytest.mark.parametrize("reason,plan,options", [
    ("other-values", {"level": 6}, {}), ("other-values", {}, {"offer": OFFER | {"parameters": {"level": 4}}}),
    ("other-values", {}, {"offer": OFFER | {"parameters": {"level": True}}}), ("other-values", {}, {"offer": OFFER | {"parameters": {"level": 5, "x": 1}}}),
    ("other-values", {}, {"offer": OFFER | {"expect": [EXPECT | {"high": 6}]}}), ("other-values", {}, {"offer": OFFER | {"expect": [EXPECT, EXPECT]}}),
    ("another-request", {}, {"offer": OFFER | {"action": "other"}}),
    ("no-request", {}, {"allowed": reviewer(policy="v", decisions=["observe"])}), ("no-request", {}, {"allowed": reviewer(policy="v", **limit(high=9))}),
    ("open-parameter", {"level": None}, {}), ("outside-limits", {"level": 9}, {}), ("uncertain-effect", {}, {"effect": ()})])
def test_what_does_not_match_is_only_a_report(reason, plan, options):
    async def work(w):
        found, = await w.report()
        assert (found.ready, found.reason, found.request, found.authorized) == (False, reason, None, False)
        assert w.handoff().objection(found) == "not-ready" and found.valid_until <= found.recommendation.valid_until
    scenario(work, plan, **options)


def test_an_unknown_or_direct_operation_never_meets_the_request():
    async def work(w):
        w.plan = [lambda ids: {"operation": ids["Demo_reboot"], "inputs": [], "purpose": "x"}]
        found, = await w.report()
        assert (found.ready, found.reason) == (False, "direct-command") and w.wanted
        w.plan = [w.step()]
        found, = await w.report(w.entry(target=w.shown() | {"action": w.shown()["action"] | {"operation": "other"}}))
        assert (found.ready, found.reason) == (False, "unlisted") and w.wanted
    scenario(work, apps=(demo(commands=True),))


@pytest.mark.parametrize("change,reason", [
    ({"goal": "b"}, "altered"), ({"revision": 2}, "altered"), ({"environment_type": "twin"}, "altered"), ({"decision": "0" * 64}, "altered"),
    ({"expires_at": 9e9}, "altered"), ({"parameters": {"level": 6}}, "altered"), ({"id": "0" * 64}, "lapsed")])
def test_a_request_that_the_desk_does_not_know_is_not_used(change, reason):
    async def work(w):
        await w.report()
        found, = w.handoff().report(w.advice, w.wanted | change)
        assert (found.ready, found.reason) == (False, reason)
        with pytest.raises(ValueError):
            w.handoff().report(w.advice, w.wanted | {"schema": "action-request/2"})
        with pytest.raises(ValueError):
            w.handoff().report(w.advice, {k: v for k, v in w.wanted.items() if k != "id"})
    scenario(work)


@pytest.mark.parametrize("change", [
    {"goal": "b"}, {"revision": 2}, {"environment_type": "twin"}, {"environment_id": "other"}, {"resource": "node:lab:4"}, {"action": "other"}])
def test_a_request_about_something_else_is_not_used(change):
    """Also one that the desk confirms, for example about a twin."""
    async def work(w):
        await w.report()
        other = w.wanted | change
        w.actions.confirm = lambda key: {"request": other}
        found, = w.handoff().report(w.advice, other)
        assert (found.ready, found.reason) == (False, "another-request")
    scenario(work)


def test_only_a_linked_recommendation_of_this_session_can_be_ready():
    async def work(w):
        found, = await w.report()
        w.kept = None    # as after a restart
        assert w.handoff().objection(found) == "unknown"
        found, = w.handoff().report(w.advice, w.wanted)
        assert found.ready
        w.actions._requests.clear()
        assert w.handoff().objection(found) == "lapsed"
    scenario(work)


def test_what_changes_before_a_person_decides_ends_it():
    async def go(change):
        async with Stand(lifetime=30) as w:
            found, = await w.report()
            target = await change(w)
            return w.handoff().objection(found, target or w.shown())

    async def goal(w):
        w.book.cancel("alice", "a", 1, "gone")

    async def evidence(w):
        w.collector.revoke("probe", NODE)

    async def schema(w):
        await w.see(seen(demo(SCHEMA.replace('"maximum":10', '"maximum":9'))))

    async def old(w):
        w.clock.now += 31
        w.sample()

    async def target(w):
        w.doc["actions"][0]["node"] = 4

    async def approver(w):
        return guarded.Config(settings(environment={"type": "synthetic", "id": "bench"}, controller="http://b", actions=[action(**MAPPED)])).target("set", "bob")

    async def newer(w):
        w.clock.now += 6
        w.sample(11)

    async def work():
        assert [await go(c) for c in (goal, evidence, schema, old, target, approver, newer)] == [
            "goal", "missing-evidence", "context-changed", "lapsed", "target-changed", "target-changed", None]
    run(work())


def test_a_request_may_end_before_the_recommendation():
    async def work(w):
        found, = await w.report()
        assert found.valid_until == w.clock.now + 10
        w.clock.now += 10
        w.sample()
        assert w.desk().objection(found.recommendation) is None and w.handoff().objection(found) == "lapsed"
    scenario(work, lifetime=10)


def test_several_steps_have_at_most_one_request():
    async def work(w):
        assert [(f.ready, f.reason) for f in await w.report()] == [(True, None), (False, "repeated")]
        w.plan = [w.step(), w.step(level=6)]
        assert [(f.ready, f.reason) for f in await w.report()] == [(False, "conflicting")] * 2
    scenario(work, {}, {})


def test_a_changed_report_does_not_stand():
    async def work(w):
        found, = await w.report()
        for other in (replace(found, valid_until=found.valid_until + 1), replace(found, request=json.dumps(w.wanted | {"parameters": {"level": 6}}, sort_keys=True, separators=(",", ":")))):
            assert w.handoff().objection(other) == "altered"
        assert w.handoff().objection(replace(found, recommendation=replace(found.recommendation, uncertainty=0.1))) == "unknown"
    scenario(work)


def test_there_is_no_way_to_approve_or_send():
    assert {n for n in dir(ActionHandoff) if not n.startswith("_")} == {"report", "objection"}
    assert not {f.name for f in fields(Handoff)} & {"token", "approver", "origin", "command"}
    with pytest.raises(TypeError):
        Handoff(authorized=True)


# The guard decides on its own

@pytest.fixture
def ready(tmp_path):
    """Run a check with a ready report and the real guard. Return what reached the app."""
    def go(work, **options):
        calls = []

        async def once():
            async with Stand(tmp_path, **options) as w:
                found, = await w.report()
                assert found.ready
                await work(w, found, json.loads(found.request)["id"])
                w.guard.close()
                calls.extend(w.site.calls)
        run(once())
        return calls
    return go


def test_a_person_approves_the_existing_request_once(ready):
    async def work(w, found, key):
        assert w.send(action="run", id=key)["error"] == "not-found" and not w.site.calls    # no approval
        assert w.send(action="run", id=found.recommendation.id)["error"] == "not-found"
        assert w.approve(found)["state"] == "approved" and not w.site.calls
        assert w.send(action="run", id=key)["ok"]
        assert w.end(key)["outcome"] == "satisfied"
        assert w.send(action="run", id=key)["error"] == "submitted" and w.approve(found)["error"] == "repeated"
    calls = ready(work)
    assert [(tool, a["level"], a["node_id"]) for tool, a in calls] == [("Demo_set_level_once", 5, 3)]


def test_the_guard_accepts_neither_the_report_nor_a_recommendation(ready):
    async def work(w, found, key):
        for doc in (json.loads(found.encode()), json.loads(found.recommendation.encode())):
            assert w.approve(found, request=doc)["error"] == "invalid"
        assert w.approve(found, request=json.loads(found.request) | {"parameters": {"level": 6}})["error"] == "altered"
        assert w.approve(found, target=None)["error"] == "target-changed"
    assert ready(work) == []


@pytest.mark.parametrize("change,error", [
    (lambda w: w.book.cancel("alice", "a", 1, "gone"), "unconfirmed"), (lambda w: w.collector.revoke("probe", NODE), "unconfirmed"),
    (lambda w: setattr(w.clock, "now", w.clock.now + 6), "unconfirmed"),
    (lambda w: setattr(w.reviewer, "reviewer", Local(reviewer(policy="v", decisions=["observe"]), clock=w.clock).reviewer), "deny"),
    (lambda w: (w.doc["actions"][0].update(node=4), w.start()), "target-changed"),
    (lambda w: (w.doc["approvers"][0].update(actions=[]), w.start()), "forbidden"),
    (lambda w: w.send(action="cancel", id=w.wanted["id"]), "cancelled"), (lambda w: w.send(action="stop"), "stopped")])
def test_a_change_after_the_approval_sends_nothing(ready, change, error):
    async def work(w, found, key):
        assert w.approve(found)["state"] == "approved"
        change(w)
        assert w.send(action="run", id=key)["error"] == error
    assert ready(work) == []
