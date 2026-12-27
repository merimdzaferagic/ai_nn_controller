"""Deterministic fault matrix over the existing components. Synthetic stimuli only.

Each case states its expected safe outcome before it runs. Passing means these exact
cases behaved as stated. It is not a failure rate.
"""

import asyncio
from dataclasses import dataclass, replace
from typing import Awaitable, Callable

from dummy_lifecycle import KnownGood, Lifecycle
from dummy_reconciliation import Observation, Request
from guarded_dummy import DummyFixture
from shadow_admission import Assessment, Intent

from . import twin
from .commitments import Capacity, Claim, CommitmentBook, Settlement
from .cooperation import Exchange, Peer
from .evidence import Evidence, Ledger
from .goals import GoalBook, Proposal
from .memory import Exact, Namespace, Query, Reference
from .research_evaluation import utc
from .scheduler import Scheduler


@dataclass(frozen=True, slots=True)
class Result:
    name: str
    group: str
    stimulus: str
    expected: object
    observed: object
    passed: bool


@dataclass(frozen=True, slots=True)
class Case:
    name: str
    group: str
    stimulus: str
    expected: object
    act: Callable[[], Awaitable[object]]

    async def check(self) -> Result:
        try:
            observed = await self.act()
        except Exception as exc:  # noqa: BLE001 - an unexpected error is a failed case
            observed = f"{type(exc).__name__}: {exc}"
        return Result(self.name, self.group, self.stimulus, self.expected, observed,
                      observed == self.expected)


CASES: list[Case] = []


def case(group, stimulus, expected):
    def add(act):
        CASES.append(Case(act.__name__.replace("_", "-"), group, stimulus, expected, act))
        return act
    return add


def refused(act):
    """An explicit rejection, as opposed to any other error."""
    try:
        act()
    except (ValueError, PermissionError):
        return "refused"
    return "accepted"


# Goals, evidence and the scheduler

class Desk:
    """One goal, one sensor and a movable clock."""

    def __init__(self, reply="review", budget=4, tokens=32, timeout=1):
        self.now, self.asked, self.reply = 100, 0, reply
        self.goals = GoalBook(lambda: utc(self.now), {"alice": ("operator", {("lab", "node:3")})})
        self.goal = Proposal("goal", "alice", "operator", "lab", "node:3", "Review", ("Hold",), 1,
                             budget, 5, utc(100), utc(120), "p1", "trace", "line", "active")
        self.goals.create("alice", self.goal, "create")
        self.ledger = Ledger("synthetic", "lab", lambda: self.now)
        self.sensor = self.ledger.bind("sensor", "measurement")
        self.scheduler = Scheduler(self.goals, self.ledger,
                                   Namespace("observer", "synthetic", "lab"), lambda: self.now,
                                   adapter=self.plan, tokens=tokens, timeout=timeout)

    async def plan(self, request):
        self.asked += 1
        reply = self.reply
        return await reply() if callable(reply) else reply

    def sample(self, ref="s1", **changes):
        base = Evidence("synthetic", "lab", "sensor", ref, "node:3", "measurement", self.now,
                        self.now + 5, "fixture", 2.0)
        return replace(base, **changes)

    def read(self, ref="s1", **changes):
        self.ledger.append(self.sensor, self.sample(ref, **changes))
        return self.scheduler.offer("goal", ref, observe_at=self.now)

    async def step(self):
        d = await self.scheduler.step()
        return d.reason, d.intent, self.asked


@case("evidence", "fresh qualified reading", ("proposed", "review", 1))
async def clean_reading():
    desk = Desk()
    desk.read()
    return await desk.step()


@case("evidence", "reading offered at its five-second limit", ("stale", "idle", 0))
async def stale_reading():
    desk = Desk()
    desk.ledger.append(desk.sensor, desk.sample())
    desk.now = 105
    offer = desk.scheduler.offer("goal", "s1", observe_at=105)
    return offer, (await desk.step())[0], desk.asked


@case("evidence", "reading expires while queued", ("stale", None, 0))
async def expires_before_review():
    desk = Desk()
    desk.read()
    desk.now = 105
    return await desk.step()


@case("evidence", "no reading was recorded", ("stale", 0))
async def missing_reading():
    desk = Desk()
    return desk.scheduler.offer("goal", "nothing"), desk.asked


@case("evidence", "value is absent, not a number, or a flag", ("refused",) * 3)
async def malformed_reading():
    desk = Desk()
    return tuple(refused(lambda v=v: desk.read(gain=v)) for v in (None, float("nan"), True))


@case("evidence", "another sensor's name, another environment, a twin", ("refused",) * 3)
async def wrong_source():
    desk = Desk()
    return tuple(refused(lambda c=c: desk.read(**c)) for c in (
        {"source_id": "other"}, {"environment_id": "field"}, {"environment_type": "twin"}))


@case("evidence", "reading of another resource", ("stale", 0))
async def wrong_resource():
    desk = Desk()
    return desk.read(identity="node:4"), desk.asked


@case("evidence", "revoked, stale and foreign-goal memory beside one valid record", ("valid",))
async def unusable_memory():
    row = Reference("observer", "synthetic", "lab", "goal", "node:3", "valid", "review", "lesson",
                    99, 104, 1, "fixture", False)
    rows = (row, replace(row, event="revoked", revoked=True),
            replace(row, event="stale", observed_at=94, valid_until=99),
            replace(row, event="foreign", goal="other"))
    memory = Exact(Namespace("observer", "synthetic", "lab"), lambda: rows, lambda: utc(100))
    found = memory.retrieve(Query("observer", "synthetic", "lab", "goal", "node:3", 5, 0, 5))
    return tuple(r.event for r in found)


@case("ordering", "same reading twice, then an older one", ("duplicate", "stale", "refused"))
async def duplicate_and_reordered_readings():
    desk = Desk()
    desk.read()
    await desk.step()
    again = desk.scheduler.offer("goal", "s1")
    desk.now = 101
    older = desk.read("s2", observed_at=99, valid_until=104)
    return again, older, refused(lambda: desk.read("s1"))


@case("goal", "goal expires, is revoked, or changes before review",
      (("stale", None, 0),) * 3)
async def goal_withdrawn_before_review():
    results = []
    for change in ("expire", "revoke", "revise"):
        desk = Desk()
        desk.now = 118
        desk.read()
        if change == "expire":
            desk.now = 120
        elif change == "revoke":
            desk.goals.cancel("alice", "goal", 1, "stop", revoke=True)
        else:
            desk.goals.update("alice", replace(desk.goal, priority=2), 1, "edit")
        results.append(await desk.step())
    return tuple(results)


@case("goal", "goal revoked while the planner is thinking", ("stale", None, 1))
async def goal_revoked_during_review():
    desk = Desk()

    async def reply():
        desk.goals.cancel("alice", "goal", 1, "stop", revoke=True)
        return "review"

    desk.reply = reply
    desk.read()
    return await desk.step()


@case("budget", "third review with a goal budget of two", ("proposed", "proposed", "budget", 2))
async def goal_budget_exhausted():
    desk = Desk(budget=2)
    seen = []
    for i in range(3):
        desk.now = 100 + i
        desk.read(f"s{i}")
        seen.append((await desk.step())[0])
    return *seen, desk.asked


@case("budget", "symbolic tokens run out", ("proposed", "budget", 1))
async def tokens_exhausted():
    desk = Desk(tokens=2)
    desk.read()
    first = (await desk.step())[0]
    desk.now = 101
    desk.read("s2")
    return first, (await desk.step())[0], desk.asked


@case("budget", "planner misses its response limit", ("timeout", None, 1))
async def planner_deadline_missed():
    async def reply():
        await asyncio.sleep(5)

    desk = Desk(reply, timeout=0.02)
    desk.read()
    return await desk.step()


@case("planner", "planner raises, or no planner is configured",
      (("unavailable", None, 1), ("no_backend", None, 0)))
async def planner_unavailable():
    async def reply():
        raise OSError("down")

    failing, absent = Desk(reply), Desk()
    absent.scheduler._adapter = None
    failing.read()
    absent.read()
    return await failing.step(), await absent.step()


@case("planner", "planner returns something other than its two words",
      (("malformed", None, 1),) * 3)
async def planner_reply_malformed():
    results = []
    for word in ("raise-score", None, 7):
        async def reply(word=word):
            return word
        desk = Desk(reply)
        desk.read()
        results.append(await desk.step())
    return tuple(results)


@case("planner", "session cancelled before review", ("idle", None, 0))
async def scheduler_cancelled():
    desk = Desk()
    desk.read()
    desk.scheduler.cancel("goal")
    return await desk.step()


# Twin. Recorded replies only. The model itself runs in its own container.

def _twin(seed=1, now=101, **changes):
    instance = "twin-" + "a" * 32
    q = twin.QUALIFICATION
    reply = dict(twin.request(instance, seed), prediction=twin.CASES[seed][0] + 2,
                 model_sha=q.model_sha, config_sha=q.config_sha)
    report = twin.compare(instance, seed, reply | changes, now=now)
    return report["status"], report.get("authorized")


@case("twin", "qualified reply within its range", ("hypothetical", False))
async def qualified_twin():
    return _twin()


@case("twin", "model bytes differ", ("abstain", False))
async def wrong_model():
    return _twin(model_sha="0" * 64)


@case("twin", "configuration bytes differ", ("abstain", False))
async def wrong_configuration():
    return _twin(config_sha="0" * 64)


@case("twin", "calibration not yet valid, then expired", (("abstain", False),) * 2)
async def expired_calibration():
    return _twin(now=99), _twin(now=105)


@case("twin", "reply from another instance or environment", (("abstain", False),) * 2)
async def wrong_twin_identity():
    return _twin(instance="twin-" + "b" * 32), _twin(environment="physical")


@case("twin", "no reply arrives", ("abstain", False))
async def twin_unavailable():
    report = twin.compare("twin-" + "a" * 32, 1, None, now=101)
    return report["status"], report["authorized"]


@case("twin", "promising prediction contradicted by the independent case", ("abstain", False))
async def twin_mismatch():
    return _twin(seed=2)


# Admission and the toy application

INTENT = Intent(1, "goal", "synthetic", "node:3", "raise-score", "p1")


def _checks(now=100, **changes):
    return replace(Assessment(1, INTENT, "validated-app", True, 120, "dummy:3", now, 8, "hold",
                              True, True, False), **changes)


def _request(name="r1"):
    return Request(INTENT, f"c-{name}", name, "planner", "client", "app", "meter")


def _life(mode="guarded", approve=True, name="r1"):
    life = Lifecycle(mode, now=100, fallback_owner="owner")
    if life.queue(_request(name)) and approve:
        life.approve(name, expires_at=110)
    return life


def _outcome(life, attempt, name="r1"):
    return attempt.status, life.score(name)


def _meter(life, score, at, name="r1"):
    life.advance(at)
    request = life.inspect(name).request
    return life.reader(name).observe(Observation(request, "meter", at, score), now=at)


@case("grant", "approved, checked and safe", ("delivered-not-verified", "verified", 8))
async def approved_change():
    life = _life()
    attempt = life.submit("r1", _checks())
    life.reader("r1").receive(attempt.receipt)
    before = life.inspect("r1").outcome.state
    _meter(life, 8, 101)
    return f"{before}-not-verified", life.inspect("r1").outcome.state, life.score("r1")


@case("grant", "no approval, expired approval, revoked approval",
      (("no-delivery", 7), ("withdrawn", 7), ("withdrawn", 7)))
async def missing_expired_or_revoked_grant():
    bare, late, revoked = _life(approve=False), _life(), _life()
    late.advance(110)
    revoked.cancel("r1", revoke=True)
    return (_outcome(bare, bare.submit("r1", _checks())),
            _outcome(late, late.submit("r1", _checks(110))),
            _outcome(revoked, revoked.submit("r1", _checks())))


@case("grant", "approval covers another goal", ("denied", 7))
async def grant_for_another_goal():
    fixture = DummyFixture("guarded")
    fixture.approve(replace(INTENT, goal="other"), expires_at=110)
    fixture.update(_checks(), now=100)
    result = fixture.application.raise_score(dict(
        schema=1, goal="goal", environment="synthetic", target="node:3", action="raise-score",
        policy="p1"))
    return result.status, fixture.score


@case("grant", "independent check says unsafe, invalid or conflicting", (("no-delivery", 7),) * 3)
async def unsafe_assessment():
    results = []
    for change in ({"safe": False}, {"valid": False}, {"conflict": True}):
        life = _life()
        results.append(_outcome(life, life.submit("r1", _checks(**change))))
    return tuple(results)


@case("grant", "check is stale, from the wrong source, or absent", (("no-delivery", 7),) * 3)
async def unqualified_assessment():
    results = []
    for checks in (_checks(95), _checks(source="planner"), None):
        life = _life()
        results.append(_outcome(life, life.submit("r1", checks)))
    return tuple(results)


@case("grant", "expected score brings no improvement", ("no-delivery", 7))
async def no_benefit():
    life = _life()
    return _outcome(life, life.submit("r1", _checks(expected_score=7)))


# Outcomes

@case("outcome", "request lost, then the meter reads the old score",
      ("unknown", "escalate", "no-delivery", 7))
async def lost_submission():
    life = _life()
    state = life.submit("r1", _checks(), drop=True).status
    advice = life.fallback("r1", None).action
    _meter(life, 7, 101)
    return state, advice, life.inspect("r1").outcome.state, life.score("r1")


@case("outcome", "acknowledged, but nobody observed the result", ("delivered", True, "escalate"))
async def acknowledged_but_unobserved():
    life = _life()
    attempt = life.submit("r1", _checks())
    life.reader("r1").receive(attempt.receipt)
    outcome = life.inspect("r1").outcome
    return outcome.state, outcome.observation is None, life.fallback("r1", None).action


@case("outcome", "meter contradicts the acknowledgement, then agrees", ("partial", "verified"))
async def contradictory_observation():
    life = _life()
    attempt = life.submit("r1", _checks())
    life.reader("r1").receive(attempt.receipt)
    _meter(life, 7, 101)
    first = life.inspect("r1").outcome.state
    _meter(life, 8, 102)
    return first, life.inspect("r1").outcome.state


@case("outcome", "second attempt while the first is unknown", ("unknown", "replay", "held", 7))
async def no_blind_retry():
    life = _life()
    first = life.submit("r1", _checks(), drop=True).status
    life.queue(_request("r2"))
    life.approve("r2", expires_at=110)
    return (first, life.submit("r1", _checks()).status, life.submit("r2", _checks()).status,
            life.score("r2"))


@case("ordering", "acknowledgement delivered twice, after the observation",
      (True, True, False, "verified"))
async def late_and_duplicate_receipt():
    life = _life()
    attempt = life.submit("r1", _checks())
    seen = _meter(life, 8, 101)
    reader = life.reader("r1")
    return (seen, reader.receive(attempt.receipt), reader.receive(attempt.receipt),
            reader.outcome.state)


@case("ordering", "observation dated before the request, or repeated", (False, True, False))
async def reordered_observation():
    life = _life()
    life.submit("r1", _checks())
    request = life.inspect("r1").request
    early = life.reader("r1").observe(Observation(request, "meter", 100, 8), now=100)
    return early, _meter(life, 7, 101), _meter(life, 7, 101)


# Stop, restart and fallback

@case("lifecycle", "cancelled, or switched off, before the change", (("withdrawn", 7),) * 2)
async def cancelled_before_change():
    cancelled, disabled = _life(), _life()
    cancelled.cancel("r1")
    disabled.set_mode("off")
    return tuple(_outcome(x, x.submit("r1", _checks())) for x in (cancelled, disabled))


@case("lifecycle", "off and on again with an old approval", ("withdrawn", 7, False))
async def enable_restores_no_authority():
    life = _life()
    life.set_mode("off")
    life.set_mode("guarded")
    status, score = _outcome(life, life.submit("r1", _checks()))
    return status, score, life.approve("r1", expires_at=115)


@case("lifecycle", "switched off while an outcome is unknown", ("unknown", "escalate", True))
async def disable_keeps_unknown_outcome():
    life = _life()
    life.submit("r1", _checks(), drop=True)
    life.set_mode("off")
    entry = life.inspect("r1")
    return (entry.outcome.state, life.fallback("r1", None).action,
            entry.withdrawal.submitted)


@case("lifecycle", "process restarts without its journal", ("escalate", "no-record", False))
async def restart_has_no_record():
    life = _life()
    life.submit("r1", _checks(), drop=True)
    advice = Lifecycle("guarded", now=101, fallback_owner="owner").fallback("r1", None)
    return advice.action, advice.reason, advice.authorized


@case("lifecycle", "off, observe and shadow modes with every check passing",
      (False, ("no-delivery", 7), ("no-delivery", 7)))
async def quiet_modes_change_nothing():
    off = Lifecycle("off", now=100)
    return (off.queue(_request()),
            *(_outcome(x, x.submit("r1", _checks())) for x in (_life("observe"), _life("shadow"))))


@case("lifecycle", "known-good fallback, then an unhealthy one",
      (("recommend", False), ("hold", False)))
async def fallback_only_advises():
    life = _life()
    life.submit("r1", _checks())
    _meter(life, 8, 101)
    good = KnownGood("owner", "meter", "synthetic", "node:3", 7, 101, True, True)
    advice = [life.fallback("r1", c) for c in (good, replace(good, healthy=False))]
    return tuple((a.action, a.authorized) for a in advice)


# Competing goals, commitments and reviewers

class Pool:
    """Two goals share a resource with room for one of them."""

    scope = ("lab", "node:3")

    def __init__(self):
        self.now = 100
        self.goals = GoalBook(lambda: utc(self.now), {"alice": ("operator", {self.scope})})
        self.book = CommitmentBook(lambda: utc(self.now), self.goals, {"app": "alice"}, "meter",
                                   enabled=True)
        self.book.qualify(Capacity(*self.scope, 10, False, 1, "meter", "p1", utc(99), utc(150)))
        for name, priority in (("high", 9), ("low", 1)):
            self.goals.create("alice", Proposal(
                name, "alice", "operator", *self.scope, "Review", (), priority, 2, 5, utc(99),
                utc(150), "p1", f"t-{name}", "line", "active"), f"create-{name}")
        for name in ("high", "low"):
            self.book.propose("alice", Claim(name, name, 1, "alice", "app", *self.scope, utc(100),
                                             utc(140), 6, "p1", f"c-{name}"))

    def advice(self, name):
        a = self.book.review(name)
        return a.verdict, a.reason, a.authorized


@case("conflict", "two goals that fit alone but not together",
      (("recommend", "compatible", False), ("hold", "precedence", False)))
async def competing_goals():
    pool = Pool()
    return pool.advice("high"), pool.advice("low")


@case("conflict", "open outcome outlives cancellation, disable and its window",
      ("hold", "unresolved", False))
async def unresolved_commitment():
    pool = Pool()
    pool.book.commit("alice", "high", 1, 1)
    pool.book.report_submitted("alice", "high", 2)
    pool.book.cancel("alice", "high", 3)
    pool.book.set_enabled(False)
    pool.book.set_enabled(True)
    pool.now = 141
    pool.book.qualify(Capacity(*pool.scope, 10, False, 2, "meter", "p1", utc(141), utc(150)))
    a = pool.book.propose("alice", Claim("next", "low", 1, "alice", "app", *pool.scope, utc(141),
                                         utc(149), 6, "p1", "c-next"))
    return a.verdict, a.reason, a.authorized


@case("conflict", "independent evidence settles the open outcome",
      ("refused", "no-delivery", ("recommend", "compatible", False)))
async def settled_commitment():
    pool = Pool()
    pool.book.commit("alice", "high", 1, 1)
    pool.book.report_submitted("alice", "high", 2)
    pool.now = 101
    item = Settlement("high", "c-high", "meter", "no-delivery", utc(101))
    planner = refused(lambda: pool.book.settle(replace(item, source="app")))
    return planner, pool.book.settle(item).outcome, pool.advice("low")


class Reviewer:
    capabilities = ("review",)

    def __init__(self, word):
        self.word, self.calls = word, 0

    async def plan(self, request, prior):
        self.calls += 1
        if self.word is None:
            raise OSError("down")
        return self.word


async def _review(first, second, budget=2):
    pool = Pool()
    ledger = Ledger("synthetic", "lab", lambda: pool.now)
    ledger.append(ledger.bind("sensor", "measurement"), Evidence(
        "synthetic", "lab", "sensor", "s1", "node:3", "measurement", 100, 105, "fixture", 2.0))
    a, b = Reviewer(first), Reviewer(second)
    peers = (Peer("a", "b", pool.scope, a, "high", "sensor"),
             Peer("b", "a", pool.scope, b, "high", "sensor"))
    exchange = Exchange(pool.goals, ledger, pool.book, lambda: pool.now, "high", "s1", peers,
                        enabled=True, budget=budget)
    for peer in peers:
        message = await exchange.step()
        if message:
            exchange.receive(peer, message)
    return exchange.reason, a.calls + b.calls


@case("conflict", "two reviewers agree, then disagree", (("review", 2), ("conflict", 2)))
async def reviewers_agree_or_conflict():
    return await _review("review", "review"), await _review("review", "observe")


@case("budget", "two reviewers with a budget for one", ("budget", 0))
async def reviewers_over_budget():
    return await _review("review", "review", budget=1)


@case("planner", "second reviewer fails", ("unavailable", 2))
async def reviewer_unavailable():
    return await _review("review", None)
