"""One thing goes wrong, and the rest of the service goes on or says exactly what is wrong."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from orchestrator_lab import advice, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.retrieval.experience import ExperienceMemory, MemoryDesk  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402
from test_orchestrator_cycle import RULE, TUNE, cycles, is_plan, session  # noqa: E402
from test_orchestrator_feedback import ask, carry_out, is_judge, judged, on, outcomes  # noqa: E402


def full(change):
    doc = yaml.safe_load((ROOT / "agentic_orchestrator/experiments/full.yaml").read_text())
    change(doc)
    return Experiment(resolve.settings(doc), env={"ALICE_TOKEN": "t" * 40})


def test_a_goal_store_that_fails_during_a_stage_ends_only_this_review(tmp_path):
    place = tmp_path / "goals"
    place.mkdir(mode=0o700)

    def answer(message):
        if is_plan(message) and place.exists():
            place.rename(tmp_path / "away")
            asyncio.get_running_loop().call_later(0.5, os.rename, tmp_path / "away", place)
        return {"operation": None, "inputs": [], "purpose": "DUMMY", "uncertainty": 0.5} if is_plan(message) else advice(message)

    async def check(parts, lab, model):
        await until(lambda: [m for m in model.seen if is_plan(m)])
        await asyncio.sleep(1.5)
        assert parts["loop"].status()["state"] == "running" and cycles(parts)
    session(tmp_path, check, answer=answer, persistence={"goals": str(place)}, stages={"planning": {"enabled": True, "mode": "llm", "operations": [TUNE]}})


def test_a_metric_with_named_states_can_be_described():
    def change(doc):
        doc["controllers"][0]["metrics"].append({"field": "mode", "unit": "1", "type": "state", "states": ["slow", "fast"], "time": "sent"})
    assert full(change).plan()["stages"]


@pytest.mark.parametrize("name", ["when", "expect"])
@pytest.mark.parametrize("metric", [{"type": "boolean"}, {"type": "state", "states": ["slow", "fast"]}])
def test_limits_of_an_operation_need_a_metric_with_numbers(name, metric):
    def change(doc):
        doc["controllers"][0]["metrics"].append({"field": "mode", "unit": "1", "time": "sent", **metric})
        doc["stages"]["planning"]["operations"][0][name].append({"metric": "mode", **({"above": 0} if name == "when" else {"low": 1, "high": 1})})
    with pytest.raises(ValueError, match=rf"operations\[0\]\.{name}: names a metric without numbers"):
        full(change).plan()


def test_a_judge_is_asked_once_even_if_the_store_is_full(tmp_path, monkeypatch):
    from agentic_orchestrator.retrieval import outcomes as module
    from agentic_orchestrator.runtime import evaluation
    monkeypatch.setattr(evaluation, "EVERY", 0.02)
    judge, failing = module.OutcomeBook.judge, [20]

    def full_disk(self, *words):
        if failing[0]:
            failing[0] -= 1
            raise OSError("no space")
        return judge(self, *words)
    monkeypatch.setattr(module.OutcomeBook, "judge", full_disk)

    async def check(parts, lab, model):
        await carry_out(parts, lab, 50.0)
        await judged(parts)
        assert not failing[0] and len([m for m in model.seen if is_judge(m)]) == 1
    session(tmp_path, check, stages=on("llm"),
            answer=lambda m: {"outcome": "success", "reason": "DUMMY", "uncertainty": 0} if is_judge(m) else advice(m))


def test_an_unexpected_error_in_one_observation_does_not_end_the_service(tmp_path, monkeypatch):
    from agentic_orchestrator.runtime.evaluation import Evaluation

    def broken(self, trial):
        raise TypeError("DUMMY")
    monkeypatch.setattr(Evaluation, "_doubts", broken)
    lines = []

    async def check(parts, lab, model):
        await carry_out(parts, lab, 50.0)
        await until(lambda: any('"audit": "evaluation"' in line and '"failed"' in line for line in lines))
        assert parts["loop"].status()["state"] == "running"
    session(tmp_path, check, stages=on(), log=lines.append)


def test_what_was_stopped_while_a_model_judged_teaches_nothing(tmp_path):
    waiting = []

    async def slow(message):
        if is_judge(message):
            waiting.append(1)
            await asyncio.sleep(0.6)
            return {"outcome": "success", "reason": "DUMMY", "uncertainty": 0}
        return advice(message)

    async def check(parts, lab, model):
        key = await carry_out(parts, lab, 50.0)
        await until(lambda: waiting)
        assert (await ask(parts, "stop", candidate=key))["state"] == "cancelled"
        await asyncio.sleep(1.2)
        assert [(o["state"], o["outcome"]) for o in await outcomes(parts)] == [("cancelled", None)]
        assert not [n for n in (await ask(parts, "notes"))["notes"] if n["kind"] == "lesson"]
    session(tmp_path, check, answer=slow, stages=on("llm", memory={"enabled": True}, learning={"enabled": True}))


def test_notes_about_a_goal_belong_to_its_operator():
    memory = ExperienceMemory(("synthetic", "experiment"))
    desk, goals = MemoryDesk(memory), {"a1": "alice", "b1": "bob"}

    def person(name):
        def mine(goal):
            if goals.get(goal) != name:
                raise KeyError(goal)
            return SimpleNamespace(goal=SimpleNamespace(record_id=goal, resource_id="node:lab:3"))
        return SimpleNamespace(name=name, scopes={("experiment", "node:lab:3")}), mine
    (alice, hers), (bob, his) = person("alice"), person("bob")

    async def go():
        note = await desk.note(alice, {"action": "note", "goal": "a1", "text": "DUMMY"}, hers)
        memory.add("note", "About the place", "site-log", resource="node:lab:3")
        assert [n["text"] for n in (await desk.notes(bob, {"action": "notes"}, his))["notes"]] == ["About the place"]
        with pytest.raises(KeyError):
            await desk.forget(bob, {"action": "forget", "id": note["id"]}, his)
        goals.clear()    # the goals were only in memory, and the notes in a file
        assert len((await desk.notes(alice, {"action": "notes"}, hers))["notes"]) == 2
        assert await desk.forget(alice, {"action": "forget", "id": note["id"]}, hers)
    asyncio.run(go())


def test_a_goal_that_is_only_reviewed_on_request_can_be_achieved(tmp_path):
    async def check(parts, lab, model):
        for _ in range(2):
            before = len(cycles(parts))
            assert (await ask(parts, "review", goal="g1"))["ok"]
            await until(lambda n=before: len(cycles(parts)) > n)
        await until(lambda: parts["loop"].status()["resting"] == {"g1": "achieved"}, 3)
    session(tmp_path, check, limits=["gain >= 40"], stages={"reasoner": RULE},
            review={"trigger": "request", "interval": 1, "timeout": 5, "retry": 0.2, "freshness": 30})


def test_a_key_is_never_sent_without_encryption_and_the_guide_says_so(tmp_path):
    path = tmp_path / "experiment.yaml"
    doc = yaml.safe_load((ROOT / "agentic_orchestrator/config/minimal.yaml").read_text())
    doc["models"]["default"]["api_key_env"] = "MODEL_KEY"
    path.write_text(yaml.safe_dump(doc))
    path.chmod(0o600)
    done = subprocess.run([sys.executable, "-I", "-S", str(ROOT / "agentic_orchestrator/main.py"), "--config", str(path), "--check"],
                          capture_output=True, text=True, env={"ALICE_TOKEN": "t" * 40, "MODEL_KEY": "DUMMY"})
    said = done.stderr.strip().removeprefix("Invalid configuration: models.default.endpoint: ")
    assert done.returncode == 2 and said in (ROOT / "agentic_orchestrator/EXPERIMENTS.md").read_text()
