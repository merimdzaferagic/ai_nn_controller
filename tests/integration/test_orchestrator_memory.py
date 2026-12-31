"""The current context, its history, the journal and what was learnt are kept apart, and each is optional."""

import asyncio
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import Lab, advice, lab_settings, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.retrieval.experience import ExperienceMemory, Refused  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402
from agentic_orchestrator.runtime.extensions import Extensions  # noqa: E402
from test_orchestrator_cycle import RULE, TUNE, asked, cycles, is_plan, session  # noqa: E402
from test_orchestrator_experiment import results  # noqa: E402

LLM = {"reasoner": {"enabled": True}, "planning": {"enabled": False}}
PLACE = "synthetic", "experiment"
HERE = {"goal": "g1", "resource": "node:lab:3"}


def told(message):
    """Return what the reasoner was told from the memory, or None if there was no such part."""
    return json.loads(message["messages"][1]["content"]).get("memory")


def store(tmp_path, name):
    path = tmp_path / name
    path.mkdir(exist_ok=True)
    return str(path)


# Off is off

def test_without_any_of_it_nothing_is_kept_or_written(tmp_path):
    kept = []

    async def check(parts, lab, model):
        await until(lambda: len(results(parts)) >= 2)
        kept.extend(parts.names)
        status = parts["context"].status()
        assert status["state"] == "ready" and "stored" not in status and "journal" not in parts["loop"].status()
        assert (await parts["operators"].answer(asked("notes")))[0] == {"ok": False, "error": "invalid"}
        found, _ = await parts["operators"].answer(asked("context"))
        assert found["current"]["state"] == "ready" and found["history"] == []
    session(tmp_path, check, stages=LLM, answer=lambda m: told(m) is None and advice(m))
    assert "memory" not in kept and "journal" not in kept and [p.name for p in tmp_path.iterdir()] == ["alice.token"]


# The current context and its history

def test_the_current_context_can_be_seen_and_its_history_is_optional(tmp_path):
    async def check(parts, lab, model):
        answer = parts["operators"].answer
        found, _ = await answer(asked("context"))
        now = found["current"]
        assert now["nodes"] == ["node:lab:3", "node:lab:8"] and now["applications"] == [{"app": "Demo", "controller": "lab", "state": "running", "nodes": ["3", "8"]}]
        assert now["generation"] >= 1 and now["at"] < now["until"] and now["gaps"] == []
        assert "41.0" not in json.dumps(found)    # measured values are not part of it
        lab.apps = {"Demo": (3, 8), "Late": (3,)}
        await until(lambda: any(a.name == "Late" for a in parts["context"].snapshot(True).applications))
        history = (await until_answer(answer, lambda f: any(h["changes"].get("added") for h in f["history"])))["history"]
        new = next(h for h in history if h["changes"].get("added"))
        assert history[0]["first_seen"] < new["first_seen"] and history[0]["changes"] == {}
        late, _ = await answer(asked("context", since=new["first_seen"]))
        shown = [h["digest"] for h in late["history"]]
        assert new["digest"] in shown and history[0]["digest"] not in shown
        assert (await answer(asked("context", since="x")))[0] == {"ok": False, "error": "invalid"}
    where = store(tmp_path, "context")
    session(tmp_path, check, stages=LLM, context={"every": 0.2, "wait": 2, "history": 4}, persistence={"context": where})

    async def again(parts, lab, model):
        found, _ = await parts["operators"].answer(asked("context"))
        assert len(found["history"]) >= 2
    session(tmp_path, again, stages=LLM, context={"every": 0.2, "wait": 2, "history": 4}, persistence={"context": where})


async def until_answer(answer, condition):
    async with asyncio.timeout(8):
        while not condition(found := (await answer(asked("context")))[0]):
            await asyncio.sleep(0.05)
    return found


def test_the_journal_is_kept_on_its_own(tmp_path):
    where = store(tmp_path, "journal")

    async def check(parts, lab, model):
        await until(lambda: results(parts) and results(parts)[0].get("run"))
        assert "stored" not in parts["context"].status()
    session(tmp_path, check, stages=LLM, persistence={"journal": where})
    before = json.loads((tmp_path / "journal/journal.json").read_text())["payload"]["runs"]

    async def again(parts, lab, model):
        await until(lambda: len(results(parts)) >= 1)
    session(tmp_path, again, stages=LLM, persistence={"journal": where})
    after = json.loads((tmp_path / "journal/journal.json").read_text())["payload"]["runs"]
    assert before and after[:len(before)] == before and len(after) > len(before)


# Experience

NOTE = {"name": "site", "text": "Node 3 is next to a window.", "origin": "handbook", "version": 2}


def test_a_note_of_the_file_reaches_the_reasoner_as_history(tmp_path):
    seen = []

    def answer(message):
        if is_plan(message):
            seen.append(("plan", json.loads(message["messages"][1]["content"]).get("earlier")))
            return {"operation": None, "inputs": [], "purpose": "", "uncertainty": 0}
        seen.append(("judge", told(message)))
        assert '"memory"' in message["messages"][0]["content"]
        return advice(message)

    async def check(parts, lab, model):
        await until(lambda: {"judge", "plan"} <= dict(seen).keys())
    session(tmp_path, check, answer=answer, stages={"reasoner": {"enabled": True}, "planning": {"enabled": True, "operations": [TUNE]},
                                                    "memory": {"enabled": True, "notes": [NOTE, {**NOTE, "name": "far", "nodes": [8]}]}})
    rows = dict(seen)
    assert [r["text"] for r in rows["plan"]] == [NOTE["text"]] and [(r["kind"], r["text"], r["origin"], r["version"]) for r in rows["judge"]] == [
        ("note", NOTE["text"], "handbook", 2)]


def test_a_model_that_may_not_see_words_gets_no_notes(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: model.seen)
    _, model = session(tmp_path, check, stages={**LLM, "memory": {"enabled": True, "notes": [NOTE]}}, models={"default": {"model": "dummy", "timeout": 2, "goal_text": False}})
    assert told(model.seen[0]) is None and "window" not in json.dumps(model.seen)


@pytest.mark.parametrize("backend", ["memory", "file", "mine"])
def test_a_note_of_an_operator_is_used_and_can_be_revoked_with_every_backend(tmp_path, backend):
    rows = []

    class Mine:
        """Another store, for example a database. It has the same three methods."""

        def transaction(self):
            from contextlib import nullcontext
            return nullcontext()

        def read(self, query):
            return list(rows)

        def write(self, key, value, tags=None):
            rows[:] = [json.loads(json.dumps(value))]

    stage = {**LLM, "memory": {"enabled": True, "backend": backend}}
    where = {"persistence": {"memory": store(tmp_path, "memory")}} if backend == "file" else {}

    async def check(parts, lab, model):
        answer = parts["operators"].answer
        done, _ = await answer(asked("note", goal="g1", text="The antenna was moved."))
        await until(lambda: any(told(m) for m in model.seen))
        row, = next(told(m) for m in reversed(model.seen) if told(m))
        assert (row["text"], row["origin"]) == ("The antenna was moved.", "operator:alice") and row["age_seconds"] < 10
        listed, _ = await answer(asked("notes"))
        assert [n["id"] for n in listed["notes"]] == [done["id"]]
        assert (await answer(asked("note", goal="g9", text="x")))[0] == {"ok": False, "error": "not-found"}
        assert (await answer(asked("note", goal="g1", text="")))[0] == {"ok": False, "error": "invalid"}
        assert (await answer(asked("forget", id=done["id"])))[0]["ok"]
        assert (await answer(asked("forget", id=done["id"])))[0] == {"ok": False, "error": "not-found"}
        count = len(model.seen)
        await until(lambda: len(model.seen) >= count + 2)
        assert told(model.seen[-1]) in (None, [])
        await answer(asked("note", goal="g1", text="It stays."))
    session(tmp_path, check, stages=stage, extensions=Extensions(memory={"mine": lambda settings: Mine()}), **where)
    assert bool(rows) is (backend == "mine") and (tmp_path / "memory/memory.json").exists() is (backend == "file")
    if backend == "memory":
        return

    async def again(parts, lab, model):
        assert [n["text"] for n in (await parts["operators"].answer(asked("notes")))[0]["notes"]] == ["It stays."]
    session(tmp_path, again, stages=stage, extensions=Extensions(memory={"mine": lambda settings: Mine()}), **where)


def test_a_memory_that_fails_later_does_not_stop_the_reviews(tmp_path):
    lines, where = [], store(tmp_path, "memory")

    async def check(parts, lab, model):
        await until(lambda: any(told(m) for m in model.seen))
        (Path(where) / "memory.json").write_text("{}")
        count = len(model.seen)
        await until(lambda: len(model.seen) >= count + 3)
        assert told(model.seen[-1]) is None and results(parts)[-1]["context"]["answer"]
        assert (await parts["operators"].answer(asked("note", goal="g1", text="x")))[0]["ok"] is False
        assert (Path(where) / "memory.json").read_text() == "{}"    # nothing was written over it
    session(tmp_path, check, log=lines.append, persistence={"memory": where},
            stages={**LLM, "memory": {"enabled": True, "backend": "file", "notes": [NOTE]}})
    assert sum(json.loads(line).get("memory") == "failed" for line in lines) == 1


def test_a_note_that_contradicts_its_stored_version_is_named(tmp_path):
    where = {"persistence": {"memory": store(tmp_path, "memory")}}
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"

    def build(text):
        doc = lab_settings(lab, tmp_path, stages={"reasoner": RULE, "memory": {
            "enabled": True, "backend": "file", "notes": [NOTE | {"text": text}]}}, **where)
        return Experiment(resolve.settings(doc))._memory()
    build("a")
    build("a")
    with pytest.raises(resolve.Invalid, match=r"stages.memory.notes\[0\].version"):
        build("b")


def test_a_restart_with_every_store_does_not_bring_back_a_suggestion(tmp_path):
    where = {name: store(tmp_path, name) for name in ("goals", "context", "journal", "memory")}
    more = {"persistence": where, "context": {"every": 0.2, "wait": 2, "history": 4},
            "stages": {"planning": {**RULE, "operations": [TUNE]}, "memory": {"enabled": True, "backend": "file"}}}

    async def check(parts, lab, model):
        await until(lambda: any(c.get("candidate") for c in cycles(parts)))
        assert (await parts["operators"].answer(asked("suggestions")))[0]["suggestions"]
    session(tmp_path, check, **more)

    async def again(parts, lab, model):
        assert parts["goals"].inspect("g1").goal.state == "active"
        assert (await parts["operators"].answer(asked("suggestions")))[0]["suggestions"] == [] and not lab.calls
    session(tmp_path, again, goal=False, **more)


# The memory itself

class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def memory(clock=None, **options):
    return ExperienceMemory(PLACE, clock=clock or Clock(), **options)


def test_it_forgets_by_time_number_and_revocation():
    clock = Clock()
    kept = memory(clock, entries=2, lifetime=100)
    first = kept.add("note", "a", "operator:alice", **HERE)
    clock.now += 60
    second = kept.add("note", "b", "operator:alice", **HERE)
    assert [e.text for e in kept.recall(**HERE)] == ["b", "a"]
    clock.now += 60
    assert [e.text for e in kept.recall(**HERE)] == ["b"] and kept.status()["entries"] == 1
    kept.add("lesson", "c", "evaluation", **HERE)
    kept.add("note", "d", "operator:alice", seconds=5, **HERE)
    assert [e.text for e in kept.recall(**HERE)] == ["d", "c"]
    clock.now += 6
    assert [e.text for e in kept.recall(**HERE)] == ["c"]
    assert not kept.revoke(first.id) and not kept.revoke(second.id)
    assert kept.revoke(kept.recall(**HERE)[0].id) and kept.recall(**HERE) == ()


def test_only_what_fits_the_goal_and_node_is_told():
    kept = memory()
    kept.add("note", "all", "handbook")
    kept.add("note", "node", "handbook", resource="node:lab:3")
    kept.add("note", "other node", "handbook", resource="node:lab:8")
    kept.add("note", "other goal", "handbook", goal="g2")
    assert {e.text for e in kept.recall(**HERE)} == {"all", "node"} and {e.text for e in kept.recall(goal="g2", resource="node:lab:8")} == {"all", "other node", "other goal"}


def test_a_newer_version_takes_the_place_of_an_older_one_and_a_contradiction_is_refused():
    kept = memory()
    kept.put("site", 1, "note", "old", "handbook")
    kept.put("site", 2, "note", "new", "handbook")
    kept.put("site", 1, "note", "old", "handbook")    # an old file again
    assert [(e.text, e.version) for e in kept.recall(**HERE)] == [("new", 2)]
    with pytest.raises(Refused, match="conflict"):
        kept.put("site", 2, "note", "different", "handbook")
    kept.put("site", 1, "note", "another source", "colleague")    # both are told, each with its origin
    assert {(e.origin, e.text) for e in kept.recall(**HERE)} == {("handbook", "new"), ("colleague", "another source")}


def test_what_is_told_is_bounded():
    kept = memory(entries=64)
    for n in range(40):
        kept.add("note", f"{n} " + "x" * 400, "handbook")
    rows = kept.tell(**HERE)
    assert 0 < len(rows) <= 16 and len(json.dumps(rows)) <= 6000 and rows[0]["text"].startswith("39 ")


def test_a_damaged_or_foreign_store_is_refused(tmp_path):
    from agentic_orchestrator.context.storage import FileContextStore
    from agentic_orchestrator.retrieval.experience import NAMESPACE

    def opened(place=PLACE):
        return ExperienceMemory(place, FileContextStore(tmp_path, name="memory.json", namespace=NAMESPACE), clock=Clock())
    opened().add("note", "a", "handbook")
    with pytest.raises(ValueError, match="another environment"):
        opened(("synthetic", "other"))
    (tmp_path / "memory.json").write_text("{}")
    with pytest.raises(ValueError):
        opened()


# The configuration

@pytest.mark.parametrize("changes, where", [
    ({"stages": {"reasoner": RULE, "memory": {"enabled": True, "backend": "file"}}}, "persistence.memory"),
    ({"stages": {"reasoner": RULE, "memory": {"enabled": True}}, "persistence": {"memory": "/x"}}, "persistence.memory"),
    ({"stages": {"reasoner": RULE}, "persistence": {"memory": "/x"}}, "persistence.memory"),
    ({"stages": {"reasoner": RULE, "memory": {"enabled": True, "backend": "strange"}}}, "stages.memory.backend"),
    ({"persistence": {"context": "/x"}}, "persistence.context"), ({"stages": {}, "persistence": {"journal": "/x"}}, "persistence.journal"),
    ({"stages": {"reasoner": RULE, "memory": {"enabled": True, "notes": [NOTE | {"nodes": [94]}]}}}, r"stages.memory.notes\[0\].nodes"),
    ({"stages": {"reasoner": RULE, "memory": {"enabled": True, "notes": [NOTE | {"expires": "tomorrow"}]}}}, r"stages.memory.notes\[0\].expires"),
    ({"stages": {"memory": {"enabled": True}}}, "stages.memory.enabled")])
def test_a_combination_that_would_keep_nothing_is_named(tmp_path, changes, where):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    with pytest.raises(resolve.Invalid, match=where):
        Experiment(resolve.settings(lab_settings(lab, tmp_path, **changes)))
