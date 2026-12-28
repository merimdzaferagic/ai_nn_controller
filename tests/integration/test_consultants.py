"""Optional notes beside a review, from skills and simulation twins. DUMMY fixtures only."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

import pytest

from agentic_orchestrator.catalogue import skill_catalogue
from agentic_orchestrator.catalogue.consultant import SkillConsultant
from agentic_orchestrator.catalogue.dummy_packages import EVALUATORS, HANDLERS
from agentic_orchestrator.goal_lifecycle.goals import GoalBook
from agentic_orchestrator.observation.collector import Need
from agentic_orchestrator.reasoning.consult import Abstain, Consultant, Note, Panel
from agentic_orchestrator.reasoning.reasoner import Mock
from agentic_orchestrator.runtime.coordinator import Limits, configure
from agentic_orchestrator.twin_adapter.simulation import Case as Reference, Profile, Quantity, Twin, simulations
from test_coordinator import FAST, Session, config, document, eventually, inspect, run
from test_operator_intake import DRAFT, client, entry, launch, write
from test_chat_completions import later
from test_reasoning import START, Case

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "agentic_orchestrator" / "dummy_twin" / "server.py"
QUANTITY = {"unit": "dB", "low": 0, "high": 99}


def profile(**changes):
    return {**{
        "twin": "dummy-twin", "version": "1.0.0", "simulation": "dummy-simulation", "environment_type": "synthetic",
        "environment_id": "lab", "resources": ["x", "y"], "fidelity": "toy", "calibration": "dummy-calibration-1",
        "calibrated_at": 0, "expires_at": 10**11, "limitations": "DUMMY. Models nothing real.",
        "inputs": {"gain": QUANTITY}, "outputs": {"score": {"unit": "points", "low": 0, "high": 100, "uncertainty": 1}},
        "cases": [{"inputs": {"gain": 3}, "outputs": {"score": 6}, "tolerance": 0.5},
                  {"inputs": {"gain": 10}, "outputs": {"score": 20}, "tolerance": 0.5}]}, **changes}


def item(kind="mock", options=None, **changes):
    return {"name": "sim", "type": kind, "options": options or {}, "profile": profile(**changes)}


class Fake(Twin):
    """Answers like the DUMMY twin, unless a test changes the reply."""

    def __init__(self, change=None, before=None):
        self.change, self.before, self.seen = change or (lambda reply: reply), before, []

    async def ask(self, question):
        self.seen.append(question)
        if self.before:
            await self.before()
        same = {k: v for k, v in question.items() if k not in ("schema", "runs")}
        return self.change({**same, "schema": "twin-reply/1", "outcome": "result", "results": [
            {"score": {"value": 2 * r["gain"], "uncertainty": 0.5}} for r in question["runs"]]})


def sims(twin, **changes):
    return simulations([item("fake", **changes)], {"fake": lambda profile: twin})


async def note(consultants, review=None, timeout=1, clock=lambda: START):
    found, = await Panel(consultants, clock=clock, timeout=timeout).ask(review or Case(Mock()).review)
    return found


def noted(twin, review=None, **changes):
    return asyncio.run(note(sims(twin, **changes), review))


# Twin

def test_a_prediction_is_marked_and_refers_to_exact_evidence():
    twin = Fake()
    found = noted(twin)
    question, = twin.seen
    assert set(question) == {"schema", "id", "twin", "version", "calibration", "simulation", "fidelity", "evidence", "runs"}
    assert (question["evidence"], question["runs"]) == (["s1"], [{"gain": 3}, {"gain": 10}, {"gain": 10}])
    assert found == Note("sim", "simulation", "noted", {
        "simulated": True, "kind": "simulation", "twin": "dummy-twin", "version": "1.0.0", "fidelity": "toy",
        "calibration": "dummy-calibration-1", "calibrated_at": 0, "expires_at": 10**11, "simulation": "dummy-simulation",
        "models": ["synthetic", "lab"], "limitations": "DUMMY. Models nothing real.", "evidence": ["s1"],
        "inputs": {"gain": {"value": 10, "unit": "dB"}},
        "predicted": {"score": {"value": 20, "uncertainty": 0.5, "unit": "points"}}, "reference_cases": 2,
        "valid_until": START + 5}, False)
    noted(twin)
    assert twin.seen[0]["id"] != twin.seen[1]["id"]


def result(value=20, uncertainty=0.5):
    return {"score": {"value": value, "uncertainty": uncertainty}}


def last(*args):
    return lambda r: {**r, "results": [*r["results"][:-1], result(*args)]}


REPLIES = {
    "id": (lambda r: {**r, "id": "0" * 32}, "mismatch"), "version": (lambda r: {**r, "version": "1.0.1"}, "mismatch"),
    "twin": (lambda r: {**r, "twin": "other"}, "mismatch"), "fidelity": (lambda r: {**r, "fidelity": "detailed"}, "mismatch"),
    "calibration": (lambda r: {**r, "calibration": "other"}, "mismatch"),
    "physical": (lambda r: {**r, "simulation": "lab"}, "mismatch"),
    "evidence": (lambda r: {**r, "evidence": ["s2"]}, "mismatch"), "no-evidence": (lambda r: {**r, "evidence": []}, "mismatch"),
    "schema": (lambda r: {**r, "schema": "twin-reply/2"}, "malformed"), "none": (lambda r: None, "malformed"),
    "extra": (lambda r: {**r, "authorized": True}, "malformed"),
    "absent": (lambda r: {k: v for k, v in r.items() if k != "fidelity"}, "malformed"),
    "outcome": (lambda r: {**r, "outcome": "act"}, "malformed"),
    "declined": (lambda r: {**r, "outcome": "abstain", "results": []}, "declined"),
    "both": (lambda r: {**r, "outcome": "abstain"}, "malformed"),
    "few": (lambda r: {**r, "results": r["results"][1:]}, "malformed"), "type": (lambda r: {**r, "results": {}}, "malformed"),
    "number": (lambda r: {**r, "results": 5}, "malformed"),
    "row": (lambda r: {**r, "results": [*r["results"][:-1], []]}, "malformed"),
    "output": (lambda r: {**r, "results": [*r["results"][:-1], {"gain": {"value": 1, "uncertainty": 0}}]}, "malformed"),
    "plain": (lambda r: {**r, "results": [*r["results"][:-1], {"score": 20}]}, "malformed"),
    "command": (lambda r: {**r, "results": [*r["results"][:-1], {"score": {**result()["score"], "command": "x"}}]},
                "malformed"),
    "text": (last("20"), "malformed"), "boolean": (last(True), "malformed"), "nan": (last(float("nan")), "malformed"),
    "sure": (last(20, None), "malformed"), "negative": (last(20, -1), "malformed"), "high": (last(101), "out-of-range"),
    "unsure": (last(20, 1.1), "too-uncertain"),
    "case": (lambda r: {**r, "results": [result(6.6), *r["results"][1:]]}, "failed-reference"),
    "second-case": (lambda r: {**r, "results": [r["results"][0], result(19), r["results"][2]]}, "failed-reference"),
}


@pytest.mark.parametrize("name", REPLIES)
def test_an_unusable_reply_gives_no_note(name):
    change, reason = REPLIES[name]
    assert noted(Fake(change)) == Note("sim", "simulation", reason)


@pytest.mark.parametrize("changes,reason", [
    ({"environment_id": "field"}, "out-of-scope"), ({"environment_type": "physical"}, "out-of-scope"),
    ({"resources": ["y"]}, "out-of-scope"), ({"inputs": {"gain": {**QUANTITY, "unit": "W"}}}, "out-of-scope"),
    ({"inputs": {"gain": {**QUANTITY, "high": 9}}, "cases": profile()["cases"][:1]}, "out-of-range"),
    ({"inputs": {"temp": QUANTITY}, "cases": [{"inputs": {"temp": 1}, "outputs": {"score": 2}, "tolerance": 0}]},
     "missing-input"),
    ({"calibrated_at": START + 1}, "expired-calibration"), ({"expires_at": START}, "expired-calibration")])
def test_a_twin_is_not_asked_outside_its_scope(changes, reason):
    twin = Fake()
    assert noted(twin, **changes).reason == reason and not twin.seen


def test_ambiguous_or_unsuitable_readings_are_not_sent():
    review, twin = Case(Mock()).review, Fake()
    reading, = review.readings
    assert noted(twin, replace(review, readings=(reading, replace(reading, observation_id="s9")))).reason == "ambiguous-input"
    assert noted(twin, replace(review, readings=(replace(reading, value=True),))).reason == "out-of-range"
    assert noted(twin, replace(review, readings=(replace(reading, value=-1),))).reason == "out-of-range"
    two = {"inputs": {"gain": QUANTITY, "temp": QUANTITY},
           "cases": [{"inputs": {"gain": 1, "temp": 1}, "outputs": {"score": 2}, "tolerance": 0}]}
    other = replace(reading, metric="temp", observation_id="s9", resource="y", node="y")
    assert noted(twin, replace(review, readings=(reading, other)), **two).reason == "ambiguous-input"
    assert noted(twin, replace(review, readings=())).reason == "no-evidence" and not twin.seen


def test_the_mock_knows_only_the_reference_cases():
    review = Case(Mock()).review
    found = asyncio.run(note(simulations([item()]), review))
    assert found.details["predicted"]["score"] == {"value": 20, "uncertainty": 0, "unit": "points"}
    other = replace(review, readings=(replace(review.readings[0], value=11),))
    assert asyncio.run(note(simulations([item()]), other)).reason == "declined"


Q = {"unit": "u", "low": 0, "high": 1}
WRONG = [
    {"twin": "a b"}, {"version": ""}, {"version": 1}, {"simulation": "lab"}, {"simulation": None}, {"resources": []},
    {"resources": "x"}, {"resources": ["a b"]}, {"resources": ["x"] * 33}, {"fidelity": "exact"}, {"fidelity": None},
    {"calibration": ""}, {"calibrated_at": -1}, {"calibrated_at": 10**11}, {"expires_at": "x"}, {"limitations": ""},
    {"limitations": " "}, {"limitations": "a\nb"}, {"limitations": "x" * 513}, {"limitations": None}, {"inputs": {}},
    {"inputs": []}, {"inputs": {"a b": Q}}, {"inputs": {"gain": {**QUANTITY, "low": 100}}}, {"outputs": {}},
    {"inputs": {"gain": {**QUANTITY, "x": 1}}}, {"inputs": {"gain": {**QUANTITY, "unit": ""}}},
    {"outputs": {f"o{n}": Q for n in range(9)}}, {"outputs": {"score": {**Q, "high": 100, "uncertainty": -1}}},
    {"outputs": {"score": {**Q, "high": True}}}, {"cases": []}, {"cases": profile()["cases"] * 9}, {"cases": [1]},
    {"cases": [{"inputs": {"gain": 3}, "outputs": {"score": 6}}]},
    {"cases": [{"inputs": {"gain": 3}, "outputs": {"score": 6}, "tolerance": -1}]},
    {"cases": [{"inputs": {"gain": 3}, "outputs": {"score": 101}, "tolerance": 1}]},
    {"cases": [{"inputs": {"gain": 100}, "outputs": {"score": 6}, "tolerance": 1}]},
    {"cases": [{"inputs": {}, "outputs": {"score": 6}, "tolerance": 1}]}, {"authorized": True}]


@pytest.mark.parametrize("changes", WRONG)
def test_a_wrong_profile_is_refused(changes):
    simulations([item()])
    with pytest.raises(ValueError):
        simulations([item(**changes)])


@pytest.mark.parametrize("values", [("a b", 0, 1), ("u", 1, 0), ("u", True, 1), ("u", 0, "1"), ("u", 0, 1, None), ("u", 0, 1, -1)])
def test_a_wrong_quantity_is_refused(values):
    Quantity("u", 0, 1, 1)
    with pytest.raises(ValueError):
        Quantity(*values)


@pytest.mark.parametrize("names", [(), ("a b",), tuple("abcdefghi")])
@pytest.mark.parametrize("group", ["inputs", "outputs"])
def test_the_number_and_names_of_quantities_are_limited(group, names):
    def build(names):
        q, v = {n: Quantity("u", 0, 1) for n in names}, dict.fromkeys(names, 1)
        one, value = {"z": Quantity("u", 0, 1)}, {"z": 1}
        shape = {"inputs": one, "outputs": one, group: q}
        case = {"inputs": value, "outputs": value, group: v}
        return Profile(**{**profile(), **shape, "resources": ("x",), "cases": (Reference(**case, tolerance=0),)})
    build("abcdefgh")
    with pytest.raises(ValueError):
        build(names)


@pytest.mark.parametrize("items", [
    None, {}, [1], [{}], [item(), item()], [{**item(), "name": "a b"}], [{**item(), "x": 1}], [item("os.system")],
    [item("mock", {"x": 1})], [item("socket")], [item("socket", {"path": "twin.sock"})], [item("socket", {"path": 1})],
    [item("socket", {"path": "/" + "x" * 100})], [{**item(), "type": []}]])
def test_a_wrong_twin_list_is_refused(items):
    with pytest.raises(ValueError):
        simulations(items)


# The DUMMY twin as a process

class Process:
    def __init__(self, path):
        self.path = str(path / "t.sock")
        self.start()

    def start(self):
        self.process = subprocess.Popen([sys.executable, "-I", "-S", SERVER, self.path, "--any-network"], text=True,
                                        stdout=subprocess.PIPE)
        assert self.process.stdout.readline() == "DUMMY twin ready\n"

    def end(self, how=signal.SIGTERM):
        self.process.send_signal(how)
        code = self.process.wait(5)
        self.process.stdout.close()
        return code


@pytest.fixture
def twin(tmp_path):
    process = Process(tmp_path)
    yield process
    if process.process.poll() is None:
        assert process.end() == 0


def over(path, **options):
    return simulations([item("socket", {"path": path})], **options)


def test_a_separate_twin_can_crash_and_return(twin):
    def reason():
        return asyncio.run(note(over(twin.path))).reason
    assert asyncio.run(note(over(twin.path))).details["predicted"]["score"]["value"] == 20
    twin.end(signal.SIGKILL)
    assert reason() == "unavailable"
    twin.start()  # over the socket that the crash left behind
    assert reason() == "noted"


def test_the_dummy_twin_survives_bad_questions(twin):
    async def send(data):
        reader, writer = await asyncio.open_unix_connection(twin.path)
        writer.write(data)
        writer.write_eof()
        found = await reader.read()
        writer.close()
        return found
    for data in (b"", b"{}\n", b"[]\n", b"x\n", b"{", b"\xff\n", b"[" * 60000 + b"\n", b"x" * 65537):
        assert asyncio.run(send(data)) == b""
    assert asyncio.run(note(over(twin.path))).reason == "noted"
    good = {"schema": "twin-request/1", **{k: profile()[k] for k in ("twin", "version", "simulation", "fidelity")},
            "calibration": "dummy-calibration-1", "id": "a", "evidence": [], "runs": []}
    assert asyncio.run(send(json.dumps(good).encode())) == b"" != asyncio.run(send(json.dumps(good).encode() + b"\n"))
    changed = simulations([item("socket", {"path": twin.path}, version="2.0.0")])
    assert asyncio.run(note(changed)).reason == "malformed"  # the twin does not answer for another version


@pytest.mark.parametrize("data,reason", [
    (b"", "malformed"), (b"{}", "malformed"), (b"[]\n", "malformed"), (b"\xff\n", "malformed"), (b'{"a":1,"a":2}\n', "malformed"),
    (b"x" * 70000, "malformed"), (b"[" * 60000 + b"\n", "malformed"), (None, "timeout")])
@run
async def test_a_bad_or_silent_socket_gives_no_note(tmp_path, data, reason):
    async def serve(reader, writer):
        await reader.readline()
        if data is None:
            await reader.read()
        writer.write(data or b"")
        writer.close()
    async with await asyncio.start_unix_server(serve, tmp_path / "s"):
        assert (await note(over(str(tmp_path / "s")), timeout=0.2)).reason == reason


@run
async def test_the_connection_is_closed_after_a_reply(tmp_path):
    closed = asyncio.Event()

    async def serve(reader, writer):
        await reader.readline()
        writer.write(b"{}\n")
        await reader.read()
        closed.set()
        writer.close()
    async with await asyncio.start_unix_server(serve, tmp_path / "s"):
        assert (await note(over(str(tmp_path / "s")))).reason == "malformed"
        await asyncio.wait_for(closed.wait(), 1)


def test_the_dummy_twin_needs_a_path_and_refuses_a_network(tmp_path):
    command = [sys.executable, "-I", "-S", SERVER]
    path = tmp_path / "s"
    for args in ([], [str(path)]):
        if args and {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}:
            # With only loopback the server should start and stay up.
            with subprocess.Popen(command + args, stdout=subprocess.PIPE) as process:
                try:
                    assert select.select([process.stdout], [], [], 5)[0]
                    assert process.stdout.readline() == b"DUMMY twin ready\n"
                    assert path.is_socket()
                    process.terminate()
                    assert process.wait(5) == 0
                finally:
                    if process.poll() is None:
                        process.kill()
        else:
            done = subprocess.run(command + args, capture_output=True, text=True, timeout=5)
            assert (done.returncode, done.stderr) == (1, "expected a socket path and no network\n")
            assert not path.exists()


# Panel

class Stuck(Consultant):
    def __init__(self, stop=True):
        self.stop, self.calls, self.free = stop, 0, asyncio.Event()

    async def consult(self, review, now, deadline):
        self.calls += 1
        while not self.free.is_set():
            try:
                await self.free.wait()
            except asyncio.CancelledError:
                if self.stop:
                    raise
        return {}


class Says(Consultant):
    def __init__(self, found):
        self.found = found

    async def consult(self, review, now, deadline):
        if isinstance(self.found, BaseException):
            raise self.found
        return self.found


@run
async def test_one_failure_does_not_affect_the_others():
    panel = Panel({"stuck": Stuck(), "broken": Says(RuntimeError("private")), "wrong": Says([1]), "good": Says({"a": 1}),
                   "none": Says(Abstain("no-opinion")), "gone": Says(asyncio.CancelledError())}, clock=lambda: START, timeout=0.1)
    began = time.monotonic()
    notes = await panel.ask(Case(Mock()).review)
    assert [(n.name, n.reason) for n in notes] == [("stuck", "timeout"), ("broken", "failed"), ("wrong", "failed"),
                                                   ("good", "noted"), ("none", "no-opinion"), ("gone", "failed")]
    assert time.monotonic() - began < 0.5 and not any(n.authorized for n in notes)


@run
async def test_a_consultant_that_does_not_stop_is_not_asked_again():
    stuck = Stuck(stop=False)
    panel, review = Panel({"stuck": stuck}, clock=lambda: START, timeout=0.05), Case(Mock()).review
    assert [(await panel.ask(review))[0].reason for _ in range(3)] == ["timeout", "busy", "busy"] and stuck.calls == 1
    assert panel.status() == {"stuck": {"kind": "consultant", "busy": True}}
    stuck.free.set()
    await asyncio.sleep(0.01)
    assert (await panel.ask(review))[0].reason == "noted"


@run
async def test_the_time_limit_never_outlives_the_evidence():
    review = Case(Mock()).review
    assert (await note({"s": Says({})}, review, clock=lambda: START + 5)).reason == "stale"
    began = time.monotonic()
    assert (await note({"s": Stuck()}, review, timeout=5, clock=lambda: START + 4.9)).reason == "timeout"
    assert time.monotonic() - began < 1


def test_a_wrong_panel_is_refused():
    for args, options in (([1], {}), ({"a": 1}, {}), ({"a b": Says({})}, {}), ({f"c{n}": Says({}) for n in range(9)}, {}),
                          ({}, {"timeout": 0}), ({}, {"timeout": "1"})):
        with pytest.raises(ValueError):
            Panel(args, **options)
    with pytest.raises(ValueError):
        Abstain("free text")


# Skills

TEXT = (ROOT / "agentic_orchestrator/skill_packages/dummy-gain-review/SKILL.md").read_text().replace(
    "synthetic-fixture/node:3", "lab/x")
KEY = "dummy-gain-review", "1.0.0", "lab/x"


def skill(tmp_path, text=TEXT, listed=None, handlers=None, evaluators=EVALUATORS, scope="lab/x", key=KEY, metric="gain",
          provenance="fixture-v1"):
    folder = tmp_path / KEY[0]
    folder.mkdir(exist_ok=True)
    (folder / "SKILL.md").write_text(text)
    digest = sha256((listed or text).encode()).hexdigest()
    handlers = (replace(HANDLERS[0], scope=scope),) if handlers is None else handlers
    book = skill_catalogue.configure("synthetic", root=str(tmp_path), evaluators=evaluators, handlers=handlers,
                                     allowed=(skill_catalogue.Allowed(*KEY, digest),), reviewer="reviewer")
    return SkillConsultant(book, *key, metric=metric, provenance=provenance), digest


def low(value=8, **changes):
    review = Case(Mock()).review
    return replace(review, readings=(replace(review.readings[0], value=value, **changes),))


def test_a_listed_skill_adds_a_note(tmp_path):
    consultant, digest = skill(tmp_path)
    found = asyncio.run(note({"skill": consultant}, low()))
    assert found == Note("skill", "skill", "noted", {
        "kind": "skill", "skill": KEY[0], "version": "1.0.0", "scope": "lab/x", "digest": digest,
        "handler": "dummy-gain-threshold@1.0.0", "evidence": ["s1"], "outputs": [{"review": True}], "reference_cases": 6,
        "approval": "pending"})
    assert asyncio.run(note({"skill": consultant}, low(2))).details["outputs"] == [{"review": False}]
    book = consultant._catalogue
    package = book.select(*KEY, now=ceil(START))
    book.approve(skill_catalogue.Approval(package.identity, "reviewer", ceil(START), ceil(START) + 60), now=ceil(START))
    assert asyncio.run(note({"skill": consultant}, low())).details["approval"] == "approved"


@pytest.mark.parametrize("options,reason", [
    ({"listed": TEXT + "x"}, "refused"), ({"text": TEXT.replace("ai-nnc-skill/1", "ai-nnc-skill/2")}, "refused"),
    ({"text": "words"}, "refused"), ({"handlers": ()}, "refused"), ({"scope": "lab/y"}, "refused"),
    ({"handlers": (replace(HANDLERS[0], scope="lab/x", compute=lambda s: {"review": "yes"}),)}, "refused"),
    ({"handlers": (replace(HANDLERS[0], scope="lab/x", compute=lambda s: {"gain": 5}),)}, "refused"),
    ({"handlers": (replace(HANDLERS[0], scope="lab/x", compute=lambda s: {"review": False}),)}, "failed-reference"),
    ({"key": ("other", "1.0.0", "lab/x")}, "refused"), ({"key": (KEY[0], "1.0.1", "lab/x")}, "refused"),
    ({"key": (KEY[0], "1.0.0", "lab/y")}, "refused"), ({"metric": "temp"}, "missing-input"),
    ({"provenance": "other"}, "refused"), ({"provenance": "a b"}, "unsuitable-evidence")])
def test_an_unknown_changed_or_unsuitable_skill_gives_no_note(tmp_path, options, reason):
    assert asyncio.run(note({"skill": skill(tmp_path, **options)[0]}, low())) == Note("skill", "skill", reason)


@pytest.mark.parametrize("changes,reason", [
    ({"value": 11}, "refused"), ({"value": 8.5}, "refused"), ({"resource": "y"}, "refused"),
    ({"environment_id": "field"}, "refused"), ({"app": "NetworkApp1"}, "unsuitable-evidence")])
def test_unsuitable_evidence_does_not_reach_a_skill(tmp_path, changes, reason):
    assert asyncio.run(note({"skill": skill(tmp_path)[0]}, low(**changes))).reason == reason


def test_a_skill_needs_a_real_catalogue():
    with pytest.raises(ValueError):
        SkillConsultant(None, *KEY, metric="gain", provenance="p")


# Loop

def beside(consultants, limits=FAST, **options):
    s = Session(limits=limits, **options)
    s.loop._panel = Panel(consultants, timeout=0.3)
    return s


def proposed(s):
    return [r for r in s.loop.status()["results"] if r["reason"] == "proposed"]


@run
async def test_the_loop_shows_notes_beside_an_unchanged_review():
    async with beside(sims(Fake())) as s:
        s.probe.sample(10)
        await s.until(lambda: proposed(s))
        row, = proposed(s)
        assert row["intent"] == "review" and row["notes"][0]["details"]["predicted"]["score"]["value"] == 20
        assert row["notes"][0]["authorized"] is False and row["notes"][0]["details"]["evidence"] == row["evidence"]
        line, = [json.loads(text) for text in s.lines if "proposed" in text]
        assert line["notes"] == [{"name": "sim", "kind": "simulation", "reason": "noted"}]
        assert s.loop.status()["consultants"]["sim"]["fidelity"] == "toy"
        assert len(s.collector.shown) == 1  # no new evidence


@pytest.mark.parametrize("what", ["revise", "revoke", "expire", "sample", "store"])
@run
async def test_notes_are_dropped_when_the_review_no_longer_stands(what):
    async def change():
        if what == "revise":
            s.revise()
        elif what == "revoke":
            s.book.cancel("alice", "a", 1, "gone")
        elif what == "expire":
            later = datetime.now(timezone.utc) + timedelta(hours=2)
            s.book._clock = lambda: later
        elif what == "sample":
            s.probe.sample(10.1)
            await asyncio.sleep(0.05)
        else:
            def broken(key):
                raise OSError("down")
            s.loop._book = type("Book", (), {"inspect": staticmethod(broken), "snapshots": s.book.snapshots})()
    async with beside(sims(Fake(before=change))) as s:
        s.probe.sample(10)
        await s.until(lambda: proposed(s))
        assert [(n["reason"], n["details"]) for n in proposed(s)[0]["notes"]] == [("stale", None)]


@run
async def test_a_failed_or_slow_consultant_does_not_stop_reviews():
    async with beside({"stuck": Stuck(stop=False), "broken": Says(OSError("private"))}) as s:
        for n in (1, 2):
            s.probe.sample(10 * n)
            await s.until(lambda: len(proposed(s)) == n)
        assert [[x["reason"] for x in r["notes"]] for r in proposed(s)] == [["timeout", "failed"], ["busy", "failed"]]
        assert "private" not in json.dumps(s.loop.status()) + "".join(s.lines)
        s.loop._panel._consultants["stuck"].free.set()


@run
async def test_only_a_finished_review_is_discussed_and_the_default_is_silent():
    async def silent(review):
        return "nonsense"
    twin = Fake()
    async with beside(sims(twin), adviser=silent) as s:
        s.probe.sample(10)
        await s.until(lambda: s.loop.status()["counts"].get("malformed"))
        assert not twin.seen
    async with Session() as s:
        s.probe.sample(10)
        await s.until(lambda: proposed(s))
        assert "notes" not in proposed(s)[0] and "consultants" not in s.loop.status()


@run
async def test_stopping_ends_an_open_question():
    stuck = Stuck()
    async with beside({"stuck": stuck}, limits=FAST) as s:
        s.loop._panel._timeout = 5
        s.probe.sample(10)
        await s.until(lambda: stuck.calls)


# Configuration and service

def test_twins_and_more_consultants_are_configured_together():
    book = GoalBook(None, {})
    more = {"skill": Says({})}
    loop = configure(document(twins=[item()]), book, consultants=more)
    assert set(loop.status()["consultants"]) == {"sim", "skill"} and more.keys() == {"skill"}
    assert set(configure(document(), book, consultants=more).status()["consultants"]) == {"skill"}
    assert "consultants" not in configure(document(), book).status()
    for doc, options in ((document(twins=[item()]), {"consultants": {"sim": Says({})}}), (document(twins=5), {}),
                         (document(limits={"consult": 0.005}), {}), (document(limits={"consult": 61}), {})):
        with pytest.raises(ValueError):
            configure(doc, book, **options)
    assert configure(document(limits={"consult": 0.2}), book)._panel._timeout == 0.2 and Limits().consult == 0.5


def test_the_service_asks_a_separate_twin(tmp_path, twin):
    env = {"AGENTIC_INSPECTION": "true", "AGENTIC_GOAL_INTAKE": write(tmp_path / "operators.json", entry())}
    resource = DRAFT["resource"]
    outputs = {"score": {"unit": "points", "low": -1000, "high": 1000, "uncertainty": 1}}
    doc = document(limits={"pause": 0.1, "gap": 0.05, "poll": 0.1}, twins=[item(
        "socket", {"path": twin.path}, resources=[resource], outputs=outputs,
        inputs={"gain": {"unit": "dB", "low": -500, "high": 500}})])
    process = launch(tmp_path, **env, AGENTIC_COORDINATOR=config(tmp_path / "loop.json", doc))
    try:
        assert client(process, {**DRAFT, "expires_at": later()})[0] == 0
        assert client(process, {"action": "activate", "goal": "g1", "revision": 1, "request_id": "r2"})[0] == 0
        row = eventually(lambda: [r for r in inspect(process)["reviews"]["results"] if r["reason"] == "proposed"])[0]
        details = row["notes"][0]["details"]
        assert details["predicted"]["score"]["value"] == 2 * details["inputs"]["gain"]["value"] and details["simulated"]
    finally:
        process.terminate()
        out, err = process.communicate(timeout=10)
    assert (process.returncode, err) == (0, "") and '"reason": "noted"' in out and "predicted" not in out


def test_consultants_load_only_when_configured():
    code = ("import sys\nfrom agentic_orchestrator.runtime import coordinator, service\n"
            "assert not [m for m in sys.modules if 'twin_adapter' in m or 'catalogue' in m]")
    assert subprocess.run([sys.executable, "-S", "-c", code], timeout=30, cwd=ROOT).returncode == 0
