"""An optional, separate simulation looks at a suggestion. Its result is told in the next reviews and is never a measurement."""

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
from agentic_orchestrator.runtime.extensions import Extensions  # noqa: E402
from agentic_orchestrator.twin_adapter.simulation import Twin  # noqa: E402
from test_orchestrator_experiment import request  # noqa: E402
from test_orchestrator_cycle import GAIN, RULE, TUNE, asked, cycles, is_plan, session, suggested  # noqa: E402

DB = {"unit": "dB", "low": 0, "high": 100, "uncertainty": 5}
OTHER = {**TUNE, "operation": "set_gain", "values": {"gain": 60}}


def profile(**changes):
    return {"twin": "dummy-twin", "version": "1.0.0", "simulation": "dummy-simulation", "environment_type": "synthetic",
            "environment_id": "experiment", "resources": ["node:lab:3"], "fidelity": "toy", "calibration": "dummy-calibration-1",
            "calibrated_at": 0, "expires_at": time.time() + 3600, "limitations": "An invented rule.", "inputs": {"set": DB},
            "outputs": {"gain": DB}, "cases": [{"inputs": {"set": 50}, "outputs": {"gain": 50}, "tolerance": 1},
                                               {"inputs": {"set": 60}, "outputs": {"gain": 20}, "tolerance": 1}], **changes}


def twin(*, more=None, **changes):
    return {**RULE, **(more or {}), "twins": [{"name": "toy", "adapter": "mock", "from_suggestion": {"set": "gain"}, "profile": profile(), **changes}]}


def planned(*operations, **more):
    return {"planning": {**RULE, "operations": list(operations or [TUNE])}, **more}


class Fake(Twin):
    """Predicts what the first case says, or what a test puts in."""

    def __init__(self, change=lambda reply: reply, wait=0):
        self.change, self.wait, self.seen = change, wait, []

    async def ask(self, question):
        self.seen.append(question)
        await asyncio.sleep(self.wait)
        same = {k: v for k, v in question.items() if k not in ("schema", "runs")}
        known = {50: 50, 60: 20}
        return self.change({**same, "schema": "twin-reply/1", "outcome": "result", "results": [
            {"gain": {"value": known[r["set"]], "uncertainty": 1}} for r in question["runs"]]})


def with_twin(fake):
    return Extensions(twin={"mine": lambda settings: fake})


def of(cycle, stage="twin"):
    return next(s for s in cycle["stages"] if s["stage"] == stage)


async def judged(parts, count=1):
    await until(lambda: sum(any(s["stage"] == "twin" and s["status"] != "skipped" for s in c["stages"]) for c in cycles(parts)) >= count)
    return next(c for c in cycles(parts) if of(c)["status"] != "skipped")


# Off is off

def test_without_a_twin_none_is_loaded_or_asked(tmp_path):
    script = f"""if 1:
        import sys; sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'tests')!r}, {str(ROOT / 'tests/integration')!r}]
        import test_orchestrator_cycle as t, pathlib
        async def check(parts, lab, model):
            await t.until(lambda: t.suggested(parts))
            assert "twin" not in parts.names
        t.session(pathlib.Path({str(tmp_path)!r}), check)
        print(sorted(n for n in t.loaded() if "twin" in n))"""
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", script], capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "[]", done.stderr


# One result

def test_a_prediction_that_fits_supports_the_suggestion_and_stays_marked_as_simulated(tmp_path):
    lines = []

    async def check(parts, lab, model):
        cycle = await judged(parts)
        found = of(cycle)
        assert (found["status"], found["mode"]) == ("supports", "deterministic") and cycle["candidate"]["values"] == {"gain": 50}
        result = found["result"]
        assert result["simulated"] is True and result["candidate"] == cycle["candidate"]["id"] and result["evidence"][-1] == cycle["candidate"]["id"]
        assert (result["twin"], result["version"], result["fidelity"], result["simulation"]) == ("dummy-twin", "1.0.0", "toy", "dummy-simulation")
        assert result["predicted"] == {"gain": {"value": 50, "uncertainty": 0, "unit": "dB"}} and result["limitations"] == "An invented rule."
        assert result["valid_until"] <= cycle["candidate"]["valid_until"] and cycle["execution"] == "none" and not lab.calls
        listed = (await parts["operators"].answer(asked("simulations")))[0]["simulations"]
        assert listed[0]["verdict"] == "supports" and listed[0]["simulated"] is True
        # It is no evidence: what the goal is judged by is still the reading.
        assert all(r["evidence"] and "dummy" not in json.dumps(r["evidence"]) for r in parts["loop"].status()["results"] if r["evidence"])
    session(tmp_path, check, stages=planned(twin=twin()), log=lines.append)
    assert "predicted" not in "".join(lines) and '"supports"' in "".join(lines)


def test_a_contradicted_suggestion_is_withheld_and_the_rule_takes_the_next_one(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: suggested(parts))
        last = next(c for c in cycles(parts) if c.get("candidate"))
        first = next(c for c in cycles(parts) if of(c)["status"] == "contradicts")
        assert "candidate" not in first and first["withheld"]["stage"] == "twin" and last["candidate"]["operation"] == "Demo_tune_once"
        rows = (await parts["operators"].answer(asked("suggestions")))[0]["suggestions"]
        assert [r["operation"] for r in rows] == ["Demo_tune_once"]
    session(tmp_path, check, stages=planned(OTHER, TUNE, twin=twin()))


# A further turn of a model

def test_a_model_sees_the_result_in_its_next_turn_and_changes_its_mind(tmp_path):
    plans, judgements = [], []

    def answer(message):
        data = json.loads(message["messages"][1]["content"])
        if not is_plan(message):
            judgements.append(data.get("simulations"))
            return advice(message)
        plans.append(data.get("simulations"))
        assert '"simulations"' in message["messages"][0]["content"]
        return {"operation": "o1", "inputs": [50 if data.get("simulations") else 60], "purpose": "More gain", "uncertainty": 0.4}

    async def check(parts, lab, model):
        await until(lambda: suggested(parts))
        assert suggested(parts)["values"] == {"gain": 50} and any(judgements)
    session(tmp_path, check, answer=answer, stages={
        "reasoner": {"enabled": True}, "planning": {"enabled": True, "operations": [TUNE]}, "twin": twin()})
    row, = next(p for p in plans if p)
    assert plans[0] is None and row["simulated"] is True and row["values"] == {"gain": 60} and row["verdict"] == "contradicts"
    assert row["predicted"]["gain"]["value"] == 20 and row["fidelity"] == "toy" and row["age_seconds"] >= 0


# No result

BAD = {
    "stale": lambda r: r | {"evidence": ["other"]}, "version": lambda r: r | {"version": "2"},
    "declined": lambda r: r | {"outcome": "abstain", "results": []}, "nonsense": lambda r: "x",
    "reference": lambda r: r | {"results": [{"gain": {"value": 9, "uncertainty": 0}}] * 3},
    "uncertain": lambda r: r | {"results": [*r["results"][:-1], {"gain": {"value": 50, "uncertainty": 9}}]}}


@pytest.mark.parametrize("needed", [False, True])
@pytest.mark.parametrize("change, reason", [("stale", "mismatch"), ("version", "mismatch"), ("declined", "declined"), ("nonsense", "malformed"),
                                            ("reference", "failed-reference"), ("uncertain", "too-uncertain")])
def test_a_bad_answer_is_unknown_and_never_a_success(tmp_path, change, reason, needed):
    async def check(parts, lab, model):
        cycle = await judged(parts)
        assert (of(cycle)["status"], of(cycle)["reason"]) == ("unknown", reason) and "result" not in of(cycle)
        assert ("candidate" in cycle) is not needed and ("withheld" in cycle) is needed
        open_ = (await parts["operators"].answer(asked("suggestions")))[0]["suggestions"]
        assert bool(open_) is not needed
    session(tmp_path, check, stages=planned(twin=twin(adapter="mine", more={"needed": needed})), extensions=with_twin(Fake(BAD[change])))


@pytest.mark.parametrize("changes, reason", [
    ({"resources": ["node:lab:8"]}, "no-twin"), ({"environment_id": "other"}, "no-twin"),
    ({"calibrated_at": 1, "expires_at": 2}, "expired-calibration"),
    ({"inputs": {"set": {**DB, "high": 45}}, "cases": [{"inputs": {"set": 40}, "outputs": {"gain": 40}, "tolerance": 1}]}, "out-of-range"),
    ({"inputs": {"set": DB, "load": DB}, "cases": [{"inputs": {"set": 50, "load": 1}, "outputs": {"gain": 40}, "tolerance": 1}]}, "missing-input"),
    ({"outputs": {"score": DB}, "cases": [{"inputs": {"set": 50}, "outputs": {"score": 50}, "tolerance": 1}]}, "not-comparable"),
    ({"outputs": {"gain": {**DB, "unit": "points"}}}, "not-comparable")])
def test_outside_its_scope_a_twin_says_nothing_about_a_suggestion(tmp_path, changes, reason):
    async def check(parts, lab, model):
        assert (of(await judged(parts))["status"], of(await judged(parts))["reason"]) == ("unknown", reason)
    session(tmp_path, check, stages=planned(twin=twin(profile=profile(**changes))))


def test_a_twin_for_another_operation_is_not_asked(tmp_path):
    fake = Fake()

    async def check(parts, lab, model):
        assert of(await judged(parts))["reason"] == "no-twin" and not fake.seen
    session(tmp_path, check, stages=planned(twin=twin(adapter="mine", operations=["Demo_set_gain"])), extensions=with_twin(fake))


def test_a_slow_twin_is_unknown_and_the_loop_goes_on(tmp_path):
    async def check(parts, lab, model):
        await judged(parts, 2)
        assert {(of(c)["status"], of(c)["reason"]) for c in cycles(parts)} == {("unknown", "timeout")}
    session(tmp_path, check, stages=planned(twin=twin(adapter="mine", more={"timeout": 0.1})), extensions=with_twin(Fake(wait=5)))


def test_a_goal_that_ends_during_the_simulation_gets_no_suggestion(tmp_path):
    fake = Fake(wait=0.5)

    async def check(parts, lab, model):
        await until(lambda: fake.seen)
        assert parts["operators"].handle(request("cancel", revision=2))[0]["ok"]
        await until(lambda: parts["goals"].inspect("g1").terminal_reason and cycles(parts))
        assert suggested(parts) is None and (await parts["operators"].answer(asked("simulations")))[0]["simulations"] == []
    session(tmp_path, check, stages=planned(twin=twin(adapter="mine")), extensions=with_twin(fake))


# Inputs

def test_the_twin_gets_exactly_the_suggestion_and_the_reading_and_nothing_else(tmp_path):
    fake = Fake(lambda r: r | {"results": [{"gain": {"value": 50, "uncertainty": 1}}] * 2})
    inputs = {"set": DB, "gain": DB}

    async def check(parts, lab, model):
        await judged(parts)
        question = fake.seen[0]
        assert question["runs"] == [{"set": 50, "gain": 41}, {"set": 50, "gain": 41.0}] and "lab" not in json.dumps({k: v for k, v in question.items() if k != "evidence"})
        assert "http" not in json.dumps(question) and "Raise the gain" not in json.dumps(question) and not lab.calls
    session(tmp_path, check, extensions=with_twin(fake), stages=planned(twin=twin(adapter="mine", profile=profile(
        inputs=inputs, cases=[{"inputs": {"set": 50, "gain": 41}, "outputs": {"gain": 50}, "tolerance": 1}]))))


def test_the_isolated_dummy_twin_answers_over_its_socket(tmp_path):
    path = f"/tmp/t{time.time_ns() % 10**9}.sock"
    points = {"unit": "points", "low": 0, "high": 200, "uncertainty": 1}
    shape = profile(inputs={"gain": DB}, outputs={"score": points}, cases=[{"inputs": {"gain": 3}, "outputs": {"score": 6}, "tolerance": 0.5}])
    running = subprocess.Popen([sys.executable, str(ROOT / "agentic_orchestrator/dummy_twin/server.py"), path, "--any-network"], stdout=subprocess.PIPE)
    try:
        running.stdout.readline()

        async def check(parts, lab, model):
            result = of(await judged(parts))["result"]
            assert result["predicted"]["score"]["value"] == 100
        session(tmp_path, check, stages=planned(twin=twin(adapter="socket", socket=path, from_suggestion={"gain": "gain"}, profile=shape)))
    finally:
        running.terminate()
        running.wait()
        running.stdout.close()
        Path(path).unlink(missing_ok=True)


# Other ways to compare

def test_a_model_can_compare_but_never_overrules_a_plain_contradiction(tmp_path):
    seen = []

    def answer(message):
        data = json.loads(message["messages"][1]["content"])
        seen.append(data)
        return {"verdict": "supports", "reason": "Looks good", "uncertainty": 0.2}

    for operation, verdict in ((TUNE, "supports"), (OTHER, "contradicts")):
        async def check(parts, lab, model):
            found = of(await judged(parts))
            assert (found["status"], found["mode"]) == (verdict, "llm")
            assert found["result"]["check"] == verdict and found["result"]["opinion"]["verdict"] == "supports"
        session(tmp_path, check, answer=answer, stages=planned(operation, twin=twin(more={"mode": "llm"})))
    assert seen[0]["simulation"]["simulated"] is True and seen[0]["suggestion"]["values"] == {"gain": 50}


def test_a_failing_model_leaves_the_result_unknown(tmp_path):
    async def check(parts, lab, model):
        assert (of(await judged(parts))["status"], of(await judged(parts))["reason"]) == ("unknown", "malformed")
    session(tmp_path, check, answer=lambda m: {"verdict": "sure"}, stages=planned(twin=twin(more={"mode": "llm"})))


def test_an_operator_can_run_the_twin_and_compare_by_hand(tmp_path):
    async def check(parts, lab, model):
        answer = parts["operators"].answer
        cycle = await judged(parts)
        assert (of(cycle)["status"], of(cycle)["reason"]) == ("waiting", "operator") and "candidate" not in cycle
        one = (await answer(asked("suggestions")))[0]["suggestions"][0]["id"]
        assert (await answer(asked("compare", candidate=one, verdict="supports")))[0] == {"ok": False, "error": "not-found"}
        done, _ = await answer(asked("simulate", candidate=one))
        assert done["ok"] and done["simulated"] is True and done["check"] == "supports" and done["verdict"] is None
        assert (await answer(asked("simulate", candidate="x")))[0] == {"ok": False, "error": "not-found"}
        assert (await answer(asked("compare", candidate=one, verdict="maybe")))[0] == {"ok": False, "error": "invalid"}
        assert (await answer(asked("compare", candidate=one, verdict="supports")))[0]["ok"]
        await until(lambda: suggested(parts))
        found = of(next(c for c in cycles(parts) if c.get("candidate")))
        assert found["status"] == "supports" and found["result"]["by"] == "operator:alice"
    session(tmp_path, check, stages=planned(twin=twin(more={"mode": "manual", "needed": True})))


def test_a_suggestion_of_an_operator_is_simulated_too(tmp_path):
    async def check(parts, lab, model):
        assert (await parts["operators"].answer(asked("suggest", goal="g1", app="Demo", operation="tune_once", values={"gain": 60})))[0]["ok"]
        assert of(await judged(parts))["status"] == "contradicts"
    session(tmp_path, check, stages={"planning": {"enabled": True, "mode": "manual", "operations": [TUNE]}, "twin": twin()})


# The configuration

@pytest.mark.parametrize("changes, where", [
    ({"twin": twin(), "planning": {"enabled": False}}, "stages.twin.enabled"), ({"twin": {**RULE, "twins": []}}, "stages.twin.twins"),
    ({"twin": twin(adapter="strange")}, r"stages.twin.twins\[0\].adapter"), ({"twin": twin(adapter="socket")}, r"stages.twin.twins\[0\].socket"),
    ({"twin": twin(socket="/x")}, r"stages.twin.twins\[0\].socket"), ({"twin": twin(profile={"twin": "x"})}, r"stages.twin.twins\[0\].profile"),
    ({"twin": twin(from_suggestion={"other": "gain"})}, r"stages.twin.twins\[0\].from_suggestion"), ({"twin": twin(from_suggestion={})}, r"stages.twin.twins\[0\].from_suggestion")])
def test_a_twin_that_could_not_work_is_named(tmp_path, changes, where):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    doc = lab_settings(lab, tmp_path, stages={"reasoner": RULE, **planned(), **changes})
    doc["controllers"][0]["metrics"] = [GAIN]
    with pytest.raises(resolve.Invalid, match=where):
        Experiment(resolve.settings(doc))
