"""One review goes through the configured stages in a fixed order, and the goal is looked at again until a stated end."""

import asyncio
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import FakeModel, Lab, advice, lab_settings, loaded, observed, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.goal_lifecycle.conditions import conditions, met  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402
from test_orchestrator_experiment import TOKEN, request, results  # noqa: E402

TUNE = {"app": "Demo", "operation": "tune_once", "purpose": "Set the gain", "limits": {"gain": {"low": 10, "high": 60}},
        "values": {"gain": 50}, "when": [{"metric": "gain", "below": 45}], "expect": [{"metric": "gain", "low": 45, "high": 55}]}
GAIN = {"field": "gain", "unit": "dB", "time": "sent", "max_age": 30}
RULE = {"enabled": True, "mode": "deterministic"}


def asked(action, **more):
    return json.dumps({"version": 1, "token": TOKEN, "request": {"action": action, **more}}).encode()


def is_plan(message):
    return "operations" in json.loads(message["messages"][1]["content"])


def planner(plan):
    """Return a model that judges like the usual one, and answers a question about operations with plan(data)."""
    return lambda message: plan(json.loads(message["messages"][1]["content"])) if is_plan(message) else advice(message)


def session(tmp_path, check, *, stages=None, answer=None, lab=None, text="Raise the gain", limits=(), goal=True, log=None, extensions=None, **changes):
    """Run until check(parts, lab, model) returns. Return (results, model)."""
    async def go():
        lab_ = lab or Lab()
        lab_.values = lab_.values or {3: {"gain": 41.0}, 8: {"gain": 7.0}}
        async with lab_ as found, FakeModel(answer or advice) as model:
            doc = lab_settings(found, tmp_path, **changes)
            doc["controllers"][0]["metrics"] = [GAIN]
            doc["models"] = {"default": {"endpoint": model.endpoint, "model": "dummy", "timeout": 2, "retries": 0}, **changes.get("models", {})}
            for one in doc["models"].values():
                one.setdefault("endpoint", model.endpoint)
            doc["stages"] = {"reasoner": RULE, "planning": {**RULE, "operations": [TUNE]}, **(stages or {})}
            parts = Experiment(resolve.settings(doc), log=log, **({"extensions": extensions} if extensions else {})).build()

            async def ready():
                if goal:
                    await observed(parts, found)
                    for raw in (request("draft", text=text, constraints=list(limits)), request("activate")):
                        assert parts["operators"].handle(raw)[0]["ok"]
                await check(parts, found, model)
            await asyncio.wait_for(parts.run(ready), 25)
            return list(parts["loop"].status()["results"]), model
    return asyncio.run(go())


def cycles(parts):
    return [r["cycle"] for r in parts["loop"].status()["results"] if "cycle" in r]


def suggested(parts):
    return next((c["candidate"] for c in cycles(parts) if c.get("candidate")), None)


def stages(cycle):
    return [(s["stage"], s["status"]) for s in cycle["stages"]]


def planned(parts):
    """Return the cycles in which planning did run. Before the first reading, the judgement can be only to observe."""
    return [c for c in cycles(parts) if any(s["stage"] == "planning" and s["status"] != "skipped" for s in c["stages"])]


# Which stages run

def test_without_an_optional_stage_only_the_judgement_is_there(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: cycles(parts))
    found, model = session(tmp_path, check, stages={"planning": {"enabled": False}})
    cycle = next(r["cycle"] for r in found if "cycle" in r)
    assert stages(cycle) == [("reasoning", "review")] and "candidate" not in cycle and not model.seen


def test_a_disabled_stage_is_not_even_loaded(tmp_path):
    script = f"""if 1:
        import sys; sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'tests')!r}, {str(ROOT / 'tests/integration')!r}]
        import test_orchestrator_cycle as t, pathlib
        async def check(parts, lab, model):
            await t.until(lambda: t.cycles(parts))
        t.session(pathlib.Path({str(tmp_path)!r}), check, stages={{"planning": {{"enabled": False}}}})
        print(sorted(n for n in t.loaded() if "planning" in n or "candidates" in n))"""
    import subprocess
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", script], capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "[]", done.stderr


# Suggestions by a rule

def test_a_rule_suggests_a_listed_operation_and_nothing_is_sent(tmp_path):
    lines = []

    async def check(parts, lab, model):
        await until(lambda: suggested(parts))
        assert not lab.calls
    found, model = session(tmp_path, check, log=lines.append)
    cycle = next(r["cycle"] for r in found if r.get("cycle", {}).get("candidate"))
    one = cycle["candidate"]
    assert stages(cycle) == [("reasoning", "review"), ("planning", "suggested")] and not model.seen
    assert (one["controller"], one["app"], one["operation"], one["node"], one["values"]) == ("lab", "Demo", "Demo_tune_once", "3", {"gain": 50})
    assert one["source"] == "deterministic" and one["authorized"] is False and one["expect"] == [["gain", 45, 55]] and len(one["id"]) == 64
    assert cycle["execution"] == "none" and "Set the gain" not in "".join(lines) and one["id"] in "".join(lines)


def test_a_rule_whose_condition_does_not_hold_suggests_nothing(tmp_path):
    lab = Lab()
    lab.values = {3: {"gain": 48.0}}

    async def check(parts, lab, model):
        await until(lambda: any(("planning", "nothing") in stages(c) for c in cycles(parts)))
        assert suggested(parts) is None
    session(tmp_path, check, lab=lab)


# Suggestions by a model

def test_a_model_chooses_among_the_listed_operations(tmp_path):
    asked_for = []

    def plan(data):
        asked_for.append(data)
        return {"operation": "o1", "inputs": [55], "purpose": "More gain", "uncertainty": 0.3}

    async def check(parts, lab, model):
        await until(lambda: suggested(parts))
        assert parts["models"].status()["stages"]["planning"]["input_tokens"]["spent"] == 100
    found, model = session(tmp_path, check, answer=planner(plan), stages={"planning": {"enabled": True, "operations": [TUNE]}})
    one = next(r["cycle"]["candidate"] for r in found if r.get("cycle", {}).get("candidate"))
    assert one["values"] == {"gain": 55} and one["source"] == "llm" and one["uncertainty"] == 0.3 and one["purpose"] == "More gain"
    data = asked_for[0]
    assert data["operations"] == [{"id": "o1", "app": "Demo", "operation": "tune_once", "purpose": "Set the gain", "expect": [["gain", 45, 55]],
                                   "inputs": [{"name": "gain", "type": "number", "minimum": 10, "maximum": 60}]}]
    assert data["goal"]["objective"] == "Raise the gain" and data["judgement"]["decision"] == "review"
    assert [(r["metric"], r["value"]) for r in data["readings"] if r["metric"] == "gain"] == [("gain", 41.0)]


@pytest.mark.parametrize("said, status, reason", [
    ({"operation": None}, "nothing", None), ({"operation": "o9"}, "refused", "unlisted"), ({"inputs": [70]}, "refused", "outside-limits"),
    ({"inputs": [101]}, "refused", "outside-limits"), ({"inputs": ["50"]}, "refused", "outside-limits"), ({"inputs": []}, "refused", "other-inputs"),
    ({"inputs": [50, 3]}, "refused", "other-inputs"), ({"uncertainty": 2}, "failed", "malformed"), ({"purpose": 5}, "failed", "malformed"),
    ("no json", "failed", "malformed"), (500, "failed", "status")])
def test_an_unusable_choice_of_a_model_is_no_suggestion(tmp_path, said, status, reason):
    def plan(data):
        return {"operation": "o1", "inputs": [55], "purpose": "More", "uncertainty": 0.3} | said if type(said) is dict else said

    async def check(parts, lab, model):
        await until(lambda: planned(parts))
        row = planned(parts)[0]["stages"][1]
        assert (row["stage"], row["status"], row.get("reason")) == ("planning", status, reason) and suggested(parts) is None and not lab.calls
    session(tmp_path, check, answer=planner(plan), stages={"planning": {"enabled": True, "operations": [TUNE]}})


def test_a_stage_can_have_its_own_model(tmp_path):
    def answer(message):
        assert message["model"] == ("small" if is_plan(message) else "dummy")
        return {"operation": "o1", "inputs": [55], "purpose": "More", "uncertainty": 0.3} if is_plan(message) else advice(message)

    async def check(parts, lab, model):
        await until(lambda: suggested(parts))
    session(tmp_path, check, answer=answer, models={"small": {"model": "small", "timeout": 2}},
            stages={"reasoner": {"enabled": True}, "planning": {"enabled": True, "model": "small", "operations": [TUNE]}})


def test_nothing_is_planned_if_the_judgement_does_not_call_for_it(tmp_path):
    def answer(message):
        assert not is_plan(message)
        return advice(message, decision="observe", observations=["gain"])

    async def check(parts, lab, model):
        await until(lambda: cycles(parts))
        assert stages(cycles(parts)[0]) == [("reasoning", "observe"), ("planning", "skipped")]
    session(tmp_path, check, answer=answer, stages={"reasoner": {"enabled": True}, "planning": {"enabled": True, "operations": [TUNE]}})


# An operator decides

def test_an_operator_suggests_and_asks_for_a_review(tmp_path):
    async def check(parts, lab, model):
        answer = parts["operators"].answer
        await until(lambda: cycles(parts))
        await until(lambda: planned(parts))
        assert ("planning", "nothing") in stages(planned(parts)[0])
        choice = {"goal": "g1", "app": "Demo", "operation": "tune_once", "values": {"gain": 20}}
        for change, error in (({"values": {"gain": 5}}, "outside-limits"), ({"operation": "set_gain"}, "unlisted"), ({"values": {}}, "other-inputs"),
                              ({"goal": "g9"}, "not-found"), ({"values": 5}, "invalid"), ({"more": 1}, "invalid")):
            assert (await answer(asked("suggest", **(choice | change))))[0] == {"ok": False, "error": error}, change
        assert (await answer(asked("suggest", **choice)))[0]["ok"]
        one = await until(lambda: suggested(parts), 5)    # long before the next regular review
        assert one["source"] == "operator" and one["values"] == {"gain": 20}
        assert (await answer(asked("suggest", **choice, origin="notebook-7")))[0]["ok"]
        await until(lambda: any(c.get("candidate", {}).get("source") == "import:notebook-7" for c in cycles(parts)), 5)
        listed, _ = await answer(asked("suggestions"))
        assert [s["values"] for s in listed["suggestions"]] == [{"gain": 20}] and listed["suggestions"][0]["reason"] is None
        before = len(results(parts))
        assert (await answer(asked("review", goal="g1")))[0]["ok"]
        await until(lambda: len(results(parts)) > before, 5)
        assert (await answer(asked("review", goal="g9")))[0] == {"ok": False, "error": "not-found"} and not lab.calls
    session(tmp_path, check, stages={"planning": {"enabled": True, "mode": "manual", "operations": [TUNE]}},
            review={"interval": 600, "timeout": 5, "retry": 0.2, "freshness": 700})


def test_a_suggestion_ends_when_the_operation_changes_or_the_goal_ends(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: suggested(parts))

        async def why():
            return (await parts["operators"].answer(asked("suggestions")))[0]["suggestions"][0]["reason"]
        assert await why() is None
        lab.apps = {"Demo": (8,)}
        await until(lambda: not any(m.node == "3" for m in parts["context"].snapshot(True).memberships))
        assert await why() == "not-offered"
        assert parts["operators"].handle(request("cancel", revision=2))[0]["ok"]
        assert await why() == "goal"
    session(tmp_path, check, review={"interval": 600, "timeout": 5, "retry": 0.2, "freshness": 700})


# When it ends

def test_a_goal_ends_when_all_its_measurable_limits_hold(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: len(results(parts)) == 1)
        assert parts["loop"].status()["resting"] == {}
        lab.values = {3: {"gain": 52.0}}
        await until(lambda: parts["loop"].status()["resting"] == {"g1": "achieved"})
        count = len(results(parts))
        await asyncio.sleep(1.5)
        assert len(results(parts)) == count and parts["goals"].inspect("g1").goal.state == "active"
        # An operator can go on.
        assert (await parts["operators"].answer(asked("review", goal="g1")))[0]["ok"]
        await until(lambda: len(results(parts)) > count)
    session(tmp_path, check, limits=["gain >= 45", "gain < 60"], stages={"planning": {"enabled": False}})


@pytest.mark.parametrize("limits, changes", [(["gain >= 40", "Keep it calm"], {}), ([], {}), (["gain >= 40"], {"achieved": "watch"})])
def test_a_goal_goes_on_if_nobody_can_say_that_it_is_achieved(tmp_path, limits, changes):
    async def check(parts, lab, model):
        await until(lambda: len(results(parts)) >= 4)
        assert parts["loop"].status()["resting"] == {}
    session(tmp_path, check, limits=limits, stages={"planning": {"enabled": False}},
            review={"interval": 1, "timeout": 5, "retry": 0.2, "freshness": 30, "steady": 1} | changes)


def test_the_same_suggestion_without_any_change_ends_the_reviews(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: parts["loop"].status()["resting"] == {"g1": "no-progress"})
        assert len([c for c in cycles(parts) if c.get("candidate")]) == 3
    session(tmp_path, check, review={"interval": 1, "timeout": 5, "retry": 0.2, "freshness": 30, "repeats": 3})


def test_a_goal_that_ends_during_a_stage_gets_no_suggestion(tmp_path):
    reached = asyncio.Event()

    async def slowly():
        reached.set()
        await asyncio.sleep(0.5)
        return {"operation": "o1", "inputs": [55], "purpose": "More", "uncertainty": 0.3}

    async def check(parts, lab, model):
        await reached.wait()
        assert parts["operators"].handle(request("cancel", revision=2))[0]["ok"]
        await until(lambda: planned(parts))
        row = planned(parts)[0]
        assert row["stages"][-1]["status"] == "stopped" and row["stages"][-1]["reason"] == "goal" and suggested(parts) is None
    session(tmp_path, check, answer=planner(lambda data: slowly()), stages={"planning": {"enabled": True, "operations": [TUNE]}})


def test_the_loop_goes_on_by_itself_and_survives_a_failing_stage(tmp_path):
    """The model of the planning is away at first. Reviews go on, and a later one brings a suggestion."""
    count = []

    def plan(data):
        count.append(1)
        return 500 if len(count) < 3 else {"operation": "o1", "inputs": [55], "purpose": "More", "uncertainty": 0.3}

    async def check(parts, lab, model):
        await until(lambda: suggested(parts))
        assert [s["status"] for c in cycles(parts)[:3] for s in c["stages"][1:]] == ["failed", "failed", "suggested"]
    session(tmp_path, check, answer=planner(plan), stages={"planning": {"enabled": True, "operations": [TUNE]}})


# The configuration

@pytest.mark.parametrize("operation, where", [
    ({"nodes": [94]}, r"operations\[0\].nodes"), ({"controller": "far"}, r"operations\[0\].controller"),
    ({"when": [{"metric": "heat", "below": 1}]}, r"operations\[0\].when"), ({"expect": [{"metric": "heat", "low": 1, "high": 2}]}, r"operations\[0\].expect"),
    ({"limits": {"gain": {"low": 9, "high": 1}}}, r"limits.gain"), ({"limits": {"gain": {}}}, r"limits.gain"), ({"other": 1}, r"operations\[0\].other")])
def test_an_entry_that_cannot_work_is_named(tmp_path, operation, where):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    doc = lab_settings(lab, tmp_path, stages={"reasoner": RULE, "planning": {**RULE, "operations": [TUNE | operation]}})
    doc["controllers"][0]["metrics"] = [GAIN]
    with pytest.raises(resolve.Invalid, match=where):
        Experiment(resolve.settings(doc))


def test_planning_needs_a_list(tmp_path):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    with pytest.raises(resolve.Invalid, match="stages.planning.operations"):
        Experiment(resolve.settings(lab_settings(lab, tmp_path, stages={"reasoner": RULE, "planning": RULE})))


@pytest.mark.parametrize("words, value, result", [
    ("gain >= 45", 45, True), ("gain > 45", 45, False), ("gain <= 45 dB", 45, True), ("gain<45", 44.9, True), ("gain = -1.5", -1.5, True), ("gain >= 45", None, None)])
def test_a_limit_is_read_from_its_exact_form_only(words, value, result):
    found = conditions([words], {"gain": "dB"})
    assert met(found, {} if value is None else {"gain": value}) is result


@pytest.mark.parametrize("words", ["gain above 45", "heat >= 1", "gain >= 45 W", "gain >= nan", "gain >= 45 and more", ""])
def test_other_words_are_no_measurable_limit(words):
    assert conditions([words], {"gain": "dB"}) is None and conditions([], {"gain": "dB"}) is None
