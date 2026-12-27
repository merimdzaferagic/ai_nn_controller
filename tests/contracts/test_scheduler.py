"""Synthetic, single-loop shadow scheduling contracts."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from functools import wraps
from unittest.mock import AsyncMock, Mock

import pytest

from agentic_orchestrator.evidence import Evidence, Ledger
from agentic_orchestrator.goals import GoalBook, Proposal
from agentic_orchestrator.memory import Exact, Namespace, Reference


def run_async(test):
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return run


class Lab:
    now = 100

    def __init__(self):
        self.book = GoalBook(self.utc, {"alice": ("operator", {("lab", "x"), ("lab", "y")})})
        self.goal = Proposal(
            "a",
            "alice",
            "operator",
            "lab",
            "x",
            "Review",
            (),
            1,
            4,
            5,
            self.utc(),
            datetime.fromtimestamp(120, UTC),
            "v",
            "c",
            "l",
            "active",
        )
        self.book.create("alice", self.goal, "create")
        self.space = Namespace("observer", "synthetic", "lab")
        self.row = Reference(
            "observer",
            "synthetic",
            "lab",
            "a",
            "x",
            "event",
            "decision",
            "lesson",
            100,
            104,
            1,
            "fixture",
            False,
        )
        self.read = Mock(return_value=(self.row,))
        self.memory = Exact(self.space, self.read, self.utc)
        self.ledger = Ledger("synthetic", "lab", self.clock)
        self.source = self.ledger.bind("sensor", "measurement")
        self.add("first", 0)
        self.adapter = AsyncMock(return_value="review")

    def clock(self):
        return self.now

    def utc(self):
        return datetime.fromtimestamp(self.now, UTC)

    def add(self, ref, gain, identity="x"):
        self.ledger.append(
            self.source,
            Evidence(
                "synthetic",
                "lab",
                "sensor",
                ref,
                identity,
                "measurement",
                self.now,
                self.now + 5,
                "sensor",
                gain,
            ),
        )

    def make(self, **kw):
        from agentic_orchestrator.scheduler import Scheduler

        kw.setdefault("adapter", self.adapter)
        return Scheduler(self.book, self.ledger, self.space, self.clock, self.memory, **kw)


@pytest.fixture
def lab():
    return Lab()


@pytest.mark.parametrize("setting", [None, "off", "mock", "deterministic"])
def test_modes(lab, setting):
    from agentic_orchestrator.scheduler import configure

    env = {} if setting is None else {"AGENTIC_SHADOW": setting}
    scheduler = configure(env, lab.book, lab.memory, lab.clock)
    if setting in (None, "off"):
        assert scheduler is None
        return
    assert scheduler.offer("a", "first") == "unbound"
    scheduler.bind(lab.ledger, lab.space)
    assert scheduler.offer("a", "first") == "queued"
    decision = asyncio.run(scheduler.step())
    assert decision.trigger == "goal"
    assert decision.intent == ("review" if setting == "mock" else None)


@run_async
async def test_storm_and_deadline(lab):
    s = lab.make()
    assert s.offer("a", "first", observe_at=102) == "queued"
    for _ in range(1000):
        assert s.offer("a", "first") == "duplicate"
    assert (await s.step()).trigger == "goal"
    assert (await s.step()).reason == "idle"
    lab.now = 102
    assert (await s.step()).trigger == "deadline"
    assert (await s.step()).reason == "idle"
    assert lab.adapter.await_count == 2


@run_async
async def test_delta_debounce_rearm(lab):
    s = lab.make()
    s.offer("a", "first")
    await s.step()
    for i, (gain, expected) in enumerate(
        [(2, "debounce"), (2, "delta"), (3, "idle"), (0.4, "idle"), (2, "delta")]
    ):
        lab.now += 0.1 if i == 0 else 0.5
        lab.add(str(i), gain)
        s.offer("a", str(i))
        d = await s.step()
        assert (d.trigger or d.reason) == expected
    assert s.offer("a", "first") == "stale"


@run_async
@pytest.mark.parametrize(
    "case",
    [
        "revoked",
        "cancelled",
        "expired",
        "revision",
        "overlap",
        "evidence",
        "memory",
        "missing",
        "failed",
        "superseded",
        "cancel",
    ],
)
async def test_delayed_consumption(lab, case):
    if case == "evidence":
        lab.read.return_value = ()  # Isolate ledger expiry from memory expiry.
    s = lab.make()

    async def delayed(request):
        await asyncio.sleep(0)
        if case in ("cancelled", "revoked"):
            lab.book.cancel("alice", "a", 1, "stop", revoke=case == "revoked")
        elif case == "expired":
            lab.now = 120
        elif case == "revision":
            lab.book.update("alice", replace(lab.goal, priority=2), 1, "update")
        elif case == "overlap":
            lab.book.create("alice", replace(lab.goal, record_id="b", priority=3), "other")
        elif case == "evidence":
            lab.now = 105
        elif case == "memory":
            lab.now = 104
        elif case == "missing":
            lab.read.return_value = (replace(lab.row, revoked=True),)
        elif case == "failed":
            lab.read.side_effect = OSError()
        elif case == "superseded":
            lab.now += 1
            lab.add("next", 3)
            s.offer("a", "next")
        else:
            s.cancel("a")
        return "review"

    lab.adapter.side_effect = delayed
    s.offer("a", "first")
    result = await s.step()
    assert result.intent is None
    request = lab.adapter.await_args.args[0]
    assert request.references == (() if case == "evidence" else (lab.row,))
    assert result.reason == {
        "failed": "unavailable",
        "cancel": "cancelled",
        "superseded": "superseded",
    }.get(case, "stale")


@run_async
@pytest.mark.parametrize(
    "output", [None, False, ["review"], {"tool": "dispatch"}, "command", "x" * 10000]
)
async def test_closed_output(lab, output):
    lab.adapter.return_value = output
    s = lab.make()
    s.offer("a", "first")
    assert (await s.step()).reason == "malformed"


@run_async
@pytest.mark.parametrize(
    "mode,reason",
    [
        ("none", "no_backend"),
        ("outage", "unavailable"),
        ("timeout", "timeout"),
        ("tokens", "budget"),
        ("mock", "proposed"),
    ],
)
async def test_same_selection(lab, mode, reason):
    async def stall(request):
        await asyncio.sleep(10)

    if mode == "timeout":
        lab.adapter.side_effect = stall
    if mode == "outage":
        lab.adapter.side_effect = RuntimeError()
    s = lab.make(
        adapter=None if mode == "none" else lab.adapter,
        timeout=0.05,
        tokens=1 if mode == "tokens" else 8,
    )
    s.offer("a", "first")
    result = await asyncio.wait_for(s.step(), 0.5)
    assert (result.trigger, result.reason) == ("goal", reason)
    assert result.intent == ("review" if mode == "mock" else None)
    if mode == "tokens":
        lab.adapter.assert_not_called()


@run_async
async def test_scope_and_capacity(lab):
    s = lab.make(capacity=1)
    lab.book.create("alice", replace(lab.goal, record_id="b", resource_id="y"), "second")
    assert s.offer("b", "first") == "stale"
    assert s.offer("a", "first") == "queued"
    lab.add("second", 2, "y")
    assert s.offer("b", "second") == "full"
    s.cancel("a")
    assert (await s.step()).reason == "idle"
    lab.adapter.assert_not_called()


@run_async
async def test_goal_budget(lab):
    lab.book.update("alice", replace(lab.goal, budget=1), 1, "update")
    s = lab.make()
    s.offer("a", "first", observe_at=101)
    await s.step()
    lab.now = 101
    assert (await s.step()).reason == "budget"
    assert lab.adapter.await_count == 1


@run_async
async def test_busy_and_external_cancel(lab):
    started = asyncio.Event()

    async def stalled(request):
        started.set()
        await asyncio.Event().wait()

    lab.adapter.side_effect = stalled
    s = lab.make()
    s.offer("a", "first")
    pending = asyncio.create_task(s.step())
    await started.wait()
    assert (await s.step()).reason == "busy"
    s.cancel("a")
    assert (await pending).reason == "cancelled"
    assert s.offer("a", "first") == "cancelled"


@run_async
async def test_expired_before_adapter(lab):
    def slow_read():
        lab.now = 105
        return (lab.row,)

    lab.read.side_effect = slow_read
    s = lab.make()
    s.offer("a", "first")
    assert (await s.step()).reason == "stale"
    lab.adapter.assert_not_called()


@run_async
async def test_priority_and_no_dispatch(lab, monkeypatch):
    from ai_nn_controller.AicApp import AicApp

    dispatch = Mock()
    monkeypatch.setattr(AicApp, "add_command", dispatch)
    lab.book.create(
        "alice", replace(lab.goal, record_id="b", resource_id="y", priority=2), "second"
    )
    lab.add("second", 2, "y")
    s = lab.make(tokens=2)
    s.offer("a", "first")
    s.offer("b", "second")
    result = await s.step()
    assert (result.goal, result.intent) == ("b", "review")
    assert (await s.step()).reason == "budget"
    dispatch.assert_not_called()


@pytest.mark.parametrize(
    "kw",
    [
        {"timeout": float("nan")},
        {"capacity": 33},
        {"tokens": True},
        {"low": 1},
        {"debounce": 0},
    ],
)
def test_bad_limits(lab, kw):
    with pytest.raises(ValueError):
        lab.make(**kw)


def test_unknown_mode(lab):
    from agentic_orchestrator.scheduler import configure

    with pytest.raises(ValueError):
        configure({"AGENTIC_SHADOW": "provider"}, lab.book, None)


@run_async
async def test_failed_ledger_read(lab, monkeypatch):
    s = lab.make()

    async def delayed(request):
        monkeypatch.setattr(lab.ledger, "current", Mock(side_effect=OSError()))
        return "observe"

    lab.adapter.side_effect = delayed
    s.offer("a", "first")
    result = await s.step()
    assert result.reason == "unavailable" and result.intent is None


@run_async
async def test_timeout_keeps_capacity_until_worker_exits(lab):
    finish = asyncio.Event()

    async def slow(request):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await finish.wait()
            return "review"

    lab.adapter.side_effect = slow
    s = lab.make(timeout=0.05)
    s.offer("a", "first")
    result = await s.step()
    try:
        assert result.reason == "timeout" and result.intent is None
        assert (await s.step()).reason == "busy"
    finally:
        finish.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert (await s.step()).reason == "idle"


def test_binding(lab):
    with pytest.raises(ValueError):
        lab.space = replace(lab.space, environment_type="physical")
        lab.make()


@run_async
async def test_new_revision_invalidates_previous_measurement(lab):
    s = lab.make()
    s.offer("a", "first")
    lab.book.update("alice", replace(lab.goal, objective="Changed"), 1, "update")
    assert (await s.step()).reason == "stale"
    lab.adapter.assert_not_called()
    s.offer("a", "first")
    assert (await s.step()).trigger == "goal"
    assert lab.adapter.await_args.args[0].revision == 2


@run_async
async def test_latest_sample_wins_during_storm(lab):
    s = lab.make()
    s.offer("a", "first")
    for n in range(30):
        lab.now += 0.01
        lab.add(str(n), n)
        assert s.offer("a", str(n)) == "coalesced"
    assert (await s.step()).intent == "review"
    assert lab.adapter.await_args.args[0].measurement.gain == 29
    lab.now += 0.5
    assert (await s.step()).reason == "idle"


@run_async
@pytest.mark.parametrize("failure", [ValueError, OSError])
async def test_reference_read_failure_stops_review(lab, failure):
    scheduler = lab.make()
    assert scheduler.offer("a", "first") == "queued"
    lab.read.side_effect = failure("read failed")
    decision = await scheduler.step()
    assert decision.reason == "unavailable"
    assert decision.intent is None
    lab.adapter.assert_not_awaited()


@run_async
async def test_replaced_reference_invalidates_pending_review(lab):
    async def review(request):
        lab.read.return_value = (replace(lab.row, decision="updated"),)
        return "observe"

    scheduler = lab.make(adapter=review)
    assert scheduler.offer("a", "first") == "queued"
    decision = await scheduler.step()
    assert decision.reason == "stale"
    assert decision.intent is None
