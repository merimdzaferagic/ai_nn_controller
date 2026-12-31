"""Assurance and governance are two separate options. Without them nothing counts as approved, and with them nothing is sent."""

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import Lab, advice, lab_settings, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402
from test_orchestrator_cycle import GAIN, RULE, TUNE, asked, cycles, is_plan, session, suggested  # noqa: E402
from test_orchestrator_experiment import results  # noqa: E402
from test_orchestrator_twin import twin  # noqa: E402

PLAN = {**RULE, "operations": [TUNE]}
LOW = {"name": "low-gain", "limits": {"gain": {"low": 0, "high": 60}}}


def of(cycle, stage):
    return next((s for s in cycle["stages"] if s["stage"] == stage), None)


def judged(parts, stage, *, status=None):
    return [c for c in cycles(parts) if of(c, stage) and of(c, stage)["status"] != "skipped" and status in (None, of(c, stage)["status"])]


def is_review(message):
    return "suggestion" in json.loads(message["messages"][1]["content"])


def opinion(verdict="admit", reason="sound", **more):
    return {"verdict": verdict, "reason": reason, "uncertainty": 0.2, **more}


# Off

def test_without_a_reviewer_a_suggestion_is_marked_as_not_reviewed_and_nobody_is_asked(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: suggested(parts))
        cycle = next(c for c in cycles(parts) if c.get("candidate"))
        assert cycle["reviewed"] == {"assurance": "off", "governance": "off"} and cycle["candidate"]["authorized"] is False
        assert "assurance" not in parts.names and "decision" not in results(parts)[-1] and not model.seen
        for action in ("verdict", "approve", "reject"):
            assert (await parts["operators"].answer(asked(action, candidate="x")))[0] == {"ok": False, "error": "invalid"}
    session(tmp_path, check)


def test_without_them_no_module_for_them_is_loaded(tmp_path):
    script = f"""if 1:
        import sys; sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'tests')!r}, {str(ROOT / 'tests/integration')!r}]
        import test_orchestrator_cycle as t, pathlib
        async def check(parts, lab, model):
            await t.until(lambda: t.suggested(parts))
        t.session(pathlib.Path({str(tmp_path)!r}), check)
        print(sorted(n for n in t.loaded() if n.split('.')[-1] in ("decisions", "reviewers", "governance")))"""
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", script], capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "[]", done.stderr


# Assurance alone

def test_only_a_reasoner_and_a_reviewer(tmp_path):
    def answer(message):
        if "facts" in json.loads(message["messages"][1]["content"]):
            return opinion("abstain", "insufficient")
        return advice(message)

    async def check(parts, lab, model):
        await until(lambda: judged(parts, "assurance"))
        cycle = judged(parts, "assurance")[0]
        assert [s["stage"] for s in cycle["stages"]] == ["reasoning", "assurance"] and "candidate" not in cycle
        assert (of(cycle, "assurance")["status"], of(cycle, "assurance")["reason"]) == ("abstain", "insufficient") and not lab.calls
    session(tmp_path, check, answer=answer, stages={"reasoner": {"enabled": True}, "planning": {"enabled": False}, "assurance": {"enabled": True, "mode": "llm"}})


@pytest.mark.parametrize("rules, verdict, reason", [
    ([LOW], "admit", "within-rules"), ([{**LOW, "operations": ["Demo_set_gain"]}], "deny", "no-rule"), ([{**LOW, "nodes": [8]}], "deny", "no-rule"),
    ([{**LOW, "limits": {"gain": {"low": 0, "high": 40}}}], "deny", "outside-limits"), ([{**LOW, "decisions": ["observe"]}], "deny", "no-rule")])
def test_fixed_rules_review_a_suggestion(tmp_path, rules, verdict, reason):
    async def check(parts, lab, model):
        await until(lambda: judged(parts, "assurance"))
        cycle = judged(parts, "assurance")[0]
        found = of(cycle, "assurance")
        assert (found["status"], found["reason"], found["mode"]) == (verdict, reason, "deterministic")
        entry = next(r for r in results(parts) if r.get("cycle") == cycle)["decision"]
        assert entry["verdict"] == verdict and entry["authorized"] is False and entry["candidate"]["decision"] == "draft"
        if verdict == "admit":
            assert cycle["reviewed"] == {"assurance": "admit", "governance": "off"}
        else:
            assert "candidate" not in cycle and cycle["withheld"]["stage"] == "assurance"
            assert (await parts["operators"].answer(asked("suggestions")))[0]["suggestions"] == []
        assert not lab.calls and cycle["execution"] == "none"
    session(tmp_path, check, stages={"planning": PLAN, "assurance": {**RULE, "rules": rules}})


def test_a_refusal_can_also_only_be_marked(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: suggested(parts))
        cycle = next(c for c in cycles(parts) if c.get("candidate"))
        assert cycle["reviewed"]["assurance"] == "deny" and "withheld" not in cycle
    session(tmp_path, check, stages={"planning": PLAN, "assurance": {**RULE, "rules": [{**LOW, "nodes": [8]}], "refusal": "mark"}})


# A model as the reviewer

def test_a_reviewing_model_gets_the_facts_but_not_what_the_planner_thinks(tmp_path):
    asked_for = []

    def answer(message):
        if is_plan(message):
            return {"operation": "o1", "inputs": [55], "purpose": "PLANNERWORDS", "uncertainty": 0.31}
        if is_review(message):
            asked_for.append(message)
            return opinion()
        return advice(message, rationale="REASONERWORDS")

    async def check(parts, lab, model):
        await until(lambda: suggested(parts))
        found = of(next(c for c in cycles(parts) if c.get("candidate")), "assurance")
        assert (found["status"], found["reason"], found["model"], found["same_model"]) == ("admit", "sound", "second", False)
        assert parts["models"].status()["stages"]["assurance"]["input_tokens"]["spent"] >= 100
    session(tmp_path, check, answer=answer, models={"second": {"model": "small", "timeout": 2}}, stages={
        "reasoner": {"enabled": True}, "planning": {"enabled": True, "operations": [TUNE]}, "assurance": {"enabled": True, "mode": "llm", "model": "second"}})
    one = asked_for[0]
    data = json.loads(one["messages"][1]["content"])
    assert one["model"] == "small" and "WORDS" not in json.dumps(one) and "0.31" not in json.dumps(one)
    assert data["suggestion"]["values"] == {"gain": 55} and data["facts"]["goal"]["objective"] == "Raise the gain"
    assert any(r["metric"] == "gain" and r["value"] == 41.0 for r in data["facts"]["readings"])


@pytest.mark.parametrize("said, verdict, reason", [
    (opinion("deny", "risky"), "deny", "risky"), (opinion("admit", "because I say so"), "abstain", "malformed"),
    (opinion("yes"), "abstain", "malformed"), ("no json", "abstain", "malformed"), (500, "abstain", "status"),
    (opinion(uncertainty=3), "abstain", "malformed")])
def test_a_reviewer_that_refuses_or_fails_never_lets_a_suggestion_through(tmp_path, said, verdict, reason):
    async def check(parts, lab, model):
        await until(lambda: judged(parts, "assurance"))
        found = of(judged(parts, "assurance")[0], "assurance")
        assert (found["status"], found["reason"]) == (verdict, reason) and suggested(parts) is None and not lab.calls
        assert found["same_model"] is False    # the planner is a rule here
    session(tmp_path, check, answer=lambda m: said, stages={"planning": PLAN, "assurance": {"enabled": True, "mode": "llm"}})


def test_facts_that_change_while_the_reviewer_thinks_void_its_verdict(tmp_path):
    from test_orchestrator_experiment import request
    started = asyncio.Event()

    async def answer(message):
        started.set()
        await asyncio.sleep(0.4)
        return opinion()

    async def check(parts, lab, model):
        await started.wait()
        assert parts["operators"].handle(request("cancel", revision=2))[0]["ok"]
        await until(lambda: any(len(c["stages"]) > 2 for c in cycles(parts)))
        assert suggested(parts) is None and "admit" not in json.dumps(cycles(parts))
    session(tmp_path, check, answer=answer, stages={"planning": PLAN, "assurance": {"enabled": True, "mode": "llm"}})


def test_a_reviewer_may_take_longer_than_the_time_between_two_readings(tmp_path):
    async def answer(message):
        await asyncio.sleep(1.3)
        return opinion()

    async def check(parts, lab, model):
        await until(lambda: judged(parts, "assurance"))
        sent = lab.sent
        await until(lambda: len(judged(parts, "assurance")) >= 2)
        assert {of(c, "assurance")["status"] for c in judged(parts, "assurance")} == {"admit"} and lab.sent > sent
    session(tmp_path, check, answer=answer, stages={"planning": PLAN, "assurance": {"enabled": True, "mode": "llm"}})


@pytest.mark.parametrize("change", ["withdrawn", "gone"])
def test_a_reading_that_no_longer_counts_voids_the_verdict(tmp_path, change):
    started = asyncio.Event()

    async def answer(message):
        started.set()
        await asyncio.sleep(1)
        return opinion()

    async def check(parts, lab, model):
        await started.wait()
        if change == "withdrawn":
            parts["evidence"].revoke("readings-lab", "node:lab:3")
        else:
            lab.values = {8: {"gain": 7.0}}
        await until(lambda: judged(parts, "assurance"))
        found = of(judged(parts, "assurance")[0], "assurance")
        assert (found["status"], found["reason"]) == ("deny", "superseded")
    session(tmp_path, check, answer=answer, stages={"planning": PLAN, "assurance": {"enabled": True, "mode": "llm"}})


def test_a_reviewer_in_its_own_process_still_works_and_gets_the_suggestion_by_content(tmp_path):
    path = f"/tmp/r{time.time_ns() % 10**9}.sock"
    asked_for = []

    async def answer(reader, writer):
        one = json.loads(await reader.readline())["candidate"]
        asked_for.append(one)
        writer.write(json.dumps({"schema": "assurance-verdict/1", "verdict": "admit", "reason": "ok", "candidate": one["id"],
                                 "policy": one["policy"], "rule": "r", "rules": "r1", "authorized": False}).encode() + b"\n")
        writer.close()

    async def check(parts, lab, model):
        async with await asyncio.start_unix_server(answer, path):
            await until(lambda: suggested(parts))
            assert asked_for[-1]["decision"] == "draft" and len(asked_for[-1]["draft_sha256"]) == 64
    try:
        session(tmp_path, check, stages={"planning": PLAN, "assurance": {**RULE, "socket": path}})
    finally:
        Path(path).unlink(missing_ok=True)


# A person as the reviewer

def test_a_person_reviews_exactly_one_suggestion(tmp_path):
    async def check(parts, lab, model):
        answer = parts["operators"].answer
        await until(lambda: judged(parts, "assurance", status="waiting"))
        assert suggested(parts) is None
        one = (await answer(asked("suggestions")))[0]["suggestions"][0]["id"]
        assert (await answer(asked("verdict", candidate=one, verdict="fine")))[0] == {"ok": False, "error": "invalid"}
        assert (await answer(asked("verdict", candidate="x", verdict="admit")))[0] == {"ok": False, "error": "not-found"}
        assert (await answer(asked("verdict", candidate=one, verdict="admit")))[0]["ok"]
        await until(lambda: suggested(parts))
        cycle = next(c for c in cycles(parts) if c.get("candidate"))
        assert cycle["candidate"]["id"] == one and of(cycle, "assurance")["by"] == "operator:alice"
        # The next suggestion is another one, so it waits again.
        await until(lambda: judged(parts, "assurance", status="waiting")[-1]["withheld"]["candidate"] != one)
        assert not lab.calls
    session(tmp_path, check, stages={"planning": PLAN, "assurance": {"enabled": True, "mode": "manual"}})


# Governance alone, and both

def test_a_person_approves_a_suggestion_without_any_reviewer_and_nothing_is_sent(tmp_path):
    lines = []

    async def check(parts, lab, model):
        answer = parts["operators"].answer
        await until(lambda: judged(parts, "governance", status="waiting"))
        one = (await answer(asked("suggestions")))[0]["suggestions"][0]["id"]
        assert (await answer(asked("approve", candidate=one)))[0]["ok"]
        await until(lambda: suggested(parts))
        cycle = next(c for c in cycles(parts) if c.get("candidate"))
        assert cycle["reviewed"] == {"assurance": "off", "governance": "approved"} and of(cycle, "governance")["by"] == "operator:alice"
        assert cycle["execution"] == "none" and cycle["candidate"]["authorized"] is False and not lab.calls
        two = await until(lambda: next((c["withheld"]["candidate"] for c in judged(parts, "governance", status="waiting") if c["withheld"]["candidate"] != one), None))
        assert (await answer(asked("reject", candidate=two)))[0]["ok"]
        await until(lambda: judged(parts, "governance", status="rejected"))
    session(tmp_path, check, log=lines.append, stages={"planning": PLAN, "governance": {"enabled": True, "mode": "manual"}})


POLICY = {"name": "tuning"}


@pytest.mark.parametrize("policies, more, status, reason", [
    ([POLICY], {}, "within-policy", None), ([], {}, "against-policy", "no-policy"), ([{**POLICY, "nodes": [8]}], {}, "against-policy", "no-policy"),
    ([{**POLICY, "needs": ["assurance"]}], {}, "against-policy", "not-reviewed"),
    ([{**POLICY, "needs": ["assurance"]}], {"assurance": {**RULE, "rules": [LOW]}}, "within-policy", None),
    ([{**POLICY, "needs": ["twin"]}], {"twin": twin()}, "within-policy", None),
    ([{**POLICY, "needs": ["assurance"]}], {"assurance": {**RULE, "rules": [{**LOW, "nodes": [8]}], "refusal": "mark"}}, "against-policy", "not-reviewed"),
    ([{**POLICY, "uncertainty": 0.1}], {}, "against-policy", "uncertain")])
def test_policies_decide_what_may_be_put_to_a_person(tmp_path, policies, more, status, reason):
    async def check(parts, lab, model):
        await until(lambda: judged(parts, "governance"))
        found = of(judged(parts, "governance")[0], "governance")
        assert (found["status"], found.get("reason")) == (status, reason) and bool(suggested(parts)) is (status == "within-policy") and not lab.calls
    session(tmp_path, check, stages={"planning": PLAN, "governance": {**RULE, "policies": policies}, **more})


def test_a_policy_limits_how_often_something_is_suggested(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: judged(parts, "governance", status="against-policy"))
        assert [of(c, "governance").get("reason") for c in judged(parts, "governance")][:3] == [None, None, "too-often"]
    session(tmp_path, check, stages={"planning": PLAN, "governance": {**RULE, "policies": [{**POLICY, "per_hour": 2}]}})


def test_every_stage_together_in_its_order(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: suggested(parts))
        cycle = next(c for c in cycles(parts) if c.get("candidate"))
        assert [(s["stage"], s["status"]) for s in cycle["stages"]] == [
            ("reasoning", "review"), ("planning", "suggested"), ("twin", "supports"), ("assurance", "admit"), ("governance", "within-policy")]
        assert cycle["reviewed"] == {"assurance": "admit", "governance": "within-policy"} and cycle["execution"] == "none" and not lab.calls
    session(tmp_path, check, stages={"planning": PLAN, "twin": twin(), "assurance": {**RULE, "rules": [LOW]}, "governance": {**RULE, "policies": [POLICY]}})


# The configuration

@pytest.mark.parametrize("changes, where", [
    ({"assurance": {**RULE}}, "stages.assurance.rules"), ({"assurance": {**RULE, "socket": "/x", "rules": [LOW]}}, "stages.assurance.rules"),
    ({"assurance": {"enabled": True, "mode": "manual", "socket": "/x"}}, "stages.assurance.socket"),
    ({"assurance": {"enabled": True, "mode": "manual"}, "planning": {"enabled": False}}, "stages.assurance.mode"),
    ({"governance": {"enabled": True}, "planning": {"enabled": False}}, "stages.governance.enabled"),
    ({"assurance": {**RULE, "rules": [{**LOW, "limits": {"other": {"low": 0, "high": 1}}}]}}, r"stages.assurance.rules\[0\].limits"),
    ({"governance": {"enabled": True, "mode": "manual", "policies": [POLICY]}}, "stages.governance.policies")])
def test_a_review_that_could_not_work_is_named(tmp_path, changes, where):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    doc = lab_settings(lab, tmp_path, stages={"reasoner": RULE, "planning": PLAN, **changes})
    doc["controllers"][0]["metrics"] = [GAIN]
    with pytest.raises(resolve.Invalid, match=where):
        Experiment(resolve.settings(doc))
