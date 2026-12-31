"""The service composed from one configuration file, against a DUMMY controller."""

import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import Lab, lab_settings, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.goal_lifecycle.goals import GoalBook  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402

TOKEN = "t" * 40
NODE = "node:lab:3"


def request(action, goal="g1", place=NODE, **more):
    """Return one line for the local goal intake."""
    details = {"text": "Watch the gain", "constraints": [], "priority": 50, "budget": 9, "freshness_seconds": 30,
               "expires_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 600)),
               "environment": "experiment", "resource": place} if action == "draft" else {"revision": 1}
    if action == "list":
        return json.dumps({"version": 1, "token": TOKEN, "request": {"action": "list"}}).encode()
    return json.dumps({"version": 1, "token": TOKEN, "request": {
        "action": action, "goal": goal, "request_id": f"{action}-{goal}", **details, **more}}).encode()


def activate(parts, goal="g1", place=NODE):
    for action in ("draft", "activate"):
        reply, known = parts["operators"].handle(request(action, goal, place))
        assert reply["ok"] and known, reply


def running(tmp_path, check, *, lab=None, log=None, **changes):
    """Run an experiment until check(parts, lab) returns."""
    async def go():
        async with lab or Lab() as found:
            settings = resolve.settings(lab_settings(found, tmp_path, **changes))
            parts = Experiment(settings, log=log or (lambda line: None)).build()
            await asyncio.wait_for(parts.run(lambda: check(parts, found)), 20)
            return parts
    return asyncio.run(go())


def results(parts, reason="proposed"):
    return [r for r in parts["loop"].status()["results"] if r["reason"] == reason]


# What is built

def names(tmp_path, **changes):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    return Experiment(resolve.settings(lab_settings(lab, tmp_path, **changes))).names


def test_only_the_enabled_parts_and_what_they_need_are_planned(tmp_path):
    assert names(tmp_path) == ("goals", "context", "readings", "evidence", "operators", "reasoner", "loop")
    assert names(tmp_path, stages={}) == ("goals", "context", "operators")
    assert Experiment(resolve.settings({"version": 1, "enabled": True})).names == ("goals",)
    on = {"reasoner": {"enabled": True, "mode": "deterministic"}, "assurance": {"enabled": True, "socket": "/run/a.sock"}}
    assert names(tmp_path, stages=on) == ("goals", "context", "readings", "evidence", "operators", "reasoner", "assurance", "loop")


@pytest.mark.parametrize("changes, words", [
    ({"controllers": []}, "stages.reasoner.enabled: needs at least one enabled controller"),
    ({"operators": []}, "stages.reasoner.enabled: needs at least one operator"),
    ({"stages": {"assurance": {"enabled": True}}}, "stages.assurance.enabled: needs stages.reasoner"),
    ({"stages": {"tools": {"enabled": True}}}, "stages.tools.enabled: needs stages.reasoner"),
    ({"stages": {"learning": {"enabled": True}}}, "stages.learning.enabled: needs stages.evaluation"),
    ({"operators": [{"name": "alice", "token_file": "/missing"}]}, "operators[0]: the secret cannot be read"),
    ({"review": {"freshness": 0.1}, "context": {"every": 5}}, "review.freshness: must be longer than context.every")])
def test_an_impossible_combination_is_named_before_anything_starts(tmp_path, changes, words):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    with pytest.raises(resolve.Invalid) as caught:
        Experiment(resolve.settings(lab_settings(lab, tmp_path, **changes))).build()
    assert str(caught.value) == words


def test_a_disabled_stage_is_neither_imported_nor_built(tmp_path):
    """In a fresh process, because this one has loaded everything."""
    code = f"""if True:
        import json, sys
        sys.path.insert(0, {str(ROOT)!r})
        from agentic_orchestrator.config import resolve
        from agentic_orchestrator.runtime.experiment import Experiment
        parts = Experiment(resolve.settings(json.loads(sys.argv[1]))).build()
        print(*sorted(n.removeprefix("agentic_orchestrator.") for n in sys.modules if n.startswith("agentic_orchestrator.")))"""
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    store = tmp_path / "state"

    def modules(**changes):
        done = subprocess.run([sys.executable, "-I", "-S", "-c", code, json.dumps(lab_settings(lab, tmp_path, **changes))],
                              capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        return set(done.stdout.split())
    alone = modules()
    assert not {"runtime.decisions", "runtime.actions", "runtime.feedback", "twin_adapter.simulation", "reasoning.providers",
                "observation.rest", "retrieval.journal"} & alone
    plain = modules(stages={}, controllers=[], operators=[])
    assert not {name for name in plain if name.split(".")[0] in ("context", "reasoning", "observation")} - {
        "observation", "observation.evidence", "observation.metrics"}
    on = {"reasoner": {"enabled": True, "mode": "deterministic"}, "assurance": {"enabled": True, "socket": "/run/a.sock"}}
    assert modules(stages=on) - alone == {"runtime.decisions"}
    assert not store.exists()


# What it does

def test_reasoning_only_reviews_a_goal_again_and_again_and_writes_nothing(tmp_path):
    lines = []

    async def check(parts, lab):
        activate(parts)
        await until(lambda: len(results(parts)) >= 2)
    lab = Lab()
    parts = running(tmp_path, check, lab=lab, log=lines.append)
    first, second = results(parts)[:2]
    assert (first["trigger"], second["trigger"], first["intent"]) == ("goal", "period", "review")
    assert first["context"]["answer"]["decision"] == "review" and "decision" not in first and "action" not in first
    assert lab.calls == [] and any('"audit": "review"' in line for line in lines)
    assert parts["loop"].state == "stopped"


def test_a_goal_outside_the_named_nodes_is_refused(tmp_path):
    async def check(parts, lab):
        reply, _ = parts["operators"].handle(request("draft", place="node:lab:4"))
        assert reply == {"ok": False, "error": "forbidden"}
    running(tmp_path, check)


def test_a_node_that_the_controller_does_not_list_is_said_to_be_missing(tmp_path):
    async def check(parts, lab):
        activate(parts, place="node:lab:8")
        await until(lambda: [["inventory.listed", "not-listed"]] in [r["missing"] for r in results(parts, "observe")])
    assert not results(running(tmp_path, check, lab=Lab({"Demo": (3,)})))


def test_assurance_judges_without_any_way_to_act(tmp_path):
    """The reviewer is another process in real use. Here it is a small server that denies."""
    path = str(tmp_path / "a.sock") if len(str(tmp_path)) < 80 else f"/tmp/k02-{os.getpid()}.sock"
    asked = []

    async def answer(reader, writer):
        found = json.loads(await reader.readline())
        asked.append(found)
        one = found["candidate"]
        writer.write(json.dumps({"schema": "assurance-verdict/1", "verdict": "deny", "reason": "no-rule", "candidate": one["id"],
                                 "policy": one["policy"], "rule": None, "rules": "r1", "authorized": False}).encode() + b"\n")
        writer.close()

    async def check(parts, lab):
        async with await asyncio.start_unix_server(answer, path):
            activate(parts)
            await until(lambda: results(parts))
    on = {"reasoner": {"enabled": True, "mode": "deterministic"}, "assurance": {"enabled": True, "socket": path}}
    lab = Lab()
    parts = running(tmp_path, check, lab=lab, stages=on)
    found = results(parts)[0]["decision"]
    assert (found["verdict"], found["reason"], found["authorized"]) == ("deny", "no-rule", False) and asked and not lab.calls
    os.path.exists(path) and os.unlink(path)


def test_a_reviewer_that_is_away_is_never_an_approval(tmp_path):
    async def check(parts, lab):
        activate(parts)
        await until(lambda: results(parts))
    on = {"reasoner": {"enabled": True, "mode": "deterministic"}, "assurance": {"enabled": True, "socket": "/tmp/none.sock"}}
    found = results(running(tmp_path, check, stages=on))[0]["decision"]
    assert (found["verdict"], found["reason"], found["authorized"]) == ("abstain", "unavailable", False)


def test_a_controller_that_is_away_gives_no_review_and_recovers(tmp_path):
    lab = Lab()
    lab.down = True

    async def check(parts, lab):
        activate(parts)
        await until(lambda: results(parts, "observe"))
        lab.down = False
        await until(lambda: results(parts))
    running(tmp_path, check, lab=lab)


def test_goals_survive_a_restart_and_only_reading_starts_again(tmp_path):
    keep = {"goals": str(tmp_path / "state")}
    (tmp_path / "state").mkdir(mode=0o700)

    async def first(parts, lab):
        activate(parts)
        await until(lambda: results(parts))

    async def second(parts, lab):
        reply, _ = parts["operators"].handle(request("list"))
        assert [(g["goal"], g["state"]) for g in reply["goals"]] == [("g1", "active")]
        assert not results(parts)
        await until(lambda: results(parts))
    running(tmp_path, first, persistence=keep)
    lab = Lab()
    running(tmp_path, second, persistence=keep, lab=lab)
    assert not lab.calls


def test_a_store_that_fails_undoes_the_rest(tmp_path):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    settings = resolve.settings(lab_settings(lab, tmp_path, persistence={"goals": str(tmp_path / "none")}))
    with pytest.raises(OSError):
        Experiment(settings).build()


# The process

def start(tmp_path, text, **env):
    path = tmp_path / "experiment.yaml"
    path.write_text(text if type(text) is str else json.dumps(text))
    path.chmod(0o644)
    return subprocess.Popen([sys.executable, "-I", "-S", str(ROOT / "agentic_orchestrator/main.py")], text=True,
                            env={"AGENTIC_CONFIG": str(path), **env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


@pytest.mark.parametrize("text, env, code, out, error", [
    ("version: 1\n", {}, 0, "Agentic Orchestrator disabled\n", ""),
    ("version: 1\nenabled: true\n", {"AGENTIC_ORCHESTRATOR_ENABLED": "false"}, 0, "Agentic Orchestrator disabled\n", ""),
    ("not: [valid\n", {"AGENTIC_ORCHESTRATOR_ENABLED": "false"}, 0, "Agentic Orchestrator disabled\n", ""),
    ("version: 1\n", {"AGENTIC_ORCHESTRATOR_ENABLED": "true"}, 2, "",
     "AGENTIC_ORCHESTRATOR_ENABLED is true, but the configuration file says enabled: false\n"),
    ("version: 1\nenabled: true\n", {"AGENTIC_ORCHESTRATOR_ENABLED": "yes"}, 2, "", "AGENTIC_ORCHESTRATOR_ENABLED must be true or false\n"),
    ("version: 1\nenabled: yes\n", {}, 2, "", "Invalid configuration: line 2: this word needs quotes\n"),
    ("version: 1\nenabled: true\nstages: {twin: {enabled: true}}\n", {}, 2, "",
     "Invalid configuration: stages.twin.enabled: needs stages.reasoner\n"),
    ("version: 1\nenabled: true\n", {"AGENTIC_MEMORY": "{}"}, 2, "",
     "Invalid configuration: AGENTIC_CONFIG replaces AGENTIC_MEMORY. Set only one of them\n")])
def test_the_process_reads_one_file(tmp_path, text, env, code, out, error):
    with start(tmp_path, text, **env) as process:
        assert (*process.communicate(timeout=20), process.returncode) == (out, error, code)


def test_a_missing_file_is_an_error_without_its_path(tmp_path):
    done = subprocess.run([sys.executable, "-I", "-S", str(ROOT / "agentic_orchestrator/main.py")], text=True,
                          env={"AGENTIC_CONFIG": "/secret-place.yaml"}, capture_output=True, timeout=20)
    assert (done.returncode, done.stderr) == (2, "Invalid configuration: the file cannot be read\n")


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_the_process_starts_and_stops_cleanly(tmp_path, number):
    with start(tmp_path, "version: 1\nenabled: true\n") as process:
        assert process.stdout.readline() == "Agentic Orchestrator running (observe-only)\n"
        process.send_signal(number)
        assert process.wait(10) == 0 and process.stderr.read() == ""


def test_the_earlier_book_is_still_the_one_that_is_used(tmp_path):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    assert type(Experiment(resolve.settings(lab_settings(lab, tmp_path))).build()["goals"]) is GoalBook
