"""Decision records judged by an independent shadow reviewer. DUMMY facts and rules only."""

import ast
import asyncio
from dataclasses import FrozenInstanceError, asdict, replace
import json
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from agentic_orchestrator.assurance import shadow_review
from agentic_orchestrator.assurance.shadow_review import Reviewer, Verdict, digest
from agentic_orchestrator.goal_lifecycle.goals import GoalBook
from agentic_orchestrator.reasoning.contract import Draft, ReasoningResponse
from agentic_orchestrator.reasoning.reasoner import Advice, Mock
from agentic_orchestrator.runtime.coordinator import Limits, configure
from agentic_orchestrator.runtime.decisions import Assurance, DecisionDesk, SocketAssurance, assurance
from test_chat_completions import later
from test_consultants import Fake, sims
from test_coordinator import FAST, Session, config, document, eventually, inspect, run
from test_operator_intake import DRAFT, client, entry, launch, write
from test_reasoning import START, Case

SERVER = Path(shadow_review.__file__)
POLICY = Case(Mock()).book.inspect("a").goal.policy_version


def rule(**changes):
    return {**{"policy": POLICY, "revision": "r1", "environment_type": "synthetic", "environment_id": "lab",
               "resources": ["x", "y"], "decisions": ["review", "observe", "draft"], "expires_at": 10**11,
               "limits": [{"metric": "gain", "unit": "dB", "low": 0, "high": 50, "max_age": 5}]}, **changes}


def limit(**changes):
    return {"limits": [{**rule()["limits"][0], **changes}]}


def rules(*items):
    return {"version": 1, "rules": list(items or [rule()])}


class Local(Assurance):
    """The real reviewer without a process. A test can change what passes in between."""

    def __init__(self, document=None, clock=lambda: START, send=None, back=None, wait=None):
        self.reviewer = Reviewer(document or rules(), clock)
        self.send, self.back, self.wait, self.seen = send, back, wait, []

    async def ask(self, request):
        request = json.loads(json.dumps(request))
        if self.send:
            self.send(request)
        self.seen.append(request)
        if self.wait:
            await self.wait()
        reply = json.loads(shadow_review.answer(self.reviewer, json.dumps(request)))
        return self.back(reply) if self.back else reply


def desk(case, link, **options):
    return DecisionDesk(case.book, case.collector, link, clock=case.clock, **options)


def judge(link, case=None, decision="review", draft=None, review=None, **options):
    case = case or Case(Mock())
    return asyncio.run(desk(case, link, **options).record(review or case.review, decision, draft))


def outcome(*args, **options):
    found = judge(*args, **options)
    assert found["authorized"] is False
    return found["verdict"], found["reason"]


def sign(request):
    """Give a changed candidate a matching name, as a planner that lies could."""
    c = request["candidate"]
    c["id"] = digest({k: v for k, v in c.items() if k != "id"})


# A record

def test_a_record_binds_goal_evidence_scope_and_rule():
    link = Local()
    found = judge(link)
    c = found["candidate"]
    goal, = (r["facts"]["goal"] for r in link.seen)
    reading, = link.seen[0]["facts"]["readings"]
    assert found == {"verdict": "admit", "reason": "shadow-only", "authorized": False, "candidate": c, "policy": POLICY,
                     "rule": "r1", "rules": digest(rules())}
    assert (c["goal"], c["revision"], c["resource"], c["decision"]) == ("a", 1, "x", "review")
    assert c["goal_sha256"] == digest(goal) and c["evidence"] == [["s1", digest(reading)]]
    assert (c["created_at"], c["valid_until"], c["draft_sha256"]) == (START, START + 5, None)
    assert c["id"] == digest({k: v for k, v in c.items() if k != "id"})
    assert "owner" not in goal and goal["objective"] not in json.dumps(found)


def test_a_draft_is_bound_by_its_content():
    first, second = (judge(Local(), decision="draft", draft=Draft(text)) for text in ("Hold", "Raise"))
    assert first["verdict"] == "admit" and "Hold" not in json.dumps(first)
    assert first["candidate"]["draft_sha256"] == digest({"objective": "Hold", "constraints": []})
    assert first["candidate"]["id"] != second["candidate"]["id"]


def test_nobody_can_set_authorized():
    with pytest.raises(TypeError):
        Verdict("admit", "x", authorized=True)
    with pytest.raises((TypeError, ValueError)):
        replace(Verdict("admit", "x"), authorized=True)
    with pytest.raises(FrozenInstanceError):
        Verdict("admit", "x").authorized = True


# The rules decide

@pytest.mark.parametrize("changes,expected", [
    ({"policy": "other"}, ("deny", "unknown-policy")), ({"environment_id": "field"}, ("deny", "scope")),
    ({"environment_type": "physical"}, ("deny", "scope")), ({"environment_type": "twin"}, ("deny", "scope")),
    ({"resources": ["y"]}, ("deny", "scope")), ({"decisions": ["observe"]}, ("deny", "decision")),
    ({"expires_at": START}, ("deny", "expired-policy")), (limit(high=9), ("deny", "outside-limits")),
    (limit(low=11), ("deny", "outside-limits")), (limit(metric="temp"), ("abstain", "insufficient")),
    (limit(unit="W"), ("abstain", "unsuitable")), (limit(low=10, high=10), ("admit", "shadow-only"))])
def test_the_reviewer_applies_its_own_rules(changes, expected):
    assert outcome(Local(rules(rule(**changes)))) == expected


def test_old_evidence_is_not_enough():
    case = Case(Mock())
    case.now += 2
    clock = case.clock
    assert outcome(Local(rules(rule(**limit(max_age=1.9))), clock), case) == ("abstain", "old-evidence")
    assert outcome(Local(rules(rule(**limit(max_age=2))), clock), case) == ("admit", "shadow-only")


@pytest.mark.parametrize("decision,draft", [("draft", None), ("review", Draft("x"))])
def test_a_misplaced_draft_is_denied(decision, draft):
    assert outcome(Local(), decision=decision, draft=draft) == ("deny", "schema")


def goal_facts(**changes):
    """Facts that agree with each other but not with the limits of a goal."""
    def send(request):
        request["facts"]["goal"].update(changes)
        request["candidate"]["goal_sha256"] = digest(request["facts"]["goal"])
        sign(request)
    return send


def reading_facts(**changes):
    def send(request):
        reading, = request["facts"]["readings"]
        reading.update(changes)
        request["candidate"]["evidence"] = [[reading["observation_id"], digest(reading)]]
        sign(request)
    return send


def claim(resign=True, **changes):
    def send(request):
        request["candidate"].update(changes)
        if resign:
            sign(request)
    return send


FAR = 10**10
LIES = {
    "altered": (claim(False, decision="observe"), "deny", "altered"), "late": (claim(valid_until=START), "deny", "expired"),
    "early": (claim(created_at=START + 1), "deny", "expired"), "long": (claim(valid_until=START + 9), "deny", "lifetime"),
    "beyond-goal": (lambda r: (reading_facts(valid_until=FAR)(r), claim(valid_until=FAR - 1)(r)), "deny", "lifetime"),
    "goal": (claim(goal="b"), "deny", "scope"), "resource": (claim(resource="y"), "deny", "scope"),
    "namespace": (claim(environment_id="twin-lab"), "deny", "scope"), "type": (claim(environment_type="physical"), "deny", "scope"),
    "policy": (claim(policy="other"), "deny", "policy"), "revision": (claim(revision=2), "deny", "goal-changed"),
    "goal-digest": (claim(goal_sha256="0" * 64), "deny", "goal-changed"),
    "content": (lambda r: r["facts"]["goal"].update(objective="Other"), "deny", "goal-changed"),
    "draft-goal": (goal_facts(state="draft"), "deny", "goal-inactive"),
    "second": (goal_facts(preferred=False), "deny", "goal-inactive"),
    "generated": (goal_facts(source="generated"), "deny", "authority"),
    "expired-goal": (goal_facts(expires_at=START), "deny", "goal-expired"),
    "future-goal": (goal_facts(created_at=START + 1), "deny", "goal-expired"),
    "unfresh": (goal_facts(freshness_seconds=-1), "abstain", "old-evidence"),
    "no-goal": (lambda r: r["facts"].update(goal=None), "abstain", "goal-unavailable"),
    "goal-field": (goal_facts(authorized=True), "deny", "schema"), "goal-time": (goal_facts(expires_at="x"), "deny", "schema"),
    "unknown-evidence": (claim(evidence=[["s9", "0" * 64]]), "deny", "schema"),
    "invented": (lambda r: (claim(evidence=[*r["candidate"]["evidence"], ["s9", "0" * 64]])(r)), "abstain", "evidence"),
    "evidence-digest": (claim(evidence=[["s1", "0" * 64]]), "deny", "lineage"),
    "value": (lambda r: r["facts"]["readings"][0].update(value=11), "deny", "lineage"),
    "gone": (lambda r: r["facts"].update(readings=[]), "abstain", "evidence"),
    "twice": (lambda r: r["facts"]["readings"].append(r["facts"]["readings"][0]), "deny", "schema"),
    "reading-twin": (reading_facts(environment_type="twin"), "deny", "scope"),
    "reading-place": (reading_facts(environment_id="field"), "deny", "scope"),
    "reading-resource": (reading_facts(resource="y"), "deny", "scope"),
    "reading-future": (reading_facts(measured_at=START + 1), "abstain", "evidence"),
    "reading-old": (reading_facts(valid_until=START), "abstain", "evidence"),
    "reading-time": (reading_facts(measured_at="x"), "deny", "schema"), "reading-end": (reading_facts(valid_until="x"), "deny", "schema"),
    "word": (reading_facts(value="ten"), "abstain", "unsuitable"), "flag": (reading_facts(value=True), "abstain", "unsuitable"),
}


@pytest.mark.parametrize("name", LIES)
def test_a_wrong_claim_or_fact_is_never_admitted(name):
    send, verdict, reason = LIES[name]
    link = Local(send=send)
    judge(link)
    found = Reviewer(rules(), lambda: START).review(link.seen[0])
    assert (found.verdict, found.reason, found.authorized) == (verdict, reason, False)


def valid():
    link = Local()
    judge(link)
    return link.seen[0]


SHAPES = [
    lambda r: r.update(schema="assurance-request/2"), lambda r: r.update(authorized=True), lambda r: r.pop("facts"),
    lambda r: r.update(candidate=[]), lambda r: r.update(facts=[]), lambda r: r["facts"].update(goal=[]),
    lambda r: r["facts"].update(readings={}), lambda r: r["facts"].update(readings=[1]), lambda r: r["facts"].update(x=1),
    lambda r: r["facts"]["readings"][0].pop("unit"), lambda r: r["facts"]["readings"][0].update(observation_id=[]),
    claim(schema="x"), claim(command="x"), claim(goal=""), claim(policy=1), claim(decision=None), claim(resource="a b"),
    claim(environment_id=None), claim(environment_type=[]), claim(revision="1"), claim(revision=True), claim(goal_sha256="x"),
    claim(draft_sha256="x"), claim(created_at="x"), claim(valid_until=None), claim(evidence=[]), claim(evidence={}),
    claim(evidence=["s1"]), claim(evidence=[["s1"]]), claim(evidence=[["s1", "x"]]), claim(evidence=5), claim(evidence=[[[], "0" * 64]]),
    claim(decision="draft", draft_sha256="x"), lambda r: (claim(evidence=[])(r), r["facts"].update(readings=[])), claim(evidence=[["a b", "0" * 64]]),
    claim(evidence=[["s1", "0" * 64]] * 2), claim(evidence=[[f"s{n}", "0" * 64] for n in range(129)]),
    lambda r: r["candidate"].update(id="x"), lambda r: r["candidate"].pop("draft_sha256")]


@pytest.mark.parametrize("change", SHAPES)
def test_an_unexpected_shape_is_denied(change):
    request = valid()
    change(request)
    found = Reviewer(rules(), lambda: START).review(request)
    assert (found.verdict, found.reason) == ("deny", "schema")


@pytest.mark.parametrize("request_", [None, 1, [], "x"])
def test_anything_else_is_denied(request_):
    assert Reviewer(rules()).review(request_).reason == "schema"


def test_a_candidate_is_judged_once():
    request, now = valid(), [START]
    reviewer = Reviewer(rules(), lambda: now[0], capacity=1)
    assert reviewer.review(request).verdict == "admit"
    found = reviewer.review(request)
    assert (found.verdict, found.reason) == ("deny", "replay")
    other = json.loads(json.dumps(request))
    claim(decision="observe")(other)
    assert (reviewer.review(other).verdict, reviewer.review(other).reason) == ("abstain", "full")
    reviewer._seen = dict.fromkeys(reviewer._seen, START)  # its time is over, so it needs no place
    assert reviewer.review(other).verdict == "admit"


def test_a_wrong_clock_admits_nothing():
    times = iter([START, START - 1, float("nan"), None, START])
    reviewer = Reviewer(rules(), lambda: next(times))
    assert [reviewer.review(valid()).reason for _ in range(5)] == ["shadow-only", "clock", "clock", "clock", "replay"]


def test_an_unforeseen_failure_admits_nothing():
    def broken():
        raise RuntimeError("private")
    reply = json.loads(shadow_review.answer(Reviewer(rules(), broken), json.dumps(valid())))
    assert (reply["verdict"], reply["reason"], reply["authorized"]) == ("abstain", "failed", False)


WRONG = [
    None, [], {}, {"version": 1}, {"version": True, "rules": [rule()]}, {"version": 2, "rules": [rule()]},
    {"version": 1, "rules": []}, {"version": 1, "rules": {}}, {"version": 1, "rules": [rule()], "x": 1}, rules(1),
    rules(*[rule(policy=f"p{n}") for n in range(129)]), rules(rule(), rule(resources=["z"])),
    *(rules(rule(**c)) for c in [
        {"x": 1}, {"policy": ""}, {"revision": 1}, {"environment_type": None}, {"environment_id": "a b"}, {"resources": []},
        {"resources": "x"}, {"resources": [1]}, {"resources": ["x"] * 129}, {"decisions": []}, {"decisions": ["act"]},
        {"decisions": [[]]}, {"expires_at": None}, {"limits": []}, {"limits": [1]}, {"limits": rule()["limits"] * 2},
        limit(x=1), limit(metric=""), limit(unit=None), limit(low="0"), limit(high=float("inf")), limit(low=51), limit(max_age=0)])]


@pytest.mark.parametrize("document", WRONG)
def test_wrong_rules_are_refused(document):
    with pytest.raises(ValueError):
        Reviewer(document)


# The desk

@pytest.mark.parametrize("back", [
    lambda r: None, lambda r: [], lambda r: {**r, "authorized": True}, lambda r: {**r, "authorized": 0},
    lambda r: {**r, "grant": "x"}, lambda r: {k: v for k, v in r.items() if k != "rule"}, lambda r: {**r, "schema": "x"},
    lambda r: {**r, "candidate": "0" * 64}, lambda r: {**r, "candidate": None}, lambda r: {**r, "policy": "other"},
    lambda r: {**r, "verdict": "execute"}, lambda r: {**r, "verdict": []}, lambda r: {**r, "reason": "free text"},
    lambda r: {**r, "rules": None}, lambda r: {**r, "rule": "a b"}, lambda r: {**r, "rule": None}])
def test_an_inexact_verdict_is_not_used(back):
    found = judge(Local(back=back))
    assert (found["verdict"], found["reason"], found["authorized"]) == ("abstain", "malformed", False)
    assert found["rules"] is None


class Broken(Assurance):
    def __init__(self, error):
        self.error = error

    async def ask(self, request):
        raise self.error


@pytest.mark.parametrize("error,reason", [
    (OSError("private"), "unavailable"), (EOFError(), "malformed"), (ValueError("private"), "malformed"),
    (asyncio.LimitOverrunError("x", 1), "malformed"), (RuntimeError("private"), "failed"), (asyncio.CancelledError(), "failed")])
def test_a_failed_reviewer_admits_nothing(error, reason):
    found = judge(Broken(error))
    assert (found["verdict"], found["reason"]) == ("abstain", reason) and "private" not in json.dumps(found)


@run
async def test_a_reviewer_that_does_not_stop_is_not_asked_again():
    free, calls = asyncio.Event(), []

    async def stuck():
        calls.append(1)
        while not free.is_set():
            try:
                await free.wait()
            except asyncio.CancelledError:
                pass
    case = Case(Mock())
    office = desk(case, Local(wait=stuck), timeout=0.05)
    assert [(await office.record(case.review, "review"))["reason"] for _ in range(2)] == ["timeout", "busy"]
    assert len(calls) == 1 and office.status() == {"busy": True}
    free.set()
    await asyncio.sleep(0.01)
    assert office.status() == {"busy": False}


@run
async def test_a_late_question_is_cancelled():
    case = Case(Mock())
    office = desk(case, Local(wait=asyncio.Event().wait), timeout=0.02)
    assert (await office.record(case.review, "review"))["reason"] == "timeout"
    await asyncio.sleep(0.01)
    assert office.status() == {"busy": False}


def change_goal(case):
    case.book.cancel("alice", "a", 1, "gone", revoke=True)


def change_evidence(case):
    case.collector.revoke("probe", "x")


def pass_time(case):
    case.now += 5


@pytest.mark.parametrize("change", [change_goal, change_evidence, pass_time])
def test_a_change_during_the_review_ends_an_admission(change):
    case = Case(Mock())

    async def wait():
        change(case)
    assert outcome(Local(wait=wait), case) == ("deny", "superseded")


def test_the_facts_do_not_come_from_the_planner():
    case = Case(Mock())
    reading, = case.review.readings
    forged = replace(case.review, readings=(replace(reading, value=20),))
    assert outcome(Local(), case, review=forged) == ("deny", "lineage")
    invented = replace(case.review, readings=(replace(reading, observation_id="s9"),))
    assert outcome(Local(), case, review=invented) == ("abstain", "evidence")
    assert outcome(Local(), case, review=replace(case.review, environment_type="twin")) == ("deny", "scope")
    assert outcome(Local(), case, review=replace(case.review, goal="zz")) == ("abstain", "unavailable")
    link = Local()
    assert outcome(link, case, review=replace(case.review, revision=2)) == ("deny", "superseded") and not link.seen


def test_a_store_that_fails_during_the_review_ends_an_admission():
    case = Case(Mock())

    async def wait():
        def broken(key):
            raise OSError("private")
        office._book = type("Book", (), {"inspect": staticmethod(broken)})()
    office = desk(case, Local(wait=wait))
    assert asyncio.run(office.record(case.review, "review"))["reason"] == "unavailable"


@pytest.mark.parametrize("make", [
    lambda c: desk(c, None), lambda c: desk(c, Local(), timeout=0), lambda c: desk(c, Local(), timeout=61),
    lambda c: SocketAssurance("a.sock"), lambda c: SocketAssurance(1), lambda c: SocketAssurance("/" + "x" * 100),
    lambda c: assurance(None), lambda c: assurance({}), lambda c: assurance({"type": "http"}), lambda c: assurance({"type": []}),
    lambda c: assurance({"type": "socket", "options": {"path": "/x"}, "x": 1})])
def test_a_wrong_setup_is_refused(make):
    with pytest.raises(ValueError):
        make(Case(Mock()))


# The reviewer as a process

class Process:
    def __init__(self, path, document=None):
        self.rules, self.path = path / "rules.json", str(path / "a.sock")
        self.rules.write_text(json.dumps(document or rules()))
        self.start()

    def start(self):
        self.process = subprocess.Popen([sys.executable, "-I", "-S", SERVER, self.rules, self.path, "--any-network"],
                                        text=True, stdout=subprocess.PIPE)
        assert self.process.stdout.readline() == "Shadow assurance ready\n"

    def end(self, how=signal.SIGTERM):
        self.process.send_signal(how)
        code = self.process.wait(5)
        self.process.stdout.close()
        return code


@pytest.fixture
def reviewer(tmp_path):
    made = []

    def start(document=None):
        made.append(Process(tmp_path, document))
        return made[-1]
    yield start
    for process in made:
        if process.process.poll() is None:
            assert process.end() == 0


def beside(link, limits=FAST, **options):
    s = Session(limits=limits, **options)
    s.loop._desk = DecisionDesk(s.book, s.collector, link, timeout=0.3)
    return s


def proposed(s):
    return [r for r in s.loop.status()["results"] if r["reason"] == "proposed"]


@run
async def test_a_separate_reviewer_rejects_crashes_and_returns(reviewer):
    process = reviewer()

    async def one(value):
        async with beside(SocketAssurance(process.path)) as s:
            s.probe.sample(value)
            await s.until(lambda: proposed(s))
            return proposed(s)[0]["decision"]["verdict"], proposed(s)[0]["decision"]["reason"]
    assert await one(20) == ("admit", "shadow-only")
    assert await one(60) == ("deny", "outside-limits")
    process.end(signal.SIGKILL)
    assert await one(20) == ("abstain", "unavailable")
    process.start()
    assert await one(20) == ("admit", "shadow-only")


def test_the_process_survives_bad_requests(reviewer):
    process = reviewer()

    async def send(data):
        reader, writer = await asyncio.open_unix_connection(process.path)
        writer.write(data)
        writer.write_eof()
        found = await reader.read()
        writer.close()
        return found
    for data in (b"", b"x\n", b"{}", b"\xff\n", b'{"a":1,"a":2}\n', b"[" * 90000 + b"\n"):
        assert asyncio.run(send(data)) == b""
    assert json.loads(asyncio.run(send(b"{}\n")))["reason"] == "schema"


@pytest.mark.parametrize("text", ["", "{}", '{"version":1,"version":1,"rules":[]}', json.dumps(rules()) + " " * 65537])
def test_the_process_needs_valid_rules(tmp_path, text):
    path = tmp_path / "rules.json"
    path.write_text(text)
    for args in ([path, tmp_path / "s", "--any-network"], [tmp_path / "none", tmp_path / "s", "--any-network"]):
        done = subprocess.run([sys.executable, "-I", "-S", SERVER, *args], capture_output=True, text=True, timeout=5)
        assert (done.returncode, done.stdout, done.stderr) == (1, "", "invalid rules file\n")
    done = subprocess.run([sys.executable, "-I", "-S", SERVER], capture_output=True, text=True, timeout=5)
    assert (done.returncode, done.stderr) == (1, "expected a rules file, a socket path and no network\n")


@pytest.mark.skipif({p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}, reason="there is no network here")
def test_the_process_refuses_a_network(tmp_path):
    (tmp_path / "rules.json").write_text(json.dumps(rules()))
    done = subprocess.run([sys.executable, "-I", "-S", SERVER, tmp_path / "rules.json", tmp_path / "s"],
                          capture_output=True, text=True, timeout=5)
    assert (done.returncode, done.stderr) == (1, "expected a rules file, a socket path and no network\n")


@pytest.mark.parametrize("data,reason", [
    (b"", "malformed"), (b"{}\n", "malformed"), (b'{"a":1,"a":2}\n', "malformed"), (b"x" * 5000 + b"\n", "malformed")])
@run
async def test_a_bad_socket_admits_nothing(tmp_path, data, reason):
    async def serve(reader, writer):
        await reader.readline()
        writer.write(data)
        writer.close()
    case = Case(Mock())
    async with await asyncio.start_unix_server(serve, tmp_path / "s"):
        found = await desk(case, SocketAssurance(str(tmp_path / "s"))).record(case.review, "review")
    assert (found["verdict"], found["reason"]) == ("abstain", reason)


# The loop

@run
async def test_an_admission_has_no_effect_beyond_the_record():
    async with beside(Local(clock=time.time)) as s:
        before = s.book.snapshots(), s.book.changes()
        s.probe.sample(10)
        await s.until(lambda: proposed(s))
        row, = proposed(s)
        assert (row["decision"]["verdict"], row["decision"]["authorized"], row["intent"]) == ("admit", False, "review")
        line, = [json.loads(text) for text in s.lines if "proposed" in text]
        assert line["decision"] == json.loads(json.dumps(row["decision"]))
        assert (s.book.snapshots(), s.book.changes()) == before and s.loop.status()["assurance"] == {"busy": False}
        assert set(vars(s.probe)) == set(vars(type(s.probe)()))


@run
async def test_the_reviewer_never_sees_notes_or_advice():
    link = Local(clock=time.time)
    async with beside(link) as s:
        from agentic_orchestrator.reasoning.consult import Panel
        s.loop._panel = Panel(sims(Fake()), timeout=0.3)
        s.probe.sample(10)
        await s.until(lambda: proposed(s))
        assert proposed(s)[0]["notes"][0]["reason"] == "noted" and proposed(s)[0]["decision"]["verdict"] == "admit"
        text = json.dumps(link.seen)
        assert not any(word in text for word in ("predicted", "score", "rationale", "simulated", "alice"))


@run
async def test_the_loop_binds_the_words_of_a_draft():
    async def adviser(review):
        return Advice("answered", ReasoningResponse("r", review.goal, review.revision, "draft", ("p",), "Because", 0,
                                                    draft=Draft("Hold gain")), "p")
    async with beside(Local(rules(rule(policy="v")), time.time), adviser=adviser) as s:
        s.probe.sample(10)
        await s.until(lambda: proposed(s))
        found = proposed(s)[0]["decision"]
        assert found["verdict"] == "admit"
        assert found["candidate"]["draft_sha256"] == digest({"objective": "Hold gain", "constraints": []})


@run
async def test_nothing_is_recorded_without_a_result_or_by_default():
    async def silent(review):
        return "nonsense"
    link = Local(clock=time.time)
    async with beside(link, adviser=silent) as s:
        s.probe.sample(10)
        await s.until(lambda: s.loop.status()["counts"].get("malformed"))
        assert not link.seen
    async with Session() as s:
        s.probe.sample(10)
        await s.until(lambda: proposed(s))
        assert "decision" not in proposed(s)[0] and "assurance" not in s.loop.status()


# Configuration and independence

def test_assurance_is_optional_in_the_coordinator_file():
    book, link = GoalBook(None, {}), Local()
    setting = {"type": "socket", "options": {"path": "/run/a.sock"}}
    assert configure(document(assurance=setting), book).status()["assurance"] == {"busy": False}
    assert "assurance" not in configure(document(), book).status()
    loop = configure(document(assurance={"type": "mine"}, limits={"assure": 0.2}), book, assurance={"mine": lambda: link})
    assert loop._desk._assurance is link and loop._desk._timeout == 0.2 and Limits().assure == 0.5
    for doc in (document(assurance=1), document(assurance={"type": "mine"}), document(assurance={"type": "socket"}),
                document(limits={"assure": 0.005}), document(limits={"assure": 61})):
        with pytest.raises(ValueError):
            configure(doc, book)


def test_the_reviewer_shares_no_code_and_has_no_way_out():
    tree = ast.parse(SERVER.read_text())
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert names == {"dataclasses", "hashlib", "json", "math", "os", "pathlib", "re", "signal", "socket", "sys", "time"}
    called = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not called & {"connect", "sendto", "system", "popen", "create_connection", "write", "write_text"}
    code = ("import sys\nfrom agentic_orchestrator.runtime import coordinator, service\n"
            "assert not [m for m in sys.modules if 'decisions' in m or 'assurance' in m]")
    assert subprocess.run([sys.executable, "-S", "-c", code], timeout=30, cwd=SERVER.parents[2]).returncode == 0


def test_the_service_uses_a_separate_reviewer(tmp_path, reviewer):
    process = reviewer(rules(rule(policy="operator-draft-1", resources=[DRAFT["resource"]], environment_id=DRAFT["environment"],
                                  **limit(high=4))))
    env = {"AGENTIC_INSPECTION": "true", "AGENTIC_GOAL_INTAKE": write(tmp_path / "operators.json", entry())}
    doc = document(assurance={"type": "socket", "options": {"path": process.path}})
    service = launch(tmp_path, **env, AGENTIC_COORDINATOR=config(tmp_path / "loop.json", doc))
    try:
        assert client(service, {**DRAFT, "expires_at": later()})[0] == 0
        assert client(service, {"action": "activate", "goal": "g1", "revision": 1, "request_id": "r2"})[0] == 0
        row = eventually(lambda: [r for r in inspect(service)["reviews"]["results"] if r["reason"] == "proposed"])[0]
        assert (row["decision"]["verdict"], row["decision"]["reason"]) == ("deny", "outside-limits")
    finally:
        service.terminate()
        out, err = service.communicate(timeout=10)
    assert (service.returncode, err) == (0, "") and '"reason": "outside-limits"' in out and DRAFT["text"] not in out
