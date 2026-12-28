"""Structured reasoning: exact messages, checks before and after, separate accounting, no authority."""

import asyncio
from dataclasses import fields, replace
from datetime import datetime, timezone
import inspect as python_inspect
import json

import pytest

from agentic_orchestrator.observation.collector import Need
from agentic_orchestrator.observation.evidence import Evidence, Ledger
from agentic_orchestrator.reasoning.contract import (Allowance, Draft, Past, Reading, ReasoningRequest,
                                                     ReasoningResponse, decode_response, encode_request,
                                                     encode_response)
from agentic_orchestrator.reasoning.reasoner import (Advice, Budget, Deterministic, Mock, Provider, ProviderRegistry,
                                                     Reasoner, Reply, Usage, describe)
from agentic_orchestrator.reasoning.scheduler import Scheduler, mock
from agentic_orchestrator.retrieval.memory import Exact, Namespace, Reference
from agentic_orchestrator.runtime.coordinator import configure
from agentic_orchestrator.goal_lifecycle.goals import GoalBook
from test_coordinator import FAST, Session, config, document, eventually, inspect, run
from test_operator_intake import entry, launch, write
from test_review_planner import ONE, START, Lab

SPACE = Namespace("o", "synthetic", "lab")
REAL = Budget(input_tokens=10000, output_tokens=10000, cost_micros=50000)


def answer(request, **changes):
    base = {"schema": "reasoning-response/1", "request_id": request.request_id, "goal": request.goal,
            "revision": request.revision, "decision": "review", "evidence": [r.ref for r in request.evidence],
            "rationale": "Because", "uncertainty": 0.2}
    return {k: v for k, v in {**base, **changes}.items() if v is not None}


class Scripted(Provider):
    """Answers as the test says. By default symbolic, so that it needs no real budget."""

    def __init__(self, reply=None, before=None, usage=None, measured=False):
        self.reply, self.before, self.usage, self.measured, self.seen = reply or answer, before, usage, measured, []

    async def complete(self, request):
        self.seen.append(request)
        if self.before:
            result = self.before(request)
            if python_inspect.isawaitable(result):
                await result
        found = self.reply(request)
        return Reply(found if type(found) is str else json.dumps(found), self.usage)


class Case(Lab):
    """A lab with one open review and a reasoner."""

    def __init__(self, *providers, needs=ONE, memory=None, policies=None, **options):
        super().__init__(policies)
        self.planner.track("a", needs)
        self.reading = self.see(10)
        self.review = self.planner.next().review
        assert self.review
        named = {f"p{n}": provider for n, provider in enumerate(providers)}
        self.reasoner = Reasoner(self.book, named, clock=self.clock, memory=memory, **options)

    def ask(self):
        async def once():
            return await self.reasoner(self.review)
        return asyncio.run(asyncio.wait_for(once(), 5))


def spent(case):
    status = case.reasoner.status()["spending"]
    return status["symbolic"]["spent"], tuple(row["spent"] for row in status["measured"].values())


# The messages

def test_a_valid_answer_is_accepted_and_the_request_states_the_facts():
    provider = Scripted()
    case = Case(provider)
    advice = case.ask()
    assert (advice.reason, advice.provider, advice.tried) == ("answered", "p0", (("p0", "answered"),))
    assert (advice.response.decision, advice.response.evidence) == ("review", ("s1",))
    request, = provider.seen
    assert request.evidence == (Reading("s1", "probe", "x", "gain", "dB", 10, START, START + 5),)
    assert (request.goal, request.revision, request.resource, request.objective) == ("a", 1, "x", "Review")
    assert (request.trigger, request.issued_at, request.deadline) == ("goal", START, START + 0.4)
    assert case.planner.settle(case.review, advice.response.decision).intent == "review"


def test_the_request_text_has_only_the_known_fields_and_no_people():
    provider = Scripted()
    Case(provider).ask()
    doc = json.loads(encode_request(provider.seen[0]))
    assert set(doc) == {
        "schema", "request_id", "goal", "revision", "environment_type", "environment_id", "resource", "trigger",
        "objective", "constraints", "evidence", "missing", "history", "issued_at", "deadline", "allowance"}
    assert set(doc["evidence"][0]) == {"ref", "source", "node", "metric", "unit", "value", "measured_at", "valid_until",
                                       "labels"}
    assert set(doc["allowance"]) == {"input_tokens", "output_tokens", "cost_micros", "effort"}
    assert "alice" not in json.dumps(doc)


def test_no_message_has_a_place_for_a_command():
    names = {f.name for kind in (ReasoningRequest, ReasoningResponse, Draft) for f in fields(kind)}
    assert not names & {"command", "commands", "tool", "tools", "action", "params", "authorized", "approval", "node"}


@pytest.mark.parametrize("decision,more", [
    ("observe", {"evidence": []}), ("observe", {"observations": ["gain"]}), ("abstain", {"evidence": []}),
    ("draft", {"draft": {"objective": "Hold gain"}}), ("draft", {"draft": {"objective": "H", "constraints": ["c"]}}),
    ("review", {"draft": None, "uncertainty": 1})])
def test_every_decision_has_a_valid_form(decision, more):
    advice = Case(Scripted(lambda r: answer(r, decision=decision, **more))).ask()
    assert advice.response.decision == decision
    assert decode_response(encode_response(advice.response)) == advice.response


BAD = {
    "text": lambda r: "review", "list": lambda r: "[]", "empty": lambda r: "", "deep": lambda r: "[" * 10000,
    "old-form": lambda r: '"review"', "extra": lambda r: answer(r, command="x"), "tools": lambda r: answer(r, tools=[]),
    "authority": lambda r: answer(r, authorized=True), "version": lambda r: answer(r, schema="reasoning-response/2"),
    "no-version": lambda r: answer(r, schema=None), "no-rationale": lambda r: answer(r, rationale=None),
    "no-uncertainty": lambda r: answer(r, uncertainty=None), "decision": lambda r: answer(r, decision="act"),
    "decision-type": lambda r: answer(r, decision=["review"]), "no-evidence": lambda r: answer(r, evidence=[]),
    "evidence-type": lambda r: answer(r, evidence="s1"), "evidence-item": lambda r: answer(r, evidence=[1]),
    "evidence-twice": lambda r: answer(r, evidence=["s1", "s1"]), "many": lambda r: answer(
        r, evidence=[f"s{n}" for n in range(33)]), "blank": lambda r: answer(r, rationale=" "),
    "long": lambda r: answer(r, rationale="x" * 2001), "control": lambda r: answer(r, rationale="a\x1b[31m"),
    "hidden": lambda r: answer(r, rationale="a\u202eb"), "uncertain": lambda r: answer(r, uncertainty=1.1),
    "below": lambda r: answer(r, uncertainty=-0.1),
    "true": lambda r: answer(r, uncertainty=True), "nan": lambda r: json.dumps(answer(r)).replace("0.2", "NaN"),
    "words": lambda r: answer(r, uncertainty="low"), "revision": lambda r: answer(r, revision="1"),
    "repeated": lambda r: json.dumps(answer(r))[:-1] + ', "decision": "observe"}',
    "stray-draft": lambda r: answer(r, draft={"objective": "x"}), "no-draft": lambda r: answer(r, decision="draft"),
    "draft-command": lambda r: answer(r, decision="draft", draft={"objective": "x", "command": 1}),
    "draft-resource": lambda r: answer(r, decision="draft", draft={"objective": "x", "resource": "y"}),
    "draft-text": lambda r: answer(r, decision="draft", draft="x"),
    "draft-blank": lambda r: answer(r, decision="draft", draft={"objective": ""}),
    "draft-hidden": lambda r: answer(r, decision="draft", draft={"objective": "x", "constraints": ["\x00"]}),
    "draft-long": lambda r: answer(r, decision="draft", draft={"objective": "x", "constraints": ["c" * 513]}),
    "draft-limits": lambda r: answer(r, decision="draft", draft={"objective": "x", "constraints": "c"}),
    "observations": lambda r: answer(r, observations="gain"),
    "oversized": lambda r: json.dumps(answer(r)) + " " * 16384,
}


@pytest.mark.parametrize("name", BAD)
def test_a_malformed_answer_is_refused(name):
    case = Case(Scripted(BAD[name]))
    assert case.ask() == Advice("malformed", None, "p0", (("p0", "malformed"),))
    assert spent(case) == (2, (0, 0, 0))


@pytest.mark.parametrize("changes,reason", [
    ({"evidence": ["s9"]}, "unknown-evidence"), ({"evidence": ["s1", "s9"]}, "unknown-evidence"),
    ({"goal": "b"}, "mismatch"), ({"revision": 2}, "mismatch"), ({"request_id": "other"}, "mismatch"),
    ({"observations": ["temp"]}, "unknown-metric")])
def test_a_well_formed_answer_must_belong_to_its_request(changes, reason):
    advice = Case(Scripted(lambda r: answer(r, **changes))).ask()
    assert (advice.reason, advice.response) == (reason, None)


def test_a_newer_sample_cannot_be_cited():
    case = None
    provider = Scripted(lambda r: answer(r, evidence=["s2"]), before=lambda r: case.see(10))
    case = Case(provider)
    assert case.ask().reason == "unknown-evidence"


def test_a_direct_decoder_refuses_other_forms():
    response = Case(Scripted()).ask().response
    text = encode_response(response)
    assert decode_response(text) == response
    for wrong in (text.encode(), text[:-1] + ', "tool": 1}', None):
        with pytest.raises(ValueError):
            decode_response(wrong)


def test_missing_metrics_may_be_asked_for():
    partly = {"sufficiency": {"name": "at-least", "options": {"count": 1}}}
    case = Case(Deterministic(), needs=(Need("gain"), Need("temp")), policies=partly)
    response = case.ask().response
    assert (response.decision, response.observations, response.evidence) == ("observe", ("temp",), ("s1",))
    case.review = replace(case.review, missing=(*case.review.missing, ("temp", "again")))
    assert case.ask().response.observations == ("temp",)  # named once
    assert Case(Mock()).ask().response.decision == "review"


GOOD = dict(request_id="r", goal="g", revision=1, environment_type="synthetic", environment_id="lab", resource="x",
            trigger="goal", objective="o", constraints=(), evidence=(Reading("e", "s", "n", "m", "dB", 1, 1, 9),),
            missing=(), history=(Past("e", "d", "lesson", 1, 9, 0.5, "p"),), issued_at=2, deadline=3,
            allowance=Allowance())


@pytest.mark.parametrize("changes", [
    {"schema": "reasoning-request/2"}, {"request_id": ""}, {"goal": "a b"}, {"revision": 0}, {"revision": True},
    {"environment_type": "live"}, {"objective": ""}, {"objective": "x" * 4097}, {"constraints": ("x",) * 17},
    {"constraints": ["x"]}, {"constraints": ("x" * 513,)}, {"evidence": ()}, {"evidence": GOOD["evidence"] * 2},
    {"evidence": [GOOD["evidence"][0]]}, {"history": GOOD["history"] * 2}, {"missing": (("m", ""),)},
    {"missing": (("m", "x"), ("m", "y"))}, {"deadline": 2}, {"deadline": 10}, {"issued_at": 0.5}, {"allowance": None},
    {"history": (Past("e", "d", "lesson", 1, 2.5, 0.5, "p"),)}, {"trigger": "a b"}, {"resource": ""}])
def test_an_invalid_request_cannot_be_built(changes):
    ReasoningRequest(**GOOD)  # evidence and history may share an ID
    with pytest.raises(ValueError):
        ReasoningRequest(**{**GOOD, **changes})


@pytest.mark.parametrize("build", [
    lambda: Reading("e", "s", "n", "m", "dB", None, 1, 9), lambda: Reading("e", "s", "n", "m", "dB", float("nan"), 1, 9),
    lambda: Reading("e", "s", "n", "m", "dB", "free text", 1, 9), lambda: Reading("e", "s", "n", "m", "dB", 1, 9, 9),
    lambda: Reading("e e", "s", "n", "m", "dB", 1, 1, 9), lambda: Reading("e", "s", "n", "m", "dB", 1, 1, 9, (("a", "b c"),)),
    lambda: Past("e", "d", "lesson", 1, 9, 2, "p"), lambda: Past("e", "d", "lesson", 9, 9, 1, "p"),
    lambda: Past("e", "d d", "lesson", 1, 9, 1, "p"),
    lambda: Allowance(input_tokens=0), lambda: Allowance(output_tokens=0), lambda: Allowance(cost_micros=-1),
    lambda: Allowance(cost_micros=0.5), lambda: Allowance(input_tokens=10**9 + 1), lambda: Allowance(effort="max"),
    lambda: Usage(-1, 0, 0), lambda: Usage(1.5, 0, 0), lambda: Budget(symbolic=-1), lambda: Budget(cost_micros=True),
    lambda: encode_request({}), lambda: encode_response({}), lambda: decode_response(b"{}")])
def test_invalid_parts_are_refused(build):
    with pytest.raises(ValueError):
        build()


def test_every_goal_text_the_intake_accepts_fits():
    case = Case(Scripted())
    case.revise(objective="\u2028" * 4000 + "x" * 96, constraints=("\u202e" * 511 + "x",) * 16)
    case.review = replace(case.review, revision=2)
    assert case.ask().reason == "unavailable"  # escaped, this rare text is too large for one request
    case.revise(revision=2, objective="x" * 4096, constraints=("y" * 512,) * 16)
    case.review = replace(case.review, revision=3)
    assert case.ask().reason == "answered"


# Facts are checked before and after

CHANGES = {
    "revised": lambda c: c.revise(objective="Other"), "cancelled": lambda c: c.book.cancel("alice", "a", 1, "stop"),
    "revoked": lambda c: c.book.cancel("alice", "a", 1, "stop", revoke=True), "expired-evidence": lambda c: c.wait(5),
    "expired-goal": lambda c: c.wait(3600), "outranked": lambda c: c.book.create("alice", replace(c.goals["a"], record_id="b", priority=9), "b"),
}


@pytest.mark.parametrize("name", CHANGES)
def test_a_change_before_the_question_means_no_question(name):
    provider = Scripted()
    case = Case(provider)
    CHANGES[name](case)
    assert case.ask() == Advice("stale") and not provider.seen and spent(case) == (0, (0, 0, 0))


@pytest.mark.parametrize("name", CHANGES)
def test_a_change_during_the_question_voids_the_answer(name):
    case = None
    fallback = Scripted()
    case = Case(Scripted(before=lambda r: CHANGES[name](case)), fallback)
    assert case.ask() == Advice("stale", None, "p0", (("p0", "stale"),))
    assert not fallback.seen  # nobody else could answer it either


def test_a_change_between_two_providers_stops_the_question():
    case = None

    def fail(request):
        case.revise(objective="Other")
        raise RuntimeError
    fallback = Scripted()
    case = Case(Scripted(before=fail), fallback)
    assert case.ask().tried == (("p0", "failed"), ("p1", "stale")) and not fallback.seen


def test_the_goal_expiry_limits_the_question():
    provider = Scripted()
    case = Case(provider, timeout=10)
    case.revise(expires_at=datetime.fromtimestamp(START + 1, timezone.utc))
    case.review = replace(case.review, revision=2)
    assert case.ask().response and provider.seen[0].deadline == START + 1
    provider.before = lambda r: case.wait(1)
    assert case.ask().reason == "stale"


def test_goal_freshness_limits_the_evidence():
    provider = Scripted()
    case = Case(provider, timeout=10)
    case.revise(freshness_seconds=2)
    case.review = replace(case.review, revision=2)
    case.wait(1)
    assert case.ask().response and provider.seen[0].deadline == START + 2
    case.wait(1)
    assert case.ask().reason == "stale"


@pytest.mark.parametrize("changes", [
    {"environment_id": "other"}, {"goal": "unknown"}, {"revision": 2}, {"readings": ()}])
def test_a_review_of_another_scope_is_refused(changes):
    case = Case(Scripted())
    case.review = replace(case.review, **changes)
    assert case.ask().response is None and not case.reasoner._providers["p0"].seen


def test_readings_of_another_resource_are_refused():
    case = Case(Scripted())
    other = case.see(5, place="y")
    for readings in ((other,), (case.reading, other)):
        case.review = replace(case.review, readings=readings)
        assert case.ask() == Advice("stale")


def test_a_failing_store_or_clock_gives_no_advice():
    case = Case(Scripted())
    case.now -= 1
    case.reasoner._last_time = START
    assert case.ask() == Advice("unavailable")
    case = Case(Scripted(before=lambda r: setattr(case, "book_down", True)))
    real = case.book.inspect

    def inspect(key):
        if getattr(case, "book_down", False):
            raise OSError
        return real(key)
    case.book.inspect = inspect
    assert case.ask() == Advice("unavailable", None, "p0", (("p0", "unavailable"),))


# History

def past(event="e1", **changes):
    return Reference(**{**dict(orchestrator="o", environment_type="synthetic", environment_id="lab", goal="a", scope="x",
                               event=event, decision="d1", category="lesson", observed_at=START - 1,
                               valid_until=START + 3, confidence=0.8, provenance="meter", revoked=False), **changes})


def with_history(provider, rows, space=SPACE, **options):
    case = None
    memory = Exact(space, lambda: tuple(rows), lambda: datetime.fromtimestamp(case.now if case else START, timezone.utc))
    case = Case(provider, memory=memory, **options)
    return case


def test_history_is_given_but_is_not_evidence():
    provider = Scripted()
    case = with_history(provider, [past(), past("e2", goal="b"), past("e3", revoked=True)], timeout=10)
    assert case.ask().response and spent(case)[0] == 3
    assert provider.seen[0].history == (Past("e1", "d1", "lesson", START - 1, START + 3, 0.8, "meter"),)
    assert provider.seen[0].deadline == START + 3
    provider.reply = lambda r: answer(r, evidence=["e1"])
    assert case.ask().reason == "unknown-evidence"


def test_goal_freshness_limits_the_history():
    provider = Scripted()
    case = with_history(provider, [past()], timeout=10)
    case.revise(freshness_seconds=2)
    case.review = replace(case.review, revision=2)
    assert case.ask().response and provider.seen[0].history[0].valid_until == START + 1


def test_history_withdrawn_during_the_question_voids_the_answer():
    rows = [past()]
    case = with_history(Scripted(before=lambda r: rows.clear()), rows)
    assert case.ask().reason == "stale"


def test_history_of_another_environment_is_refused():
    space = Namespace("o", "synthetic", "other")
    assert with_history(Scripted(), [], space).ask() == Advice("unavailable")


# Time, failures and the fallback

async def forever(request):
    await asyncio.sleep(60)


def broken(request):
    raise RuntimeError("private detail")


def cancels(request):
    raise asyncio.CancelledError


@pytest.mark.parametrize("before,reason", [(forever, "timeout"), (broken, "failed"), (cancels, "failed")])
def test_a_failure_leads_to_the_explicit_fallback_only(before, reason):
    case = Case(Scripted(before=before), timeout=0.05)
    assert case.ask() == Advice(reason, None, "p0", (("p0", reason),))
    case = Case(Scripted(before=before), Deterministic(), timeout=0.05)
    advice = case.ask()
    assert (advice.reason, advice.provider) == ("answered", "p1")
    assert advice.tried == (("p0", reason), ("p1", "answered")) and "private" not in repr(advice)


def test_a_malformed_answer_leads_to_the_fallback_but_an_abstention_does_not():
    fallback = Scripted()
    assert Case(Scripted(lambda r: "no"), fallback).ask().provider == "p1" and len(fallback.seen) == 1
    advice = Case(Scripted(lambda r: answer(r, decision="abstain")), fallback).ask()
    assert (advice.provider, advice.response.decision) == ("p0", "abstain") and len(fallback.seen) == 1


def test_an_answer_that_is_not_a_reply_is_a_failure():
    class Bare(Scripted):
        async def complete(self, request):
            return "review"
    assert Case(Bare()).ask().reason == "failed"


def test_a_blocking_provider_does_not_beat_its_timeout():
    import time
    assert Case(Scripted(before=lambda r: time.sleep(0.1)), timeout=0.05).ask().reason == "timeout"


@run
async def test_a_provider_that_ignores_cancellation_is_not_asked_again_until_it_stops():
    release = asyncio.Event()

    async def stubborn(request):
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
        raise RuntimeError("late")
    case = Case(Scripted(before=stubborn), Mock(), timeout=0.05)
    first, second = await case.reasoner(case.review), await case.reasoner(case.review)
    assert first.tried[0] == ("p0", "timeout") and second.tried == (("p0", "busy"), ("p1", "answered"))
    assert case.reasoner.status()["busy"] == ["p0"] and spent(case)[0] == 2 * 3
    release.set()
    await asyncio.sleep(0.01)
    assert case.reasoner.status()["busy"] == []


@run
async def test_cancelling_the_question_stops_the_provider_and_keeps_the_charge():
    stopped = asyncio.Event()

    async def wait(request):
        try:
            await asyncio.sleep(60)
        finally:
            stopped.set()
    case = Case(Scripted(before=wait), Mock(), timeout=5)
    task = asyncio.create_task(case.reasoner(case.review))
    await asyncio.sleep(0.02)
    task.cancel()
    await asyncio.wait({task})
    await asyncio.wait_for(stopped.wait(), 1)
    assert task.cancelled() and spent(case)[0] == 2 and len(case.reasoner._providers["p0"].seen) == 1


# Accounting

def test_symbolic_units_and_real_use_are_kept_apart():
    case = Case(Scripted(before=broken, measured=True), Mock(), budget=REAL)
    assert case.ask().provider == "p1"
    assert spent(case) == (2, (4096, 1024, 10000))  # unknown use is charged in full
    case = Case(Scripted(measured=True, usage=Usage(100, 20, 300)), budget=replace(REAL, symbolic=0))
    assert case.ask().response and spent(case) == (0, (100, 20, 300))


def test_without_a_real_budget_a_measured_provider_is_never_called():
    provider = Scripted(measured=True, usage=Usage(1, 1, 1))
    assert Case(provider).ask() == Advice("budget", None, "p0", (("p0", "budget"),))
    for name in ("input_tokens", "output_tokens", "cost_micros"):
        assert Case(provider, budget=replace(REAL, **{name: 5})).ask().reason == "budget"
    assert not provider.seen
    assert Case(provider, Mock()).ask().provider == "p1"


def test_the_symbolic_budget_ends():
    case = Case(Scripted(), budget=Budget(symbolic=5))
    assert [case.ask().reason for _ in range(3)] == ["answered", "answered", "budget"]
    assert case.reasoner.status()["spending"]["symbolic"] == {"spent": 4, "limit": 5}


@pytest.mark.parametrize("usage,reason,real", [
    (None, "invalid-usage", (4096, 1024, 10000)), ({"input_tokens": 1}, "invalid-usage", (4096, 1024, 10000)),
    (Usage(4097, 1, 1), "over-allowance", (4097, 1, 1)), (Usage(1, 1025, 1), "over-allowance", (1, 1025, 1)),
    (Usage(1, 1, 10001), "over-allowance", (1, 1, 10001)), (Usage(4096, 1024, 10000), "answered", (4096, 1024, 10000))])
def test_reported_use_is_checked(usage, reason, real):
    case = Case(Scripted(measured=True, usage=usage), budget=REAL)
    assert case.ask().reason == reason and spent(case)[1] == real


def test_a_symbolic_provider_cannot_report_real_use():
    case = Case(Scripted(usage=Usage(1, 1, 1)), budget=REAL)
    assert case.ask().reason == "invalid-usage" and spent(case) == (2, (0, 0, 0))


# The earlier interfaces

@pytest.mark.parametrize("make", [Mock, Deterministic])
def test_the_earlier_scheduler_can_use_it_as_an_adapter(make):
    def session(adapter=None):
        lab = Lab()
        ledger = Ledger("synthetic", "lab", lab.clock)
        sensor = ledger.bind("probe", "measurement")
        reasoner = Reasoner(lab.book, {"p": make()}, clock=lab.clock)
        return lab, ledger, sensor, Scheduler(lab.book, ledger, SPACE, lab.clock, adapter=adapter or reasoner.adapter)

    async def follow(lab, ledger, sensor, scheduler):
        seen = []
        for n, gain in enumerate((1.0, 1.2, 3.0, 3.0)):
            ledger.append(sensor, Evidence("synthetic", "lab", "probe", f"m{n}", "x", "measurement", lab.now, lab.now + 5,
                                           "fixture", gain=gain))
            scheduler.offer("a", f"m{n}")
            seen.append(await scheduler.step())
            lab.wait(1)
        return seen
    new, old = asyncio.run(follow(*session())), asyncio.run(follow(*session(mock)))
    assert new == old and [d.reason for d in new].count("proposed") == 2


@pytest.mark.parametrize("decision,more", [("abstain", {}), ("draft", {"draft": {"objective": "x"}})])
def test_the_earlier_scheduler_refuses_what_it_cannot_express(decision, more):
    lab = Lab()
    ledger = Ledger("synthetic", "lab", lab.clock)
    ledger.append(ledger.bind("probe", "measurement"), Evidence(
        "synthetic", "lab", "probe", "m", "x", "measurement", lab.now, lab.now + 5, "fixture", gain=1.0))
    reasoner = Reasoner(lab.book, {"p": Scripted(lambda r: answer(r, decision=decision, **more))}, clock=lab.clock)
    scheduler = Scheduler(lab.book, ledger, SPACE, lab.clock, adapter=reasoner.adapter)
    scheduler.offer("a", "m")
    step = asyncio.run(scheduler.step())
    assert (step.reason, step.intent) == ("unavailable", None)


def test_wrong_questions_are_refused():
    case = Case(Mock())
    for call in (case.reasoner, case.reasoner.adapter):
        with pytest.raises(ValueError):
            asyncio.run(call("review"))


def test_a_structured_result_grants_nothing():
    case = Case(Scripted(lambda r: answer(r, decision="draft", draft={"objective": "Hold"})))
    before = case.book.snapshots()
    advice = case.ask()
    step = case.planner.settle(case.review, advice.response.decision)
    assert (step.reason, step.intent) == ("proposed", "draft") and case.book.snapshots() == before


# Selection

def test_providers_are_chosen_by_name():
    registry, book = ProviderRegistry(), Lab().book
    assert registry.names() == ("deterministic", "mock")
    made = []

    def factory(level=1):
        made.append(level)
        return Scripted()
    registry.register("own", factory)
    reasoner = registry.build({"provider": {"name": "own", "options": {"level": 3}}, "fallback": {"name": "mock"},
                               "timeout": 2, "allowance": {"effort": "high"}, "budget": {"symbolic": 9}}, book)
    assert made == [3] and reasoner.longest == 4 and reasoner._allowance.effort == "high"
    assert reasoner.status() == {"providers": ["own", "mock"], "busy": [], "spending": {
        "symbolic": {"spent": 0, "limit": 9}, "measured": {
            name: {"spent": 0, "limit": 0} for name in ("input_tokens", "output_tokens", "cost_micros")}}}
    for name, value in (("own", factory), ("a b", factory), ("new", None)):
        with pytest.raises(ValueError):
            registry.register(name, value)
    memory = Exact(SPACE, tuple, lambda: datetime.fromtimestamp(START, timezone.utc))
    assert registry.build({"provider": MOCK}, book, memory=memory)._memory is None  # only on request
    with pytest.raises(ValueError):
        registry.build({"provider": MOCK, "history": 1}, book, memory=memory)
    for providers in ({}, {"p": Mock(), "q": Mock(), "r": Mock()}):
        with pytest.raises(ValueError):
            Reasoner(book, providers)
    registry.register("wrong", lambda: mock)
    with pytest.raises(ValueError):
        registry.build({"provider": {"name": "wrong"}}, book)


MOCK = {"name": "mock"}


@pytest.mark.parametrize("doc", [
    None, [], {}, {"provider": "mock"}, {"provider": {}}, {"provider": {"name": "openai"}}, {"provider": {"name": ["mock"]}},
    {"provider": {**MOCK, "key": "x"}}, {"provider": {**MOCK, "options": {"url": "x"}}}, {"provider": {**MOCK, "options": 1}},
    {"fallback": MOCK}, {"provider": MOCK, "fallback": MOCK}, {"provider": MOCK, "fallback": None},
    {"provider": MOCK, "other": 1}, {"provider": MOCK, "timeout": 0}, {"provider": MOCK, "timeout": 61},
    {"provider": MOCK, "timeout": "1"}, {"provider": MOCK, "allowance": {"tokens": 1}},
    {"provider": MOCK, "allowance": {"effort": "most"}}, {"provider": MOCK, "budget": {"symbolic": -1}},
    {"provider": MOCK, "budget": []}, {"provider": MOCK, "history": True}, {"provider": MOCK, "history": 1}])
def test_a_wrong_selection_is_refused(doc):
    with pytest.raises(ValueError):
        ProviderRegistry().build(doc, GoalBook(lambda: START, {}))


# In the review loop

@run
async def test_the_loop_shows_structured_advice_and_logs_no_words():
    replies = iter([{"rationale": "Secret words"}, {"decision": "draft", "draft": {"objective": "Secret goal"}},
                    {"decision": "abstain"}])
    async with loop_with(Scripted(lambda r: answer(r, **next(replies)))) as s:
        for count, value in enumerate((10, 20, 30), 1):
            if value == 30:
                s.probe.sample(10)  # back to the start, so that the next change counts
                await asyncio.sleep(0.05)
            s.probe.sample(value)
            await s.until(lambda: sum(r["intent"] is not None or r["reason"] == "abstained"
                                      for r in s.loop.status()["results"]) == count)
        await asyncio.sleep(0.2)
        status = s.loop.status()
        rows = [r for r in status["results"] if "advice" in r]
        assert [(r["reason"], r["intent"]) for r in rows] == [
            ("proposed", "review"), ("proposed", "draft"), ("abstained", None)]  # and abstaining is not retried
        assert rows[0]["advice"] == {"reason": "answered", "provider": "p", "tried": [["p", "answered"]],
                                     "decision": "review", "uncertainty": 0.2, "cited": ["probe-1"], "wanted": [],
                                     "rationale": "Secret words"}
        assert rows[1]["advice"]["draft"] == {"objective": "Secret goal", "constraints": ()}
        assert status["reasoning"]["spending"]["symbolic"]["spent"] == 6
        json.dumps(status)
    assert "Secret" not in "".join(s.lines) and '"uncertainty": 0.2' in "".join(s.lines)


def loop_with(*providers, timeout=0.05, **options):
    s = Session(limits=replace(FAST, timeout=0.5), **options)
    s.loop._adviser = Reasoner(s.book, {"pqr"[n]: p for n, p in enumerate(providers)}, timeout=timeout)
    return s


@pytest.mark.parametrize("before,reason", [(forever, "timeout"), (broken, "failed")])
@run
async def test_the_loop_retries_a_failed_provider_a_bounded_number_of_times(before, reason):
    async with loop_with(Scripted(before=before)) as s:
        s.probe.sample(10)
        await s.until(lambda: s.loop.status()["counts"].get("given-up") == 1)
        assert s.loop.status()["counts"][reason] == 3
        assert s.loop.status()["results"][-1]["advice"] == {"reason": reason, "provider": "p", "tried": [["p", reason]]}


@run
async def test_an_abstention_ends_a_row_of_failures():
    calls = []

    def reply(request):
        calls.append(1)
        return answer(request, decision="abstain") if len(calls) % 3 == 0 else "no"
    async with loop_with(Scripted(reply)) as s:
        for turn in (1, 2):
            s.probe.sample(10 * turn)
            await s.until(lambda: s.loop.status()["counts"].get("abstained") == turn)
        assert "given-up" not in s.loop.status()["counts"]


@run
async def test_stopping_the_loop_stops_a_late_provider():
    stopped = []

    async def once_stubborn(request):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            try:
                await asyncio.sleep(60)
            finally:
                stopped.append(1)
    async with loop_with(Scripted(before=once_stubborn)) as s:
        s.probe.sample(10)
        await s.until(lambda: s.loop.status()["reasoning"]["busy"] == ["p"])
        await s.until(lambda: s.loop.status()["counts"].get("timeout"))
        assert not stopped
    assert stopped == [1]


def test_the_loop_is_configured_with_structured_reasoning():
    def build(reasoning, **more):
        return configure(document(reasoning=reasoning, **more), GoalBook(lambda: START, {}))
    loop = build({"provider": {"name": "deterministic"}, "fallback": MOCK})
    assert loop.status()["reasoning"]["providers"] == ["deterministic", "mock"]
    assert "reasoning" not in configure(document(), GoalBook(lambda: START, {})).status()
    for reasoning, more in [({"provider": MOCK}, {"adviser": "mock"}), ({"provider": MOCK, "timeout": 1}, {}),
                            ({"provider": MOCK, "fallback": {"name": "deterministic"}, "timeout": 0.5}, {}),
                            ({"provider": {"name": "x"}}, {}), ({"provider": MOCK, "history": True}, {}), ("mock", {})]:
        with pytest.raises(ValueError):
            build(reasoning, **more)
    registry = ProviderRegistry()
    registry.register("own", Scripted)
    memory = Exact(SPACE, tuple, lambda: datetime.fromtimestamp(START, timezone.utc))
    loop = configure(document(reasoning={"provider": {"name": "own"}, "history": True}), GoalBook(lambda: START, {}),
                     providers=registry, memory=memory)
    assert loop._adviser._memory is memory and loop.status()["reasoning"]["providers"] == ["own"]


def test_the_service_passes_its_history_to_the_loop(tmp_path):
    env = {"AGENTIC_GOAL_INTAKE": write(tmp_path / "operators.json", entry()), "AGENTIC_INSPECTION": "true",
           "AGENTIC_COORDINATOR": config(tmp_path / "loop.json", document(reasoning={"provider": MOCK, "history": True}))}
    process = launch(tmp_path, wait=False, **env)
    assert process.communicate(timeout=10)[1] == "Invalid coordinator configuration\n" and process.returncode == 2
    space = {"orchestrator": "o", "environment_type": "synthetic", "environment_id": "lab"}
    process = launch(tmp_path, AGENTIC_MEMORY=json.dumps(space), **env)
    try:
        assert eventually(lambda: inspect(process)["reviews"])["reasoning"]["providers"] == ["mock"]
    finally:
        process.terminate()
        assert process.communicate(timeout=10)[1] == "" and process.returncode == 0
