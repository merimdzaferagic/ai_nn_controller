"""What came of an operation is judged by later readings, and the judgement changes what is suggested next."""

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import advice, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.config.fields import Invalid  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402
from agentic_orchestrator.runtime.extensions import Extensions  # noqa: E402
from test_orchestrator_cycle import GAIN, RULE, TUNE, asked, cycles, session, suggested  # noqa: E402

SECOND = {**TUNE, "operation": "set_gain", "values": {"gain": 48}}
PLAN = {"enabled": True, "mode": "deterministic", "operations": [TUNE, SECOND]}


def on(mode="deterministic", *, operations=(TUNE, SECOND), window=1.5, **more):
    return {"planning": {**PLAN, "operations": list(operations)}, "evaluation": {"enabled": True, "mode": mode, "window": window}, **more}


def data(message):
    return json.loads(message["messages"][1]["content"])


def is_judge(message):
    return "check" in data(message)


async def ask(parts, action, **more):
    return (await parts["operators"].answer(asked(action, **more)))[0]


async def outcomes(parts):
    return (await ask(parts, "outcomes"))["outcomes"]


async def judged(parts, count=1):
    """Wait for finished ones and return them, newest first."""
    async with asyncio.timeout(10):
        while len(rows := [o for o in await outcomes(parts) if o["state"] == "judged"]) < count:
            await asyncio.sleep(0.05)
    return rows


async def carry_out(parts, lab, gain, *, other=None):
    """Do by hand what was suggested, and say so. Return the ID of the suggestion."""
    found = await until(lambda: next((c["candidate"] for c in reversed(cycles(parts)) if c.get("candidate") and c["candidate"]["id"] != other), None))
    await asyncio.sleep(0.05)
    assert (await ask(parts, "applied", candidate=found["id"]))["ok"]
    if gain is not None:
        lab.values[3] = {"gain": gain}
    return found["id"]


# Off

def test_without_it_nothing_is_recorded_loaded_or_offered(tmp_path):
    script = f"""if 1:
        import sys; sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'tests')!r}, {str(ROOT / 'tests/integration')!r}]
        import test_orchestrator_cycle as t, pathlib
        async def check(parts, lab, model):
            await t.until(lambda: t.suggested(parts))
            for action in ("applied", "outcomes", "evaluate", "stop", "proposals"):
                assert not (await parts["operators"].answer(t.asked(action)))[0]["ok"]
        t.session(pathlib.Path({str(tmp_path)!r}), check)
        print(sorted(n for n in t.loaded() if n.endswith(("evaluation", "outcomes", "learning"))))"""
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", script], capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "[]", done.stderr


# By measurement

def test_a_later_reading_decides_and_the_cause_stays_open(tmp_path):
    async def check(parts, lab, model):
        key = await carry_out(parts, lab, 50.0)
        found, = await judged(parts)
        assert (found["candidate"]["id"], found["outcome"], found["by"], found["check"]) == (key, "success", "rule", "success")
        assert found["before"] == {"gain": 41.0} and found["after"] == {"gain": 50.0} and found["cause"] == "unconfirmed" and not found["doubts"]
        assert found["applied"]["by"] == "operator:alice" and found["revision"] == 2 and found["evidence"] and found["context"]
        assert found["decisions"]["reasoner"]["mode"] == "deterministic" and found["decisions"]["planning"]["status"] == "suggested"
        assert not lab.calls
    session(tmp_path, check, stages=on())


def test_a_failure_changes_the_next_suggestion(tmp_path):
    async def check(parts, lab, model):
        first = await carry_out(parts, lab, 20.0)
        assert suggested(parts)["operation"] == "Demo_tune_once"
        found, = await judged(parts)
        assert (found["outcome"], found["after"]) == ("failure", {"gain": 20.0})
        at = time.time()
        following = await until(lambda: next((r["cycle"]["candidate"] for r in parts["loop"].status()["results"]
                                              if r["at"] > at and r.get("cycle", {}).get("candidate")), None))
        assert following["operation"] == "Demo_set_gain" and following["id"] != first
        await carry_out(parts, lab, 49.0, other=first)
        assert [o["outcome"] for o in await judged(parts, 2)] == ["success", "failure"]
    session(tmp_path, check, stages=on())


def test_no_new_suggestion_disturbs_a_running_observation(tmp_path):
    async def check(parts, lab, model):
        await carry_out(parts, lab, 30.0)
        await until(lambda: [s for s in cycles(parts)[-1]["stages"] if s.get("reason") == "observation-running"])
        await judged(parts)
    session(tmp_path, check, stages=on(window=2.5))


def test_saying_that_it_was_done_is_no_success(tmp_path):
    async def check(parts, lab, model):
        await carry_out(parts, lab, None)
        assert (await judged(parts))[0]["outcome"] == "failure"    # the reading did not move
    session(tmp_path, check, stages=on())

    async def silent(parts, lab, model):
        await carry_out(parts, lab, None)
        lab.values.pop(3)
        await judged(parts)
        assert (await outcomes(parts))[0]["outcome"] in ("unknown", "failure")
    session(tmp_path, silent, stages=on())


def test_a_reading_from_before_never_counts(tmp_path):
    async def check(parts, lab, model):
        found = await until(lambda: suggested(parts))
        lab.values.pop(3)    # nothing arrives any more, and the last reading still counts for other uses
        await asyncio.sleep(1.2)
        assert (await ask(parts, "applied", candidate=found["id"]))["ok"]
        row, = await judged(parts)
        assert (row["outcome"], row["after"], row["check"]) == ("unknown", {}, "unknown")
    session(tmp_path, check, stages=on())


def test_what_already_held_is_marked(tmp_path):
    row = {**TUNE, "when": [{"metric": "gain", "below": 60}], "expect": [{"metric": "gain", "low": 40, "high": 55}]}

    async def check(parts, lab, model):
        await carry_out(parts, lab, None)
        found, = await judged(parts)
        assert found["outcome"] == "success" and found["doubts"] == ["held-before"] and found["cause"] == "unconfirmed"
    session(tmp_path, check, stages=on(operations=(row,)))


def test_a_wrong_report_is_refused(tmp_path):
    async def check(parts, lab, model):
        found = await until(lambda: suggested(parts))
        key = found["id"]
        for wrong, error in (({"candidate": "x"}, "not-found"), ({"candidate": key, "at": time.time() + 60}, "wrong-time"),
                             ({"candidate": key, "at": 1}, "wrong-time"), ({"candidate": key, "at": "now"}, "invalid"),
                             ({}, "invalid"), ({"candidate": key, "outcome": "success"}, "invalid")):
            assert (await ask(parts, "applied", **wrong)) == {"ok": False, "error": error}, wrong
        assert (await ask(parts, "evaluate", candidate=key, outcome="success"))["error"] == "not-found"    # nobody has done it
        assert (await ask(parts, "applied", candidate=key, receipt="r-1"))["ok"]
        assert (await ask(parts, "applied", candidate=key, receipt="r-1"))["ok"]    # said twice
        assert (await ask(parts, "applied", candidate=key, receipt="r-2")) == {"ok": False, "error": "conflict"}
        assert len(await outcomes(parts)) == 1
    session(tmp_path, check, stages=on())


# By a model and by a person

@pytest.mark.parametrize("said,gain,outcome,overruled", [
    ("success", 50.0, "success", False), ("partial", 50.0, "partial", False), ("success", 20.0, "failure", True)])
def test_a_model_can_doubt_a_measurement_but_not_improve_it(tmp_path, said, gain, outcome, overruled):
    def answer(message):
        return {"outcome": said, "reason": "DUMMY", "uncertainty": 0.2} if is_judge(message) else advice(message)

    async def check(parts, lab, model):
        await carry_out(parts, lab, gain)
        found, = await judged(parts)
        assert found["outcome"] == outcome and found["opinion"]["outcome"] == said and found["opinion"]["overruled"] is overruled
        assert found["by"] == ("rule" if overruled else "model:default") and found["check"] == ("success" if gain == 50 else "failure")
        question = next(data(m) for m in model.seen if is_judge(m))
        assert "Raise the gain" not in json.dumps(question) and question["after"] == {"gain": gain}
    session(tmp_path, check, answer=answer, stages=on("llm"))


def test_a_model_that_fails_leaves_the_measurement(tmp_path):
    async def check(parts, lab, model):
        await carry_out(parts, lab, 50.0)
        found, = await judged(parts)
        assert (found["outcome"], found["by"]) == ("success", "rule") and found["opinion"]["failed"]
    session(tmp_path, check, answer=lambda m: 500 if is_judge(m) else advice(m), stages=on("llm"))


@pytest.mark.parametrize("wrong", ["no JSON", {}, {"outcome": "success"}, {"outcome": ["success"], "reason": "x", "uncertainty": 0}])
def test_a_malformed_judgement_leaves_the_measurement(tmp_path, wrong):
    async def check(parts, lab, model):
        await carry_out(parts, lab, 50.0)
        found, = await judged(parts)
        assert (found["outcome"], found["by"]) == ("success", "rule") and found["opinion"]["failed"]
        assert parts["loop"].status()["state"] == "running"
    session(tmp_path, check, answer=lambda m: wrong if is_judge(m) else advice(m), stages=on("llm"))


def test_a_judgement_that_was_interrupted_is_made_up_for(tmp_path):
    """The readings were concluded, and then the service stopped before the judgement was written down."""
    from agentic_orchestrator.goal_lifecycle.storage import FileStore
    from agentic_orchestrator.retrieval.outcomes import NAMESPACE
    places = {name: tmp_path / name for name in ("goals", "outcomes")}
    for place in places.values():
        place.mkdir(mode=0o700)
    kept = {"persistence": {name: str(place) for name, place in places.items()}}

    async def first(parts, lab, model):
        await carry_out(parts, lab, 50.0)
        await judged(parts)
    session(tmp_path, first, answer=lambda m: 500 if is_judge(m) else advice(m), stages=on("llm"), **kept)
    store = FileStore(str(places["outcomes"]), name="outcomes.json", namespace=NAMESPACE)
    with store.transaction():
        payload, = store.read(NAMESPACE)
        payload["trials"][0] |= {"outcome": None, "by": None, "opinion": None}
        store.write(NAMESPACE, payload)

    async def second(parts, lab, model):
        found, = await judged(parts)
        assert (found["outcome"], found["check"]) == ("success", "success")
    session(tmp_path, second, goal=False, stages=on("llm"), answer=lambda m: 500 if is_judge(m) else advice(m), **kept)


def test_a_person_judges_and_the_measurement_stays_beside_it(tmp_path):
    async def check(parts, lab, model):
        key = await carry_out(parts, lab, 20.0)
        async with asyncio.timeout(8):
            while (await outcomes(parts))[0]["state"] != "waiting":
                await asyncio.sleep(0.05)
        for wrong in ({"outcome": "great"}, {"outcome": "success", "text": 5}, {}):
            assert (await ask(parts, "evaluate", candidate=key, **wrong))["error"] == "invalid"
        assert (await ask(parts, "evaluate", candidate=key, outcome="partial", text="DUMMY: better than nothing"))["ok"]
        found, = await judged(parts)
        assert (found["outcome"], found["by"], found["check"]) == ("partial", "operator:alice", "failure")
        assert found["said"]["text"].startswith("DUMMY")
    session(tmp_path, check, stages=on("manual"))


# Into the next review

def test_the_reasoner_and_the_planner_are_told(tmp_path):
    def answer(message):
        if "operations" in data(message):
            first = data(message)["operations"][0]
            return {"operation": first["id"], "inputs": [50], "purpose": "DUMMY", "uncertainty": 0.5}
        return advice(message)

    async def check(parts, lab, model):
        await carry_out(parts, lab, 20.0)
        await judged(parts)
        for part in ("network", "operations"):
            row = (await until(lambda: [data(m)["outcomes"] for m in model.seen if part in data(m) and data(m).get("outcomes")]))[-1][0]
            assert (row["outcome"], row["cause"], row["values"], row["after"]) == ("failure", "unconfirmed", {"gain": 50}, {"gain": 20.0})
    session(tmp_path, check, answer=answer, stages={"reasoner": {"enabled": True, "mode": "llm"}, **on(),
                                                    "planning": {"enabled": True, "mode": "llm", "operations": [TUNE]}})


LEARN = {"memory": {"enabled": True}, "learning": {"enabled": True}}


async def lessons(parts):
    return [n for n in (await ask(parts, "notes"))["notes"] if n["kind"] == "lesson"]


def test_a_lesson_gets_a_new_version_and_changes_no_setting(tmp_path):
    async def check(parts, lab, model):
        await carry_out(parts, lab, 20.0)
        await judged(parts)
        async with asyncio.timeout(5):
            while not (rows := await lessons(parts)):
                await asyncio.sleep(0.05)
        assert rows[0]["version"] == 1 and "1 failure" in rows[0]["text"] and rows[0]["origin"] == "evaluation"
        key = (await outcomes(parts))[0]["candidate"]["id"]
        for _ in range(2):    # the same word twice teaches once
            assert (await ask(parts, "evaluate", candidate=key, outcome="partial"))["ok"]
        rows = await lessons(parts)
        assert len(rows) == 1 and rows[0]["version"] == 2 and "1 partial" in rows[0]["text"]
        assert (await ask(parts, "proposals"))["proposals"] == []
    session(tmp_path, check, stages=on(**LEARN))


def test_without_memory_no_lesson_and_no_file_is_written(tmp_path):
    before = tmp_path / "data"
    before.mkdir()

    async def check(parts, lab, model):
        await carry_out(parts, lab, 50.0)
        await judged(parts)
        assert "memory" not in parts.names
    session(before, check, stages=on())
    assert [p.name for p in before.rglob("*") if p.is_file()] == ["alice.token"]


def test_another_strategy_can_propose_a_change_that_only_a_person_makes(tmp_path):
    from agentic_orchestrator.retrieval.learning import Finding, Strategy

    class Careful(Strategy):
        def learn(self, trial, same):
            return (Finding("proposal", "less", "Use a lower gain. DUMMY.", target="stages.planning.operations[0].values.gain"),)

    lines = []

    async def check(parts, lab, model):
        await carry_out(parts, lab, 20.0)
        await judged(parts)
        async with asyncio.timeout(5):
            while not (rows := (await ask(parts, "proposals"))["proposals"]):
                await asyncio.sleep(0.05)
        assert rows[0]["state"] == "open" and rows[0]["target"].endswith("gain")
        done = await ask(parts, "rule", id=rows[0]["id"], ruling="accept")
        assert done["ok"] and "by hand" in done["state"]
        assert (await ask(parts, "proposals"))["proposals"][0]["state"] == "accept"
        assert not await lessons(parts)
    session(tmp_path, check, log=lines.append, stages=on(memory={"enabled": True}, learning={"enabled": True, "strategy": "careful"}),
            extensions=Extensions(learning={"careful": lambda settings: Careful()}))
    assert any('"audit": "proposal"' in line for line in lines)


# The end of an observation

def test_a_cancelled_or_withdrawn_one_is_never_judged(tmp_path):
    from test_orchestrator_experiment import request

    async def check(parts, lab, model):
        key = await carry_out(parts, lab, 50.0)
        for _ in range(2):
            assert (await ask(parts, "stop", candidate=key))["state"] == "cancelled"
        await asyncio.sleep(1.8)
        row, = await outcomes(parts)
        assert (row["state"], row["outcome"]) == ("cancelled", None)
        assert (await ask(parts, "evaluate", candidate=key, outcome="success"))["error"] == "cancelled"
    session(tmp_path, check, stages=on())

    async def withdrawn(parts, lab, model):
        await carry_out(parts, lab, 50.0)
        assert parts["operators"].handle(request("cancel", revision=2))[0]["ok"]
        await asyncio.sleep(2)
        row, = await outcomes(parts)
        assert (row["state"], row["outcome"]) == ("cancelled", None)
    session(tmp_path, withdrawn, stages=on())


def test_a_restart_keeps_what_was_judged_and_finishes_what_was_running(tmp_path):
    for name in ("goals", "outcomes"):
        (tmp_path / name).mkdir(mode=0o700)
    kept = {"persistence": {name: str(tmp_path / name) for name in ("goals", "outcomes")}}
    keys = []

    async def first(parts, lab, model):
        keys.append(await carry_out(parts, lab, 20.0))
    session(tmp_path, first, stages=on(window=3), **kept)
    raw = next((tmp_path / "outcomes").iterdir()).read_text()

    async def second(parts, lab, model):
        lab.values[3] = {"gain": 20.0}
        row, = await judged(parts)
        assert (row["candidate"]["id"], row["outcome"]) == (keys[0], "failure")
        found = await until(lambda: suggested(parts))
        assert found["operation"] == "Demo_set_gain"
    session(tmp_path, second, stages=on(window=3), goal=False, **kept)
    assert raw != next((tmp_path / "outcomes").iterdir()).read_text()

    async def third(parts, lab, model):
        assert [o["outcome"] for o in await outcomes(parts)] == ["failure"]
    before = next((tmp_path / "outcomes").iterdir()).read_bytes()
    session(tmp_path, third, stages=on(window=3), goal=False, **kept)
    assert next((tmp_path / "outcomes").iterdir()).read_bytes() == before


# What cannot work is named

@pytest.mark.parametrize("changes,where", [
    ({"stages": {"evaluation": RULE}}, "stages.evaluation.enabled: needs stages.planning"),
    ({"stages": {"learning": {"enabled": True}}}, "stages.learning.enabled: needs stages.evaluation"),
    ({"stages": {**on(), "learning": {"enabled": True}}}, "stages.learning.enabled: needs stages.memory"),
    ({"stages": {**on(), "memory": {"enabled": True}, "learning": {"enabled": True, "strategy": "os"}}}, "stages.learning.strategy"),
    ({"stages": on(operations=({**TUNE, "expect": []},))}, r"stages.planning.operations\[0\].expect"),
    ({"persistence": {"outcomes": "/x"}}, "persistence.outcomes")])
def test_a_wrong_choice_is_named(changes, where):
    base = {"version": 1, "controllers": [{"name": "lab", "origin": "http://a:1", "nodes": ["3", "8"], "metrics": [GAIN]}],
            "operators": [{"name": "a", "token_sha256": "0" * 64}]}
    with pytest.raises(Invalid, match=where):
        Experiment(resolve.settings({**base, **changes, "stages": {"reasoner": RULE, **changes.get("stages", {})}}))


# The book on its own

PLACE = "synthetic", "experiment"
NODE = "node:lab:3"


def reading(at, **more):
    from agentic_orchestrator.observation.metrics import MetricObservation
    row = dict(metric="gain", unit="dB", value=50.0, resource=NODE, source_id="readings-lab", producer="controller", environment_id="experiment",
               measured_at=at, valid_until=at + 30)
    row |= more
    base = {"environment_type": "synthetic", "node": "3", "received_at": at, "receipt_id": "x", "observation_id": f"o-{hash(tuple(sorted(row.items())))}"}
    names = MetricObservation.__dataclass_fields__
    return MetricObservation(**{k: v for k, v in (base | row).items() if k in names})


def book(now, store=None):
    from agentic_orchestrator.retrieval.outcomes import OutcomeBook
    return OutcomeBook(PLACE, store, window=60, clock=lambda: now[0])


def trial(**more):
    from agentic_orchestrator.retrieval.outcomes import Trial
    candidate = {"id": "c1", "goal": "g1", "revision": 2, "controller": "lab", "operation": "Demo_tune_once", "node": "3", "values": {"gain": 50},
                 "evidence": ["o-0"], "issued_at": 100, "valid_until": 400}
    return Trial(candidate | more, NODE, {"gain": 41.0}, (("gain", "dB", 45, 55),), {}, None)


def test_only_an_independent_reading_of_the_right_thing_in_time_counts():
    now = [110.0]
    kept = book(now)
    with pytest.raises(ValueError, match="invalid reporter"):
        kept.report(trial(), "alice", None, None, PLACE)
    kept.report(trial(), "operator:alice", None, None, PLACE)
    now[0] = 120.0
    good = reading(119.0)
    for wrong, reason in ((reading(119.0, resource="node:lab:8"), "wrong-scope"), (reading(119.0, environment_id="other"), "wrong-scope"),
                          (reading(119.0, unit="W"), "not-expected"), (reading(119.0, metric="power"), "not-expected"),
                          (reading(119.0, producer="operator"), "not-independent"), (reading(80.0), "stale")):
        assert kept.observe("c1", [wrong]) == [reason]
    assert kept.conclude("c1", ()).check == "unknown"
    assert kept.observe("c1", [good, good]) == ["accepted", "duplicate"] and kept.conclude("c1", ()).check == "success"
    now[0] = 175.0
    assert kept.observe("c1", [reading(174.0, value=1.0)]) == ["late"] and kept.conclude("c1", ()).after == {"gain": 50.0}


def test_a_report_after_the_end_of_a_suggestion_is_refused():
    now = [500.0]
    with pytest.raises(ValueError, match="wrong-time"):
        book(now).report(trial(), "operator:alice", None, None, PLACE)


def test_a_file_that_was_changed_or_belongs_elsewhere_is_refused(tmp_path):
    from agentic_orchestrator.goal_lifecycle.storage import FileStore
    from agentic_orchestrator.retrieval.outcomes import NAMESPACE, OutcomeBook
    store, now = FileStore(tmp_path, name="outcomes.json", namespace=NAMESPACE), [110.0]
    book(now, store).report(trial(), "operator:alice", None, None, PLACE)
    assert book(now, store).all()[0].applied["by"] == "operator:alice"
    with pytest.raises(ValueError, match="another environment"):
        OutcomeBook(("synthetic", "other"), store, window=60, clock=lambda: now[0])
    path = tmp_path / "outcomes.json"
    path.write_text(path.read_text().replace("alice", "bobby"))
    with pytest.raises(ValueError):
        book(now, store)


def test_a_strategy_that_fails_changes_no_outcome(tmp_path):
    lines = []

    async def check(parts, lab, model):
        await carry_out(parts, lab, 50.0)
        assert (await judged(parts))[0]["outcome"] == "success"
        await until(lambda: any("not-learnt" in line for line in lines))
        assert parts["loop"].status()["state"] == "running"
    session(tmp_path, check, log=lines.append, stages=on(memory={"enabled": True}, learning={"enabled": True, "strategy": "broken"}),
            extensions=Extensions(learning={"broken": lambda settings: None}))
