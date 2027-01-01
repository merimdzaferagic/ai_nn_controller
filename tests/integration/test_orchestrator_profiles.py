"""Every example file from end to end: what each profile builds, loads, contacts, writes and does.

Each one runs in its own process against a DUMMY controller and a DUMMY model, see profile_probe.py.
"""

import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402

SERVICE = ROOT / "agentic_orchestrator"
MINIMAL = SERVICE / "config/minimal.yaml"
EXAMPLES = {path.stem: path for path in (SERVICE / "experiments").glob("*.yaml")} | {"minimal": MINIMAL}
STAGES = ("intent", "tools", "reasoner", "planning", "twin", "assurance", "governance", "execution", "memory", "skills", "correlation", "evaluation", "learning")
MANUAL = tuple(s for s in STAGES if s != "execution")    # in full.yaml a person carries it out

NEEDS = {name: ("reasoner",) for name in ("tools", "planning", "assurance", "memory", "skills", "correlation")} | {
    "twin": ("planning",), "governance": ("planning",), "execution": ("planning", "evaluation"), "evaluation": ("planning",), "learning": ("evaluation", "memory")}

BASE = ["goals", "context", "readings", "evidence"]
# A module that is only loaded by its own stage, or by nobody.
MODULES = {
    "tools": {"context.tool_executor"}, "planning": {"reasoning.planning"},
    "twin": {"twin_adapter.evaluation", "twin_adapter.simulation"}, "governance": {"runtime.governance", "runtime.signatures"},
    "memory": {"retrieval.experience"}, "skills": {"reasoning.guidance"}, "correlation": {"context.comparisons"},
    "evaluation": {"runtime.evaluation", "retrieval.outcomes"}, "execution": {"runtime.execution"}, "learning": {"retrieval.learning"}}
REVIEW = {"runtime.reviewers", "runtime.decisions"}    # assurance and governance share them
MODEL = {"reasoning.providers.configuration"}
NEVER = ("guarded", "coordination", "catalogue", "dummy_exercise", "assurance", "workflows", "runtime.actions", "runtime.handover")

PROFILES = {
    # name: (stages that are on, parts, questions for each model)
    "minimal": ("intent tools reasoner", [*BASE, "models", "tools", "operators", "reasoner", "loop"], {"example-model": ["intent", "reasoner"]}),
    "reasoning": ("reasoner", [*BASE, "models", "operators", "reasoner", "loop"], {"example-model": ["reasoner"]}),
    "assurance": ("reasoner assurance", [*BASE, "models", "operators", "reasoner", "assurance", "loop"],
                  {"example-model": ["reasoner"], "another-model": ["assurance"]}),
    "manual": ("intent tools reasoner planning assurance governance evaluation", [*BASE, "tools", "operators", "evaluation", "reasoner", "loop"], {}),
    "direct": ("intent reasoner planning execution evaluation", [*BASE, "models", "operators", "evaluation", "reasoner", "execution", "loop"],
               {"example-model": ["intent", "planning", "reasoner"]}),
    "full": (" ".join(MANUAL), [*BASE, "models", "tools", "memory", "skills", "correlation", "predictions", "operators", "evaluation", "reasoner",
                                "assurance", "journal", "loop"],
             {"example-model": ["intent", "planning", "reasoner", "skills", "twin"], "another-model": ["assurance", "evaluation"]})}
KEPT = {"full": {"context", "goals", "journal", "memory", "outcomes"}, "direct": {"outcomes", "execution"}}


def run(name, folder, changes=None, *more):
    done = subprocess.run([sys.executable, "-W", "ignore", str(ROOT / "tests/profile_probe.py"), str(ROOT), str(EXAMPLES[name]), str(folder),
                           json.dumps(changes or {}), *more], capture_output=True, text=True, timeout=90)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.splitlines()[-1])


def settings(name="full", change=lambda doc: None):
    doc = yaml.safe_load(EXAMPLES[name].read_text())
    change(doc)
    return resolve.settings(doc)


def planned(found):
    return Experiment(found, env={"ALICE_TOKEN": "t" * 40}).plan()


def needs(stage):
    """Return the stage with everything that it needs."""
    return {stage}.union(*(needs(one) for one in NEEDS.get(stage, ())))


# End to end

def test_every_example_is_in_the_table():
    assert EXAMPLES.keys() == PROFILES.keys()


@pytest.mark.parametrize("name", PROFILES)
def test_a_profile_builds_loads_contacts_and_writes_only_what_it_needs(tmp_path, name):
    stages, parts, asked = PROFILES[name]
    stages, found = set(stages.split()), run(name, tmp_path)
    assert found["parts"] == parts and found["asked"] == asked
    loaded = set(found["modules"])
    for stage, modules in MODULES.items():
        assert bool(loaded & modules) is (stage in stages), stage
    assert bool(loaded & REVIEW) is bool(stages & {"assurance", "governance"})
    assert bool(loaded & MODEL) is bool(asked)
    assert not [m for m in loaded if any(m == n or m.startswith(n + ".") for n in NEVER)]
    # Nothing but the controller and the model is contacted, and no other process starts.
    assert found["connects"] == ["controller"] + (["model"] if asked else []) and found["started"] == [] and found["tasks"] == []
    assert {w.split("/")[0] for w in found["writes"]} == KEPT.get(name, set())
    # The controller only answers reads, except where the file lets the Orchestrator act, and there exactly once.
    if name == "direct":
        assert found["tools"] == ["Demo_tune_once"] and found["execution"] == ["accepted", "none"] and found["acted"] == 1
        assert found["outcome"] == ["success", "success", "rule"]
    else:
        assert set(found["tools"]) <= {"Demo_get_measurements"} and found["execution"] == ["none"] and not found["acted"]
    # Goals start by themselves only where nothing can lead to an action.
    assert found["intent"] == ("active" if name == "minimal" else "draft")


def test_people_and_rules_go_the_whole_way_without_a_model(tmp_path):
    found = run("manual", tmp_path)
    assert found["withheld"] and found["looked"] and found["candidate"] == {"operation": "Demo_tune_once", "authorized": False}
    assert found["outcome"] == ["success", "success", "operator:alice"]
    assert found["stages"] == [["reasoning", "deterministic"], ["planning", "deterministic"], ["assurance", "manual"],
                               ["governance", "manual"], ["evaluation", "manual"]]


def test_everything_together_closes_the_loop_and_a_restart_keeps_it(tmp_path):
    found = run("full", tmp_path)
    # The new value comes from the node, not from a model or from the simulation.
    assert found["outcome"] == ["success", "success", "model:reviewer"] and found["lessons"] == 1
    assert [name for name, _ in found["stages"]] == ["correlation", "skills", "reasoning", "planning", "twin", "assurance", "governance", "evaluation"]
    again = run("full", tmp_path, None, "again")
    assert again["outcomes"] == [["judged", "success"]] and again["notes"] == [["lesson", 1]] and again["execution"] == ["none"]


def test_one_model_can_serve_every_stage(tmp_path):
    found = run("full", tmp_path, {"stages": {"assurance": {"model": "default"}, "evaluation": {"model": "default"}}})
    assert found["asked"] == {"example-model": ["assurance", "evaluation", "intent", "planning", "reasoner", "skills", "twin"]}


def test_a_missing_review_that_a_policy_needs_closes_the_way_and_is_named(tmp_path):
    found = run("full", tmp_path, {"stages": {"assurance": {"enabled": False}}}, "withheld")
    assert found["withheld"] == {"stage": "governance", "reason": "not-reviewed"} and not found["shown"]


# Switches

@pytest.mark.parametrize("stage", STAGES)
def test_a_stage_works_with_only_what_it_says_it_needs(stage):
    on = needs(stage)

    def only(doc):
        for name in doc["stages"]:
            doc["stages"][name]["enabled"] = name in on
        doc["stages"].setdefault("execution", {})["enabled"] = "execution" in on
        del doc["persistence"]
        if stage == "execution":
            doc["stages"]["execution"]["mode"] = "direct"
            doc["persistence"] = {"outcomes": "/outcomes", "execution": "/execution"}
        if stage == "governance":
            doc["stages"]["governance"]["policies"] = []
        doc["stages"]["memory"]["backend"] = "memory"
    found = settings(change=only)
    plan = planned(found)
    assert set(plan["stages"]) == on


@pytest.mark.parametrize("stage", [s for s in MANUAL if s != "reasoner"])
def test_a_stage_can_be_turned_off_alone_or_the_file_says_who_needs_it(stage):
    def off(doc):
        doc["stages"][stage]["enabled"] = False
        if stage == "memory":
            doc["persistence"]["memory"] = None
        if stage == "evaluation":
            doc["persistence"]["outcomes"] = None
    needed_by = {"planning": "needs stages.planning", "memory": "needs stages.memory", "evaluation": "needs stages.evaluation"}
    found = settings(change=off)
    if stage in needed_by:
        with pytest.raises(ValueError, match=needed_by[stage]):
            planned(found)
    else:
        assert set(planned(found)["stages"]) == set(MANUAL) - {stage}


def test_every_stage_of_the_file_is_in_the_table():
    from agentic_orchestrator.config.model import Stages
    from dataclasses import fields
    assert {f.name for f in fields(Stages)} == set(STAGES)
