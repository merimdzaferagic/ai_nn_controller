"""One controlled synthetic review, no services or providers."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from agentic_orchestrator.commitments import Capacity, Claim, CommitmentBook
from agentic_orchestrator.evidence import Evidence, Ledger
from agentic_orchestrator.goals import GoalBook, Proposal


def utc(t):
    return datetime.fromtimestamp(t, timezone.utc)


class Planner:
    capabilities = ("review",)

    def __init__(self, answer="review"):
        self.answer = answer
        self.calls = []

    async def plan(self, request, prior):
        self.calls.append((request, prior))
        return self.answer


@pytest.fixture
def lab():
    from agentic_orchestrator.cooperation import Exchange, Peer

    class Lab:
        now = 100
        scope = ("lab", "pool")

        def start(self, peers=None, claim="job", **options):
            return Exchange(self.goals, self.ledger, self.book, lambda: self.now,
                            claim, "sample", self.peers if peers is None else peers,
                            **{"enabled": True, **options})

    x = Lab()
    x.goals = GoalBook(lambda: utc(x.now), {"alice": ("operator", {x.scope})})
    x.goal = Proposal("goal", "alice", "operator", *x.scope, "Inspect", (), 5, 2, 5,
                      utc(99), utc(150), "p1", "trace", "line", "active")
    x.goals.create("alice", x.goal, "create")
    x.ledger = Ledger("synthetic", "lab", lambda: x.now)
    x.sample = Evidence("synthetic", "lab", "sensor", "sample", "pool",
                        "measurement", 100, 105, "fixture", 1.0)
    x.ledger.append(x.ledger.bind("sensor", "measurement"), x.sample)
    x.book = CommitmentBook(lambda: utc(x.now), x.goals, {"app": "alice"}, "meter", enabled=True)
    x.book.qualify(Capacity(*x.scope, 10, False, 1, "meter", "p1", utc(99), utc(150)))
    x.claim = Claim("job", "goal", 1, "alice", "app", *x.scope,
                    utc(100), utc(140), 6, "p1", "corr")
    assert x.book.propose("alice", x.claim).verdict == "recommend"
    x.a = Peer("first", "second", x.scope, Planner(), "goal", "sensor")
    x.b = Peer("second", "first", x.scope, Planner(), "goal", "sensor")
    x.peers = (x.a, x.b)
    return x


def step(exchange):
    return asyncio.run(exchange.step())


def test_same_input_and_ceiling_no_dispatch(lab, monkeypatch):
    import socket
    import subprocess

    solo = replace(lab.a, target="desk", planner=Planner())
    for module, name in [(socket, "create_connection"), (subprocess, "Popen"),
                         (socket.socket, "connect"), (socket.socket, "sendto")]:
        monkeypatch.setattr(module, name, lambda *a, **k: pytest.fail("egress"))
    before = lab.book.entries()
    for peers in [(solo,), lab.peers]:
        x = lab.start(peers)
        for i, peer in enumerate(peers):
            m = step(x)
            assert m.sequence == i + 1 and m.remaining == 1 - i
            assert m.provenance == "fixture" and m.correlation == "corr"
            assert m.sender == peer.name and m.target == peer.target
            assert x.receive(peer, m)
            assert x.reason == ("review" if i + 1 == len(peers) else "waiting")
        assert x.spent == len(peers) == len(x.journal)
        assert not x.authorized and step(x) is None
        assert not x.receive(peer, m)
    assert solo.planner.calls == lab.a.planner.calls
    request, prior = lab.b.planner.calls[0]
    assert request.measurement == lab.sample and prior == x.journal[0]
    assert lab.book.entries() == before and before[0].outcome is None


@pytest.mark.parametrize("field,bad", [
    ("sender", "second"), ("target", "first"), ("role", "admin"), ("goal", "other"),
    ("revision", 2), ("revision", True), ("environment", "prod"), ("resource", "other"),
    ("provenance", "other"), ("source", "other"), ("correlation", "other"),
    ("message_id", "x"), ("sequence", 0), ("sequence", 2), ("sequence", True),
    ("hops", 2), ("remaining", -1), ("issued", 90), ("expires", 200),
    ("intent", "observe"), ("intent", "execute"), ("intent", Mock()), ("claim", "new"),
])
def test_untrusted_fields(lab, field, bad):
    x = lab.start()
    m = step(x)
    assert not x.receive(lab.a, replace(m, **{field: bad}))
    assert x.reason == "invalid" and not x.receive(lab.a, m)
    assert step(x) is None and not lab.b.planner.calls


@pytest.mark.parametrize("case", ["copy", "wrong", "missing", "replay", "restart"])
def test_identity_and_one_slot(lab, case):
    x = lab.start()
    m = step(x)
    assert step(x) is None and x.spent == 1
    if case == "replay":
        assert x.receive(lab.a, m)
        step(x)
    if case == "restart":
        x.disable()
        x = lab.start()
        step(x)
    peer = {"copy": replace(lab.a), "wrong": lab.b}.get(case, lab.a)
    assert not x.receive(peer, None if case == "missing" else m)
    for _ in range(40):
        assert step(x) is None and not x.receive(peer, m)
    assert len(x.journal) <= 1 and x.reason == "invalid"


@pytest.mark.parametrize("case", ["disconnect", "disable", "cancel", "revoke", "expired",
                                  "deadline", "rollback", "committed", "off", "revision"])
def test_withdraw_between_review_and_delivery(lab, case):
    x = lab.start()
    m = step(x)
    if case == "disconnect":
        x.disconnect(lab.b)
    elif case == "disable":
        x.disable()
    elif case in ("cancel", "revoke"):
        lab.goals.cancel("alice", "goal", 1, "stop", revoke=case == "revoke")
    elif case == "committed":
        lab.book.commit("alice", "job", 1, 1)
    elif case == "off":
        lab.book.set_enabled(False)
    elif case == "revision":
        lab.goals.update("alice", replace(lab.goal, priority=6), 1, "change")
    else:
        lab.now = {"expired": 105, "deadline": m.expires, "rollback": 99}[case]
    assert not x.receive(lab.a, m)
    assert step(x) is None and not lab.b.planner.calls


@pytest.mark.parametrize("case", ["scope", "target", "duplicate", "absent", "budget",
                                  "peer_budget", "capability", "loop"])
def test_preflight(lab, case):
    if case == "capability":
        lab.b.planner.capabilities = ("execute",)
    b = replace(lab.b, **{"scope": dict(scope=("lab", "else")), "target": dict(target="x"),
                          "duplicate": dict(name="first"), "peer_budget": dict(budget=0),
                          "loop": dict(target="second")}.get(case, {}))
    x = lab.start((lab.a,) if case == "absent" else (lab.a, b),
                  budget=1 if case == "budget" else 2)
    assert step(x) is None and not lab.a.planner.calls and x.spent == 0


def test_default_off(lab):
    from agentic_orchestrator.cooperation import Exchange
    x = Exchange(lab.goals, lab.ledger, lab.book, lambda: lab.now, "job", "sample", lab.peers)
    assert step(x) is None and x.reason == "off"


@pytest.mark.parametrize("answer", ["observe", "execute", None])
def test_disagreement_or_malformed(lab, answer):
    lab.b.planner.answer = answer
    x = lab.start()
    assert x.receive(lab.a, step(x))
    m = step(x)
    if answer == "observe":
        assert x.receive(lab.b, m) and x.reason == "conflict"
    else:
        assert m is None and x.reason == "malformed"
    assert not x.authorized and step(x) is None


def test_timeout(lab):
    async def silent(*args):
        await asyncio.Event().wait()
    lab.a.planner.plan = silent
    x = lab.start(timeout=0.02)
    assert step(x) is None and x.reason == "timeout" and x.spent == 1


def test_no_reentry_or_late_reply(lab):
    async def nested(*args):
        assert await x.step() is None
        x.disable()
        return "review"
    lab.a.planner.plan = nested
    x = lab.start()
    assert step(x) is None and x.reason == "off" and x.spent == 1


def test_commitment_conflict_and_unknown(lab):
    other = replace(lab.claim, claim_id="prior", correlation_id="earlier")
    with pytest.raises(ValueError):
        lab.book.propose("alice", lab.claim)
    lab.book.cancel("alice", "job", 1)
    lab.book.propose("alice", other)
    lab.book.commit("alice", "prior", 1, 1)
    new = replace(lab.claim, claim_id="next", correlation_id="later")
    assert lab.book.propose("alice", new).reason == "commitment"
    for reason in ("commitment", "unresolved"):
        x = lab.start(claim="next")
        assert step(x) is None and x.reason == reason
        if reason == "commitment":
            lab.book.report_submitted("alice", "prior", 2)
    assert not lab.a.planner.calls


@pytest.mark.parametrize("change", ["shared", "goal", "sensor", "environment"])
def test_fixture_binding(lab, change):
    b = replace(lab.b, **{"shared": dict(planner=lab.a.planner),
                          "goal": dict(goal="another"),
                          "sensor": dict(sensor="untrusted"),
                          "environment": dict(scope=("other", "pool"))}[change])
    x = lab.start((lab.a, b))
    assert step(x) is None and x.reason == "ineligible"
    assert not lab.a.planner.calls


def test_measurement_expires_before_total_timeout(lab):
    lab.now = 104
    lab.book.qualify(Capacity(*lab.scope, 10, False, 2, "meter", "p1", utc(104), utc(150)))
    x = lab.start(timeout=3)
    m = step(x)
    assert m.expires == 105
    lab.now = 105
    assert step(x) is None and x.reason == "timeout"
    assert not x.receive(lab.a, m)


def test_capacity_withdrawn_before_second_step(lab):
    x = lab.start()
    assert x.receive(lab.a, step(x))
    lab.book.qualify(Capacity(*lab.scope, 2, False, 2, "meter", "p1", utc(100), utc(150)))
    assert step(x) is None and x.reason == "capacity"
    assert not lab.b.planner.calls


def test_cancel_in_flight(lab):
    async def run():
        entered = asyncio.Event()

        async def pending(*args):
            entered.set()
            await asyncio.Event().wait()

        lab.a.planner.plan = pending
        x = lab.start()
        task = asyncio.create_task(x.step())
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await x.step() is None and x.reason == "cancelled"

    asyncio.run(run())


@pytest.mark.parametrize("key,value", [("budget", True), ("budget", 3), ("timeout", 0),
                                       ("enabled", 1), ("timeout", float("nan"))])
def test_invalid_bounds(lab, key, value):
    with pytest.raises(ValueError):
        lab.start(**{key: value})


def test_lost_connection(lab):
    async def missing(*args):
        raise ConnectionError
    lab.b.planner.plan = missing
    x = lab.start()
    assert x.receive(lab.a, step(x))
    assert step(x) is None and x.reason == "unavailable"
    assert x.spent == 2 and len(x.journal) == 1


def test_pending_copy_is_private(lab):
    x = lab.start()
    reply = step(x)
    object.__setattr__(reply, "target", "elsewhere")
    assert not x.receive(lab.a, reply)


def test_receipt_is_not_evidence(lab):
    lab.ledger = Ledger("synthetic", "lab", lambda: lab.now)
    lab.ledger.append(lab.ledger.bind("sensor", "ack"),
                      replace(lab.sample, kind="ack", gain=None))
    x = lab.start()
    assert step(x) is None and not lab.a.planner.calls


def test_preflight_holds_physical_input(lab):
    lab.ledger = Ledger("physical", "lab", lambda: lab.now)
    lab.ledger.append(lab.ledger.bind("sensor", "measurement"),
                      replace(lab.sample, environment_type="physical"))
    x = lab.start()
    assert step(x) is None and not lab.a.planner.calls
