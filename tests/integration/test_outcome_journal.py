"""Outcome journal: receipts prove nothing, readings are independent, lessons change nothing. DUMMY data only."""

import asyncio
from dataclasses import FrozenInstanceError, asdict, replace
from itertools import permutations
import json
import subprocess
import sys
import time

import pytest

from agentic_orchestrator.goal_lifecycle.goals import GoalBook
from agentic_orchestrator.goal_lifecycle.storage import FileStore
from agentic_orchestrator.observation.metrics import MetricObservation
from agentic_orchestrator.reasoning.consult import Note
from agentic_orchestrator.reasoning.reasoner import Mock
from agentic_orchestrator.retrieval.journal import (LIMIT, MAX_RUNS, NAMESPACE, Entry, Expect, Journal, Lesson, MemoryStore,
                                                    Receipt, Ruling, Run, Seen, Used, references)
from agentic_orchestrator.retrieval.memory import Exact, Namespace, Query
from agentic_orchestrator.runtime.coordinator import configure
from agentic_orchestrator.runtime.feedback import Feedback, feedback
from test_chat_completions import later
from test_consultants import Fake, sims
from test_coordinator import FAST, Session, config, document, eventually, inspect, run
from test_decision_records import Local
from test_operator_intake import DRAFT, client, entry, launch, write
from test_reasoning import START, Case

T = 1000.0
GAIN, TEMP = Expect("gain", "dB", 5, 9), Expect("temp", "C", 0, 40)
RULE = Used("rule", "p", "r1")


class Clock:
    def __init__(self, now=T):
        self.now = now

    def __call__(self):
        return self.now


def a_run(key="r1", **changes):
    return Run(**{**dict(run=key, correlation="c1", goal="g", revision=1, environment_type="synthetic", environment_id="lab",
                         resource="x", decision="review", verdict="admit", evidence=("s0",), at=T, until=T + 60, expect=(GAIN,),
                         used=(RULE,)), **changes})


def ack(**changes):
    return Receipt(**{**dict(ref="ack1", source="app", producer="controller", correlation="c1", at=T + 1, accepted=True),
                      **changes})


def reading(value=7, at=T + 2, ref="s1", **changes):
    return MetricObservation(**{**dict(
        observation_id=ref, source_id="meter", producer="probe", environment_type="synthetic", environment_id="lab", node="x",
        resource="x", metric="gain", unit="dB", value=value, measured_at=at, received_at=at, valid_until=at + 5), **changes})


def temp(value=20, at=T + 2, ref="t1", **changes):
    return reading(value, at, ref, metric="temp", unit="C", **changes)


def journal(tmp_path=None, now=T + 3, **options):
    store = FileStore(tmp_path, name="journal.json", namespace=NAMESPACE) if tmp_path else None
    return Journal(store, clock=Clock(now), **options)


def opened(*args, about=None, **options):
    book = journal(*args, **options)
    assert book.open(about or a_run()) == "accepted"
    return book


def state(book, key="r1"):
    return next(e.state for e in book.entries() if e.run.run == key)


# What is known

@pytest.mark.parametrize("accepted", [True, False])
def test_a_receipt_alone_says_nothing_about_the_outcome(accepted):
    book = opened()
    assert state(book) == "unknown"
    assert book.receive("r1", ack(accepted=accepted)) == "accepted" and state(book) == "unknown"
    assert not book.lessons()


@pytest.mark.parametrize("value,expected", [(5, "satisfied"), (9, "satisfied"), (4.9, "failed"), (9.1, "failed")])
def test_an_independent_reading_decides_with_or_without_a_receipt(value, expected):
    book = opened()
    assert book.observe("r1", reading(value), "c1") == "accepted" and state(book) == expected
    assert book.receive("r1", ack()) == "accepted" and state(book) == expected  # the receipt came late


@pytest.mark.parametrize("gain,heat,expected", [
    (7, 20, "satisfied"), (7, 50, "partial"), (1, 20, "partial"), (1, 50, "failed"), (7, None, "partial"), (1, None, "partial")])
def test_partial_knowledge_is_partial(gain, heat, expected):
    book = opened(about=a_run(expect=(GAIN, TEMP)))
    book.observe("r1", reading(gain), "c1")
    if heat is not None:
        assert book.observe("r1", temp(heat), "c1") == "accepted"
    assert state(book) == expected


def test_nothing_expected_stays_unknown():
    book = opened(about=a_run(expect=()))
    assert book.observe("r1", reading(), "c1") == "not-expected" and state(book) == "unknown"


def test_the_newest_reading_counts_in_any_order():
    readings = reading(1, T + 1, "s1"), reading(7, T + 2, "s2"), reading(2, T + 1.5, "s3")
    for order in permutations(readings):
        book = opened()
        assert [book.observe("r1", r, "c1") for r in order] == ["accepted"] * 3 and state(book) == "satisfied"


def test_a_receipt_from_the_same_producer_removes_the_proof():
    for changes in ({"source": "meter"}, {"producer": "probe"}, {"at": T + 2}):
        book = opened()
        book.observe("r1", reading(), "c1")
        assert book.receive("r1", ack(**changes)) == "accepted" and state(book) == "unknown"


REFUSED = {
    "correlation": (reading(), "wrong-correlation", "c2"), "own-source": (reading(source_id="app"), "not-independent", "c1"),
    "own-producer": (reading(producer="controller"), "not-independent", "c1"),
    "resource": (reading(resource="y"), "wrong-scope", "c1"), "environment": (reading(environment_id="field"), "wrong-scope", "c1"),
    "type": (reading(environment_type="physical"), "wrong-scope", "c1"), "derived": (reading(source_ids=("s0",), transformation="mean"), "derived", "c1"),
    "metric": (temp(), "not-expected", "c1"), "unit": (reading(unit="W"), "not-expected", "c1"),
    "before": (reading(at=T), "stale", "c1"), "future": (reading(at=T + 9), "stale", "c1"),
    "expired": (reading(at=T + 1, valid_until=T + 3), "stale", "c1")}


@pytest.mark.parametrize("name", REFUSED)
def test_an_unsuitable_reading_does_not_count(name):
    item, reason, correlation = REFUSED[name]
    book = opened()
    book.receive("r1", ack())
    assert book.observe("r1", item, correlation) == reason and state(book) == "unknown"


def test_a_twin_never_shows_an_outcome():
    book = opened(about=a_run(environment_type="twin"))
    assert book.observe("r1", reading(environment_type="twin"), "c1") == "wrong-scope"


def test_late_duplicate_and_unknown_events():
    book = opened(about=a_run(until=T + 1.5))
    assert book.observe("r1", reading(), "c1") == "late"
    assert book.observe("r1", reading(at=T + 1.5), "c1") == "accepted"
    assert book.observe("r1", reading(8, T + 1.2), "c1") == "duplicate"
    assert book.receive("r1", ack(at=T + 2)) == "accepted" and book.receive("r1", ack(at=T + 2)) == "duplicate"
    assert book.receive("r1", ack(ref="ack2")) == "conflict" and book.receive("r9", ack()) == "unknown-run"
    assert book.observe("r9", reading(), "c1") == book.revoke("r9") == "unknown-run"
    assert book.receive("r1", ack(correlation="c2")) == "wrong-correlation"
    other = opened()
    assert other.receive("r1", ack(at=T - 1)) == other.receive("r1", ack(at=T + 4)) == "wrong-time"
    assert book.open(a_run(until=T + 1.5)) == "duplicate" and len(book.entries()) == 1
    with pytest.raises(ValueError):
        book.open(a_run())


def test_readings_per_run_are_bounded():
    book = opened()
    found = [book.observe("r1", reading(at=T + 1 + n / 100, ref=f"s{n}"), "c1") for n in range(LIMIT + 1)]
    assert found == ["accepted"] * LIMIT + ["full"]


def test_a_revoked_run_stays_as_history_only():
    book = opened()
    book.observe("r1", reading(), "c1")
    assert book.lessons() and book.revoke("r1") == "accepted"
    assert not book.lessons() and state(book) == "satisfied" and book.entries()[0].revoked
    assert book.observe("r1", reading(ref="s2"), "c1") == book.receive("r1", ack()) == "revoked"


# Storage

def test_a_restart_restores_the_same_journal_and_nothing_else(tmp_path):
    book = opened(tmp_path, about=a_run(expect=(GAIN, TEMP)))
    book.receive("r1", ack())
    book.observe("r1", reading(), "c1")
    book.rule(book.lessons()[0], "alice", "change")
    again = journal(tmp_path)
    assert again.entries() == book.entries() and again.rulings == book.rulings and again.lessons() == book.lessons()
    raw = (tmp_path / "journal.json").read_bytes()
    assert again.observe("r1", reading(), "c1") == "duplicate" and (tmp_path / "journal.json").read_bytes() == raw
    assert again.observe("r1", temp(), "c1") == "accepted" and state(book) == "satisfied"  # both see one file


def test_retention_is_bounded(tmp_path):
    book = journal(tmp_path, runs=2, keep=10)
    for n in range(4):
        book.open(a_run(f"r{n}", at=T + n / 2, until=T + 9))
    assert [e.run.run for e in book.entries()] == ["r2", "r3"] and json.loads(book.export())["dropped"] == 2
    book._clock.now = T + 11
    assert [e.run.run for e in book.entries()] == ["r3"]
    assert len(journal(tmp_path, now=T + 11, runs=1, keep=100).entries()) == 1


def test_export_and_deletion(tmp_path):
    book = opened(tmp_path)
    book.open(a_run("r2"))
    book.observe("r1", reading(), "c1")
    book.rule(book.lessons()[0], "alice", "keep")
    doc = json.loads(book.export())
    assert (doc["namespace"], doc["schema"], [r["state"] for r in doc["runs"]]) == (NAMESPACE, 1, ["satisfied", "unknown"])
    assert book.delete("r1", "r9") == 1 and [e.run.run for e in book.entries()] == ["r2"] and book.rulings
    assert book.delete() == 1 and not book.entries() and not book.rulings
    assert "r2" not in (tmp_path / "journal.json").read_text()


def stored(tmp_path):
    book = opened(tmp_path)
    book.receive("r1", ack())
    book.observe("r1", reading(), "c1")
    book.rule(book.lessons()[0], "alice", "keep")
    return json.loads((tmp_path / "journal.json").read_bytes())["payload"]


CORRUPT = [
    lambda p: p.update(schema=2), lambda p: p.update(schema=True), lambda p: p.pop("dropped"), lambda p: p.update(dropped=-1),
    lambda p: p.update(dropped="1"), lambda p: p.update(dropped=0.0), lambda p: p.update(x=1), lambda p: p.update(runs={}), lambda p: p.update(runs=[1]),
    lambda p: p["runs"].append(p["runs"][0]), lambda p: p.update(runs=p["runs"] * (MAX_RUNS + 1)),
    lambda p: p["runs"][0].update(authorized=True), lambda p: p["runs"][0].pop("receipt"), lambda p: p["runs"][0].update(revoked=0),
    lambda p: p["runs"][0].update(seen=None), lambda p: p["runs"][0]["seen"][0].update(value="x"),
    lambda p: p["runs"][0]["seen"][0].update(measured_at=None), lambda p: p["runs"][0]["run"].update(revision=0),
    lambda p: p["runs"][0]["run"].update(evidence="s0"), lambda p: p["runs"][0]["run"].update(until=0),
    lambda p: p["runs"][0]["run"].update(at=T + 50), lambda p: p["runs"][0]["receipt"].update(accepted=1),
    lambda p: p["runs"][0]["run"]["used"][0].update(kind="x"), lambda p: p["rulings"][0].update(ruling="act"), lambda p: p["rulings"][0].update(reviewer="")]


@pytest.mark.parametrize("change", CORRUPT)
def test_a_corrupt_journal_is_refused_and_kept(tmp_path, change):
    payload = stored(tmp_path)
    change(payload)
    FileStore(tmp_path, name="journal.json", namespace=NAMESPACE).write(NAMESPACE, payload)
    raw = (tmp_path / "journal.json").read_bytes()
    with pytest.raises(ValueError):
        journal(tmp_path)
    assert (tmp_path / "journal.json").read_bytes() == raw


@pytest.mark.parametrize("raw", [b"", b"{}", b"\xff", b"[]"])
def test_a_damaged_file_is_refused(tmp_path, raw):
    (tmp_path / "journal.json").write_bytes(raw)
    with pytest.raises(ValueError):
        journal(tmp_path)


def test_the_goal_store_and_the_journal_do_not_mix(tmp_path):
    opened(tmp_path)
    with pytest.raises(ValueError):
        FileStore(tmp_path).read("agentic_orchestrator.goals")
    with pytest.raises(ValueError):
        FileStore(tmp_path, name="journal.json", namespace=NAMESPACE).read("agentic_orchestrator.goals")
    with pytest.raises(ValueError):
        FileStore(tmp_path, name="journal.json", namespace=NAMESPACE).write("agentic_orchestrator.goals", {})


def test_an_empty_journal_directory_still_has_one_namespace(tmp_path):
    with pytest.raises(ValueError):
        FileStore(tmp_path, name="journal.json", namespace=NAMESPACE).read("agentic_orchestrator.goals")


def test_a_failed_write_changes_nothing(tmp_path):
    class Full(MemoryStore):
        def write(self, key, value, tags=None):
            if self._rows:
                raise OSError("full")
            super().write(key, value)
    book = Journal(Full(), clock=Clock(T + 3))
    with pytest.raises(OSError):
        book.open(a_run())
    assert not book.entries()


def test_a_clock_that_moved_back_is_refused(tmp_path):
    opened(tmp_path)
    for now in (T - 1, float("nan"), None):
        with pytest.raises(ValueError):
            journal(tmp_path, now=now)
    with pytest.raises(ValueError):
        journal().open(a_run(at=T + 4))


@pytest.mark.parametrize("make", [
    lambda: Expect("", "dB", 0, 1), lambda: Expect("g", "", 0, 1), lambda: Expect("g", "dB", 1, 0), lambda: Expect("g", "dB", 0, "1"),
    lambda: Expect("g", "dB", None, 1), lambda: Used("model", "p", "1"), lambda: Used("rule", "", "1"), lambda: Used("rule", "p", ""),
    lambda: Used("rule", "p", 1), lambda: a_run(""), lambda: a_run(correlation=""), lambda: a_run(goal=1), lambda: a_run(decision=""),
    lambda: a_run(resource="a b"), lambda: a_run(verdict=""), lambda: a_run(revision=True), lambda: a_run(environment_type="x"),
    lambda: a_run(evidence=[]), lambda: a_run(evidence=("",)), lambda: a_run(at=-1), lambda: a_run(until=T), lambda: a_run(until=T + 86401),
    lambda: a_run(expect=(GAIN, GAIN)), lambda: a_run(expect=(1,)), lambda: a_run(used=(1,)), lambda: ack(ref=""), lambda: ack(source=1),
    lambda: ack(producer=""), lambda: ack(at="x"), lambda: ack(accepted=1), lambda: Seen("s", "m", "p", "g", True, 1, 2),
    lambda: Seen("", "m", "p", "g", 1, 1, 2), lambda: Entry(None), lambda: Entry(a_run(), receipt=1), lambda: Entry(a_run(), seen=(1,)),
    lambda: Entry(a_run(), revoked=0), lambda: Ruling(1, "b", "a", "keep", 1), lambda: Ruling(RULE, "b", "a", "apply", 1),
    lambda: Journal(runs=0), lambda: Journal(runs=MAX_RUNS + 1), lambda: Journal(runs="1"), lambda: Journal(keep=0),
    lambda: Journal(keep=10**9), lambda: Journal(keep="1"), lambda: journal().open(1), lambda: opened().receive("r1", 1),
    lambda: opened().observe("r1", 1, "c1")])
def test_wrong_values_are_refused(make):
    with pytest.raises(ValueError):
        make()


# Learning

def test_a_lesson_only_counts_verified_outcomes_for_an_exact_version():
    other, book = replace(RULE, version="r2"), journal()
    for key, value, used in (("a", 7, RULE), ("b", 1, RULE), ("c", 7, other), ("d", None, RULE)):
        book.open(a_run(key, correlation=key, used=(used,)))
        if value is not None:
            book.observe(key, reading(value), key)
    book.observe("a", reading(1, T + 2.5, "s2"), "a")
    book.observe("b", reading(7, T + 2.5, "s2"), "b")
    swapped = book.lessons()[0]
    assert swapped.counts == (("failed", 1), ("satisfied", 1))
    book.observe("a", reading(7, T + 2.6, "s3"), "a")
    book.observe("b", reading(1, T + 2.6, "s3"), "b")
    first, second = book.lessons()
    assert first.counts == swapped.counts and first.basis != swapped.basis
    assert (first.used, first.counts, first.status) == (RULE, (("failed", 1), ("satisfied", 1)), "candidate")
    assert (second.used, second.counts) == (other, (("satisfied", 1),))


def test_a_ruling_is_only_a_note_about_an_exact_lesson():
    book = opened()
    book.observe("r1", reading(), "c1")
    lesson, = book.lessons()
    before = book.entries()
    assert book.rule(lesson, "alice", "retire") == Ruling(RULE, lesson.basis, "alice", "retire", T + 3)
    assert book.entries() == before and book.lessons() == (lesson,)
    with pytest.raises(ValueError):
        book.rule(lesson, "alice", "apply")
    with pytest.raises(ValueError):
        book.rule(replace(lesson, counts=(("satisfied", 9),)), "alice", "keep")
    book.observe("r1", reading(1, T + 2.5, "s2"), "c1")
    with pytest.raises(ValueError):
        book.rule(lesson, "alice", "keep")  # it rests on other outcomes now
    with pytest.raises(FrozenInstanceError):
        lesson.status = "active"
    for _ in range(LIMIT + 2):
        book.rule(book.lessons()[0], "alice", "keep")
    assert len(book.rulings) == LIMIT


def test_references_need_a_goal_that_still_stands():
    case = Case(Mock())
    clock = Clock(START + 2)
    book = Journal(clock=clock)
    space = Namespace("o", "synthetic", "lab")
    for key, value in (("r1", 7), ("r2", 1), ("r3", None)):
        book.open(a_run(key, goal="a", at=START, until=START + 60))
        if value is not None:
            book.observe(key, reading(value, START + 1, key + "s"), "c1")
    memory = Exact(space, references(book, case.book, space, confidence=0.5), lambda: case.book._clock())
    query = Query("o", "synthetic", "lab", "a", "x", 5, 0, 32)
    case.now += 2
    found = memory.retrieve(query)
    assert [(r.event, r.decision, r.category, r.provenance, r.confidence) for r in found] == [
        ("r1s", "r1", "evidence", "meter", 0.5), ("r2s", "r2", "evidence", "meter", 0.5)]
    book.revoke("r2")
    assert [r.decision for r in memory.retrieve(query)] == ["r1"]
    assert not references(book, case.book, Namespace("o", "synthetic", "field"))()
    assert not references(book, GoalBook(case.book._clock, {}), space)()  # a new goal book restores nothing
    case.book.cancel("alice", "a", 1, "gone", revoke=True)
    assert not memory.retrieve(query)


def test_references_are_bounded_and_match_the_revision():
    case = Case(Mock())
    book = Journal(clock=Clock(START + 2))
    space = Namespace("o", "synthetic", "lab")
    for n in range(LIMIT + 3):
        book.open(a_run(f"r{n}", goal="a", at=START, until=START + 60))
        book.observe(f"r{n}", reading(at=START + 1 + n / 100, ref=f"s{n}"), "c1")
    book.open(a_run("old", goal="a", revision=2, at=START, until=START + 60))
    book.observe("old", reading(at=START + 1.9, ref="old"), "c1")
    case.book.create("alice", replace(case.book.inspect("a").goal, record_id="d", state="draft"), "create-d")
    book.open(a_run("draft", goal="d", at=START, until=START + 60))
    book.observe("draft", reading(at=START + 1.9, ref="draft"), "c1")
    book.open(a_run("half", goal="a", at=START, until=START + 60, expect=(GAIN, TEMP)))
    book.observe("half", reading(at=START + 1.9, ref="half"), "c1")
    found = references(book, case.book, space)()
    assert [r.event for r in found] == [f"s{n}" for n in range(LIMIT + 2, 2, -1)]


# The loop

def beside(kept, link=None, consultants=None, **options):
    s = Session(limits=FAST, **options)
    s.loop._journal = kept
    if link:
        from agentic_orchestrator.runtime.decisions import DecisionDesk
        s.loop._desk = DecisionDesk(s.book, s.collector, link, timeout=0.3)
    if consultants:
        from agentic_orchestrator.reasoning.consult import Panel
        s.loop._panel = Panel(consultants, timeout=0.3)
    return s


def proposed(s):
    return [r for r in s.loop.status()["results"] if r["reason"] == "proposed"]


@run
async def test_the_loop_opens_a_run_that_trusted_code_can_complete():
    kept = Feedback(Journal(), expect={"x": (GAIN,)}, window=30)
    async with beside(kept, Local(clock=time.time), sims(Fake())) as s:
        s.probe.sample(20)
        await s.until(lambda: proposed(s))
        row, = proposed(s)
        found, = kept.journal.entries()
        assert found.run.run == row["run"] == row["decision"]["candidate"]["id"] and found.state == "unknown"
        assert (found.run.verdict, found.run.evidence, found.run.expect) == ("admit", tuple(row["evidence"]), (GAIN,))
        assert found.run.used == (Used("rule", "v", "r1"), Used("twin", "dummy-twin", "1.0.0")) and found.run.until == found.run.at + 30
        line, = [json.loads(text) for text in s.lines if "proposed" in text]
        assert line["run"] == row["run"] and "Private" not in kept.journal.export()
        before = s.book.changes()
        await asyncio.sleep(0.01)
        s.probe.sample(7)
        assert kept.journal.observe(row["run"], s.probe.latest["x"], row["run"]) == "accepted"
        assert s.loop.status()["journal"] == {
            "runs": 1, "states": {"unknown": 0, "partial": 0, "satisfied": 1, "failed": 0}, "available": True, "failures": 0}
        assert s.book.changes() == before


@run
async def test_only_a_finished_review_opens_a_run():
    async def silent(review):
        return "nonsense"
    kept = Feedback(Journal())
    async with beside(kept, adviser=silent) as s:
        s.probe.sample(20)
        await s.until(lambda: s.loop.status()["counts"].get("malformed"))
        assert not kept.journal.entries() and not any("run" in r for r in s.loop.status()["results"])
        assert s.loop.status()["journal"]["failures"] == 0


@run
async def test_a_broken_journal_does_not_stop_the_loop():
    class Broken(MemoryStore):
        broken = False

        def read(self, query):
            if self.broken:
                raise OSError("private")
            return super().read(query)
    store = Broken()
    kept = Feedback(Journal(store))
    async with beside(kept) as s:
        store.broken = True
        s.probe.sample(20)
        await s.until(lambda: proposed(s))
        assert proposed(s)[0]["run"] is None and "private" not in "".join(s.lines)
        assert s.loop.status()["journal"]["available"] is False and s.loop.status()["journal"]["failures"] == 1


def test_a_run_names_the_exact_versions_that_were_used():
    kept = Feedback(Journal(clock=lambda: START), clock=lambda: START)
    notes = (Note("a", "skill", "noted", {"skill": "s", "version": "1.0.0"}), Note("b", "simulation", "noted", {"twin": "t", "version": "2+x"}),
             Note("c", "skill", "refused"), Note("d", "consultant", "noted", {}))
    record = {"candidate": None, "policy": "p", "rule": "r1", "verdict": "deny"}
    key = kept.review(Case(Mock()).review, "review", notes, record)
    found, = kept.journal.entries()
    assert (found.run.run, found.run.verdict, found.run.expect) == (key, "deny", ())
    assert found.run.used == (RULE, Used("skill", "s", "1.0.0"), Used("twin", "t", "2+x"))


# Configuration

def test_the_journal_is_optional_in_the_coordinator_file(tmp_path):
    book = GoalBook(None, {})
    assert "journal" not in configure(document(), book).status()
    assert configure(document(journal={}), book).status()["journal"]["runs"] == 0
    setting = {"path": str(tmp_path), "runs": 5, "keep": 60, "window": 5, "expect": {"node:3": [asdict(GAIN)]}}
    kept = configure(document(journal=setting), book)._journal
    assert (kept.journal._limit, kept.journal._keep, kept._window, kept._expect) == (5, 60, 5, {"node:3": (GAIN,)})
    assert (tmp_path / "journal.json").exists()
    for wrong in (1, {"x": 1}, {"runs": 0}, {"keep": -1}, {"window": 0}, {"window": 86401}, {"window": "5"}, {"path": "relative"},
                  {"path": 1}, {"expect": []}, {"expect": {"a b": []}}, {"expect": {"x": {}}}, {"expect": {"x": [1]}},
                  {"expect": {"x": [{"metric": "gain"}]}}, {"expect": {"x": [asdict(GAIN)] * 2}}):
        with pytest.raises(ValueError):
            configure(document(journal=wrong), book)
    with pytest.raises(OSError):
        configure(document(journal={"path": str(tmp_path / "none")}), book)


def test_the_service_keeps_runs_across_a_restart_without_restoring_authority(tmp_path):
    (tmp_path / "journal").mkdir()
    env = {"AGENTIC_INSPECTION": "true", "AGENTIC_GOAL_INTAKE": write(tmp_path / "operators.json", entry())}
    env["AGENTIC_COORDINATOR"] = config(tmp_path / "loop.json", document(journal={"path": str(tmp_path / "journal")}))
    first = launch(tmp_path, **env)
    try:
        assert client(first, {**DRAFT, "expires_at": later()})[0] == 0
        assert client(first, {"action": "activate", "goal": "g1", "revision": 1, "request_id": "r2"})[0] == 0
        eventually(lambda: inspect(first)["reviews"]["journal"]["runs"])
    finally:
        first.terminate()
        assert first.communicate(timeout=10)[1] == ""
    kept = len(feedback({"path": str(tmp_path / "journal")}).journal.entries())
    second = launch(tmp_path, **env)
    try:
        found = eventually(lambda: inspect(second))
        assert found["reviews"]["journal"]["runs"] == kept >= 1 and not found["reviews"]["results"]
        assert DRAFT["text"] not in (tmp_path / "journal" / "journal.json").read_text()
    finally:
        second.terminate()
        assert second.communicate(timeout=10)[1] == ""


def test_a_damaged_journal_stops_the_service_before_it_starts(tmp_path):
    (tmp_path / "journal").mkdir()
    (tmp_path / "journal" / "journal.json").write_text("{}")
    path = config(tmp_path / "loop.json", document(journal={"path": str(tmp_path / "journal")}))
    process = launch(tmp_path, False, AGENTIC_GOAL_INTAKE=write(tmp_path / "operators.json", entry()), AGENTIC_COORDINATOR=path)
    out, err = process.communicate(timeout=10)
    assert (process.returncode, err) == (2, "Invalid coordinator configuration\n")


def test_the_journal_loads_only_when_configured():
    code = ("import sys\nfrom agentic_orchestrator.runtime import coordinator, service\n"
            "assert not [m for m in sys.modules if 'journal' in m or 'feedback' in m]")
    assert subprocess.run([sys.executable, "-S", "-c", code], timeout=30).returncode == 0
