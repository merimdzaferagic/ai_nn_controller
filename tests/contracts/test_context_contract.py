"""Version 2 of the reasoning messages: only IDs of the given view, and nothing that could act."""

from dataclasses import fields, replace
import json

import pytest

from agentic_orchestrator.reasoning import context_contract as t
from agentic_orchestrator.reasoning.contract import Allowance
from test_context_builder import build, match, policy, snap
from test_context_graph import NOW

VIEW = build(snap(), local=policy(names=True), skills=(match(),), missing=(("temp", "no-sample"),))


def request(**changes):
    return t.ContextRequest(**{"request_id": "q1", "objective": "Keep the DUMMY level steady", "constraints": ("Stay calm",), "view": VIEW,
                               "metrics": ("gain", "temp"), "issued_at": NOW, "deadline": NOW + 1, "allowance": Allowance()} | changes)


STEP = {"operation": "o1", "inputs": ["slow", 5], "purpose": "Hold the DUMMY level."}
GOOD = {"schema": "reasoning-response/2", "request_id": "q1", "goal": "a", "revision": 1, "generation": 1, "decision": "plan",
        "cites": ["e1", "o1"], "rationale": "The level drifts.", "uncertainty": 0.4, "observations": [], "skills": [], "draft": None,
        "plan": [STEP]}


def answer(drop=(), **changes):
    return json.dumps({k: v for k, v in (GOOD | changes).items() if k not in drop})


def judge(asked=None, **changes):
    return t.objection(asked or request(), t.decode_response(answer(**changes)))


def test_the_messages_have_no_place_for_a_command_or_permission():
    assert [f.name for f in fields(t.ContextRequest)] == [
        "request_id", "objective", "constraints", "view", "metrics", "issued_at", "deadline", "allowance", "schema"]
    assert {f.name for f in fields(t.ContextResponse)} == GOOD.keys() and {f.name for f in fields(t.Step)} == STEP.keys()
    doc = json.loads(t.encode_request(request()))
    assert doc["schema"] == "reasoning-request/2" and doc["view"] == json.loads(VIEW.encode())
    assert not any(ref in t.encode_request(request()) for _, ref in VIEW.refs if ":" in ref)


def test_a_plan_from_given_ids_is_accepted():
    found = t.decode_response(answer())
    assert t.objection(request(), found) is None and found.plan == (t.Step("o1", ("slow", 5), "Hold the DUMMY level."),)
    assert t.decode_response(t.encode_response(found)) == found


@pytest.mark.parametrize("changes", [
    {"decision": "review", "plan": []}, {"decision": "observe", "plan": [], "observations": ["temp", "m2"], "cites": []},
    {"decision": "abstain", "plan": [], "cites": []}, {"decision": "review", "plan": [], "skills": ["s1"]},
    {"decision": "draft", "plan": [], "draft": {"objective": "Watch it", "constraints": []}},
    {"plan": [STEP | {"inputs": [None, None]}]}, {"plan": [STEP, STEP]}])
def test_the_earlier_decisions_are_there_too(changes):
    assert judge(**changes) is None


@pytest.mark.parametrize("changes,reason", [
    ({"request_id": "q2"}, "mismatch"), ({"goal": "b"}, "mismatch"), ({"revision": 2}, "mismatch"), ({"generation": 2}, "stale-generation"),
    ({"cites": ["e1", "e2"]}, "unknown-reference"), ({"cites": ["o1"]}, "no-evidence"), ({"cites": ["s1x"]}, "unknown-reference"),
    ({"plan": [STEP | {"operation": "o9"}]}, "unknown-operation"), ({"plan": [STEP | {"operation": "m1"}]}, "unknown-operation"),
    ({"plan": [STEP | {"operation": "One_hold"}]}, "unknown-operation"),
    ({"decision": "review", "plan": [], "skills": ["m1"]}, "unknown-skill"), ({"decision": "review", "plan": [], "skills": ["dummy-review"]}, "unknown-skill"),
    ({"decision": "observe", "plan": [], "observations": ["secret"]}, "unknown-metric"),
    ({"decision": "observe", "plan": [], "observations": ["o1"]}, "unknown-metric"),
    ({"plan": [STEP | {"inputs": []}]}, "unfit-input"), ({"plan": [STEP | {"inputs": ["slow", 10]}]}, "unfit-input"),
    ({"plan": [STEP | {"inputs": ["other", 5]}]}, "unfit-input"), ({"plan": [STEP | {"inputs": ["slow", "5"]}]}, "unfit-input"),
    ({"plan": [STEP | {"inputs": ["slow", True]}]}, "unfit-input"), ({"plan": [STEP | {"inputs": ["slow", -1]}]}, "unfit-input")])
def test_anything_that_was_not_given_is_refused(changes, reason):
    assert judge(**changes) == reason


def test_a_hidden_choice_or_an_unknown_input_cannot_be_filled_in():
    hidden = build(snap(), local=policy())
    assert judge(request(view=hidden)) == "unfit-input"
    assert judge(request(view=hidden), plan=[STEP | {"inputs": [None, 5]}]) is None
    rows = tuple(replace(o, schema='{"oneOf":[]}') for o in snap().operations)
    odd = build(snap(operations=rows))
    assert judge(request(view=odd)) == "unfit-input" and judge(request(view=odd), plan=[STEP | {"inputs": []}]) is None


@pytest.mark.parametrize("text", [
    "", "words", "[]", "null", answer(schema="reasoning-response/1"), answer(schema="reasoning-response/3"), answer(command="x"),
    answer(tool_calls=[]), answer(url="http://x"), answer(authorized=True), answer(drop=("generation",)), answer(drop=("plan",)),
    answer(plan=None), answer(plan=[STEP | {"command": "reboot"}]), answer(plan=[STEP | {"inputs": [{"a": 1}, 5]}]),
    answer(plan=[STEP | {"inputs": "slow"}]), answer(plan=[{"operation": "o1"}]), answer(plan=["o1"]), answer(plan=[STEP] * 9),
    answer(plan=[]), answer(decision="review"), answer(decision="act"), answer(decision="draft", plan=[]), answer(cites="e1"),
    answer(cites=["e1", "e1"]), answer(uncertainty=2), answer(uncertainty=None), answer(rationale=""), answer(rationale="x" * 2001),
    answer(rationale="See http://evil.invalid"), answer(plan=[STEP | {"purpose": "GET https://evil.invalid"}]),
    answer(plan=[STEP | {"purpose": "a\u202eb"}]), answer(plan=[STEP | {"purpose": "x" * 513}]), answer(generation=0), answer(generation=True),
    answer(decision="observe", plan=[]), answer(decision="review", plan=[], skills=["s1"] * 2), answer()[:-1], answer() + answer(),
    answer(rationale="x" * 20000), answer().replace('"goal": "a"', '"goal": "a", "goal": "a"')])
def test_a_malformed_answer_is_refused(text):
    with pytest.raises((TypeError, ValueError)):
        t.decode_response(text)


@pytest.mark.parametrize("changes", [
    {"schema": "reasoning-request/1"}, {"request_id": "a b"}, {"objective": ""}, {"constraints": ["x"]}, {"view": VIEW.encode()},
    {"metrics": ("gain", "gain")}, {"deadline": NOW}, {"deadline": VIEW.valid_until + 1}, {"issued_at": NOW - 1}, {"allowance": None}])
def test_a_request_is_exact(changes):
    with pytest.raises(ValueError):
        request(**changes)
