"""The optional review loop: event-driven, bounded, observe-only and off by default."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import wraps
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import signal
import socket
import threading
import time

import pytest

from agentic_orchestrator.goal_lifecycle.goals import GoalBook, Proposal
from agentic_orchestrator.goal_lifecycle.storage import FileStore, PersistentGoalBook
from agentic_orchestrator.observation.collector import Collector, Need
from agentic_orchestrator.observation.metrics import Metric, MetricObservation, Resource, Source
from agentic_orchestrator.reasoning.policies import Period, Registry
from agentic_orchestrator.runtime.coordinator import ADVISERS, Coordinator, Limits, configure
from test_operator_intake import DRAFT, client, entry, launch, write

GAIN = Metric("gain", "number", "dB", 0, 99)
PLACES = tuple(Resource(name, name) for name in ("x", "y"))
SOURCE = Source("probe", "dummy", "synthetic", "lab", (GAIN,), PLACES, trusted_time=True)
NEEDS = {"x": (Need("gain"),), "y": (Need("gain"),)}
FAST = Limits(pause=0.05, gap=0.01, poll=0.1, timeout=0.2, retry=0.05, retries=2)


class Probe:
    """A source under the test's control. It can be read or followed."""

    def __init__(self, source=SOURCE):
        self.source, self.count, self.reads, self.streams, self.closed = source, 0, 0, 0, False
        self.latest, self.broken = {}, False
        self.queue = asyncio.Queue()

    def sample(self, value, place="x"):
        self.count += 1
        now = time.time()
        self.latest[place] = MetricObservation(
            f"{self.source.source_id}-{self.count}", self.source.source_id, "dummy", "synthetic", "lab", place, place,
            "gain", "dB", value, now, now, now + GAIN.max_age)
        self.queue.put_nowait(self.latest[place])

    async def discover(self):
        return self.source.metrics

    async def read(self, selection):
        self.reads += 1
        if self.broken:
            raise OSError("down")
        return tuple(self.latest.values())

    async def subscribe(self, selection):
        self.streams += 1
        if self.broken:
            raise OSError("down")
        while (item := await self.queue.get()) is not None:
            yield item

    async def health(self):
        raise AssertionError("not needed")

    async def close(self):
        self.closed = True


class Session:
    """A running coordinator with one probe and, by default, one active goal on x."""

    def __init__(self, adviser=ADVISERS["mock"], goals=(("a", "x", 1),), follow=("probe",), limits=FAST, store=None,
                 budget=50, policies=None, probe=None):
        clock = lambda: datetime.now(timezone.utc)  # noqa: E731
        scopes = {"alice": ("operator", {("lab", "x"), ("lab", "y"), ("lab", "z"), ("field", "x")})}
        self.book = PersistentGoalBook(clock, scopes, store) if store else GoalBook(clock, scopes)
        self.goals, self.lines, self.budget = {}, [], budget
        self.probe = probe or Probe()
        self.collector = Collector("synthetic", "lab", (self.probe,), time.time)
        self.loop = Coordinator(self.book, self.collector, adviser, NEEDS, follow=follow, limits=limits,
                                policies=Registry().build({"version": 1, **(policies or {})}), log=self.lines.append)
        for args in goals:
            self.add(*args)

    def add(self, key, place="x", priority=1, state="active", environment="lab"):
        now = datetime.now(timezone.utc)
        self.goals[key] = Proposal(key, "alice", "operator", environment, place, "Private words", (), priority, self.budget,
                                   30, now, now + timedelta(hours=1), "v", "c", "l", state)
        self.book.create("alice", self.goals[key], f"create-{key}")

    def revise(self, key="a", revision=1):
        self.goals[key] = replace(self.goals[key], objective="Other")
        self.book.update("alice", self.goals[key], revision, f"revise-{key}-{revision}")

    @property
    def seen(self):
        return [(r["goal"], r["reason"], r["trigger"]) for r in self.loop.status()["results"]]

    async def until(self, check, seconds=3):
        end = time.monotonic() + seconds
        while not check():
            assert time.monotonic() < end, self.loop.status()
            assert not self.task.done(), self.task
            await asyncio.sleep(0.005)

    async def __aenter__(self):
        self.others = asyncio.all_tasks()
        self.task = asyncio.create_task(self.loop.run())
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *exc):
        self.task.cancel()
        await asyncio.wait({self.task}, timeout=3)
        assert self.task.cancelled() and self.probe.closed and self.loop.state == "stopped"
        assert asyncio.all_tasks() <= self.others  # nothing keeps running


def run(test):
    @wraps(test)
    def wrapped(*args, **kwargs):
        asyncio.run(asyncio.wait_for(test(*args, **kwargs), 15))
    return wrapped


async def ticks(seconds):
    """Wait in short steps. A busy computer delays them like the loop, so the loop gets its share of turns."""
    for _ in range(round(seconds / 0.05)):
        await asyncio.sleep(0.05)


# Working

@run
async def test_a_new_sample_leads_to_one_review_and_later_changes_to_more():
    async with Session() as s:
        await s.until(lambda: s.seen == [("a", "observe", None)])
        s.probe.sample(10)
        await s.until(lambda: s.seen[1:] == [("a", "proposed", "goal")])
        s.probe.sample(10.2)
        await asyncio.sleep(0.3)
        assert len(s.seen) == 2
        s.probe.sample(12)
        await s.until(lambda: s.seen[2:] == [("a", "proposed", "delta")])
        last = s.loop.status()["results"][-1]
        assert (last["revision"], last["intent"], last["evidence"]) == (1, "review", ["probe-3"])
        assert [json.loads(line)["reason"] for line in s.lines] == ["observe", "proposed", "proposed"]
        assert "Private" not in "".join(s.lines)


@run
async def test_without_goals_or_samples_it_waits_without_work():
    async def never(review):
        raise AssertionError("no review is due")
    async with Session(never, goals=()) as s:
        s.probe.sample(10)
        await asyncio.sleep(0.3)
        assert s.seen == [] and s.loop.status()["counts"] == {}
    async with Session(never) as s:
        await asyncio.sleep(0.3)
        assert s.seen == [("a", "observe", None)] and s.lines and len(s.lines) == 1  # said once


@run
async def test_an_idle_loop_does_not_spin():
    async with Session(limits=replace(FAST, pause=0.1)) as s:
        checks, real = 0, s.loop._track

        def count():
            nonlocal checks
            checks += 1
            real()
        s.loop._track = count
        await asyncio.sleep(0.1)
        checks, began, used = 0, time.monotonic(), time.process_time()
        await ticks(1)
        assert 5 <= checks <= (time.monotonic() - began) / 0.11 + 2    # pause and gap
        assert time.process_time() - used < 0.3


@run
async def test_a_storm_of_samples_is_checked_at_a_bounded_rate():
    async with Session(limits=replace(FAST, gap=0.1), goals=(("a", "x", 1), ("b", "y", 1))) as s:
        checks, real = 0, s.loop._track

        def count():
            nonlocal checks
            checks += 1
            real()
        s.loop._track = count
        began = time.monotonic()
        for n in range(400):
            s.probe.sample(10 + n % 2 * 5, "xy"[n % 2])
            await asyncio.sleep(0.001)
        # A busy computer takes longer to send them all, so the bound is a rate.
        assert 2 <= checks <= (time.monotonic() - began) / 0.1 + 2
        assert s.collector.intake.pending <= 2 and not s.collector.intake.degraded


@run
async def test_only_active_goals_on_configured_resources_are_taken_up():
    async with Session(goals=(("draft", "x", 1, "draft"), ("other", "z", 1),
                              ("elsewhere", "x", 1, "active", "field"))) as s:
        s.probe.sample(10)
        await asyncio.sleep(0.2)
        assert s.seen == []
        s.add("late", "y")
        s.probe.sample(10, "y")
        await s.until(lambda: ("late", "proposed", "goal") in s.seen)


@run
async def test_a_source_that_is_not_followed_is_read_at_its_interval():
    async with Session(follow=()) as s:
        s.probe.sample(10)
        await s.until(lambda: ("a", "proposed", "goal") in s.seen)
        reads, began = s.probe.reads, time.monotonic()
        await ticks(0.5)
        assert 3 <= s.probe.reads - reads <= (time.monotonic() - began) / 0.1 + 2 and s.probe.streams == 0
        s.probe.broken = True
        await s.until(lambda: s.seen[-1] == ("a", "observe", None))
        assert s.loop.status()["sources"]["probe"] == {"state": "unavailable", "reason": "failed", "given_up": False}
        s.probe.broken = False
        s.probe.sample(20)
        await s.until(lambda: s.seen[-1] == ("a", "proposed", "delta"))
        s.probe.broken = True
        await s.until(lambda: s.seen[-1] == ("a", "observe", None))  # the same reason is said again


@run
async def test_followed_and_read_sources_work_side_by_side():
    first, second = Probe(), Probe(replace(SOURCE, source_id="other"))
    book = GoalBook(lambda: datetime.now(timezone.utc), {})
    collector = Collector("synthetic", "lab", (first, second), time.time)
    loop = Coordinator(book, collector, ADVISERS["mock"], NEEDS, follow=("probe",), limits=FAST)
    task = asyncio.create_task(loop.run())
    await asyncio.sleep(0.25)
    task.cancel()
    await asyncio.wait({task})
    assert (first.reads, first.streams) == (0, 1) and second.reads >= 2 and second.streams == 0

    class Plain:
        source, discover, read, health, close = SOURCE, Probe.discover, Probe.read, Probe.health, Probe.close
    with pytest.raises(ValueError):
        Coordinator(book, Collector("synthetic", "lab", (Plain(),)), ADVISERS["mock"], NEEDS, follow=("probe",))


# Changes during a review

def held():
    """An adviser that answers when the test says so."""
    class Adviser:
        def __init__(self):
            self.started, self.go, self.calls = asyncio.Event(), asyncio.Event(), 0

        async def __call__(self, review):
            self.calls += 1
            self.started.set()
            await self.go.wait()
            return "review"
    return Adviser()


@pytest.mark.parametrize("change,reason", [
    (lambda s: s.revise(), "stale"), (lambda s: s.book.cancel("alice", "a", 1, "stop"), "stale"),
    (lambda s: s.book.cancel("alice", "a", 1, "stop", revoke=True), "stale"),
    (lambda s: s.collector.revoke("probe", "x"), "stale"), (lambda s: s.probe.sample(11), "superseded"),
    (lambda s: s.probe.queue.put_nowait(None), "stale")],
    ids=["revised", "cancelled", "revoked", "evidence-revoked", "newer-sample", "source-ended"])
@run
async def test_a_change_during_a_review_voids_its_reply(change, reason):
    adviser = held()
    async with Session(adviser, limits=replace(FAST, timeout=2, retry=60)) as s:
        s.probe.sample(10)
        await adviser.started.wait()
        change(s)
        await asyncio.sleep(0.05)
        adviser.go.set()
        await s.until(lambda: ("a", reason, "goal") in s.seen)
        assert not any(r["intent"] for r in s.loop.status()["results"] if r["revision"] == 1)


@run
async def test_a_review_that_lost_its_evidence_is_repeated_when_there_is_some_again():
    adviser = held()
    async with Session(adviser, limits=replace(FAST, timeout=2)) as s:
        s.probe.sample(10)
        await adviser.started.wait()
        s.probe.queue.put_nowait(None)
        await asyncio.sleep(0.02)
        adviser.go.set()
        await s.until(lambda: ("a", "stale", "goal") in s.seen)
        s.probe.sample(10)  # no change that would trigger by itself
        await s.until(lambda: s.seen[-1] == ("a", "proposed", "deadline"))


@run
async def test_a_revised_goal_is_reviewed_again():
    adviser = held()
    async with Session(adviser, limits=replace(FAST, timeout=2)) as s:
        s.probe.sample(10)
        await adviser.started.wait()
        s.revise()
        adviser.go.set()
        await s.until(lambda: ("a", "proposed", "goal") in s.seen)
        assert s.loop.status()["results"][-1]["revision"] == 2


@run
async def test_evidence_that_expires_is_not_used():
    probe = Probe(replace(SOURCE, metrics=(replace(GAIN, max_age=0.3),)))
    adviser = held()
    async with Session(adviser, probe=probe, limits=replace(FAST, timeout=2, retry=60)) as s:
        now = time.time()
        probe.queue.put_nowait(MetricObservation("e1", "probe", "dummy", "synthetic", "lab", "x", "x", "gain", "dB", 1,
                                                 now, now, now + 0.3))
        await adviser.started.wait()
        await asyncio.sleep(0.4)
        adviser.go.set()
        await s.until(lambda: ("a", "stale", "goal") in s.seen)
        await s.until(lambda: s.seen[-1] == ("a", "observe", None))


# Failures

async def broken(review):
    raise RuntimeError("private detail")


async def slow(review):
    await asyncio.sleep(60)


async def wrong(review):
    return "act"


def not_async(review):
    raise RuntimeError


@pytest.mark.parametrize("adviser,reason", [(broken, "failed"), (slow, "timeout"), (wrong, "malformed"),
                                            (not_async, "failed")])
@run
async def test_a_failing_adviser_is_tried_a_few_times_then_left(adviser, reason):
    async with Session(adviser) as s:
        s.probe.sample(10)
        await s.until(lambda: s.loop.status()["counts"].get("given-up") == 1)
        reviews = [("a", reason, "goal"), ("a", reason, "deadline"), ("a", reason, "deadline")]
        assert [r for r in s.seen if r[1] != "observe"] == reviews
        await asyncio.sleep(0.3)
        assert s.loop.status()["counts"][reason] == 3 and "private detail" not in "".join(s.lines)
        s.probe.sample(20)  # a real change starts again
        await s.until(lambda: s.loop.status()["counts"]["given-up"] == 2)
        assert s.seen[-3:] == [("a", reason, "delta"), ("a", reason, "deadline"), ("a", reason, "deadline")]


@run
async def test_success_resets_the_count_of_failures():
    calls = 0

    async def flaky(review):
        nonlocal calls
        calls += 1
        if calls % 3:
            raise RuntimeError
        return "review"
    async with Session(flaky) as s:
        for turn in range(3):
            s.probe.sample(10 + turn % 2 * 5)
            await s.until(lambda: s.loop.status()["counts"].get("proposed", 0) == turn + 1)
            s.revise(revision=turn + 1)
        assert "given-up" not in s.loop.status()["counts"]


@run
async def test_an_adviser_that_ignores_its_timeout_blocks_others_until_it_stops():
    release, calls = asyncio.Event(), []

    async def stubborn(review):
        calls.append(review.goal)
        if len(calls) > 1:
            return "review"
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
        raise RuntimeError("late")
    async with Session(stubborn, goals=(("a", "x", 2), ("b", "y", 1))) as s:
        s.probe.sample(10), s.probe.sample(10, "y")
        await s.until(lambda: ("a", "timeout", "goal") in s.seen)
        await asyncio.sleep(0.3)
        assert calls == ["a"] and s.loop.status()["adviser_busy"]
        release.set()
        await s.until(lambda: ("b", "proposed", "goal") in s.seen)
        assert not s.loop.status()["adviser_busy"]


@run
async def test_a_followed_source_that_keeps_ending_is_given_up():
    async with Session() as s:
        s.probe.sample(10)
        await s.until(lambda: ("a", "proposed", "goal") in s.seen)
        s.probe.broken = True
        s.probe.queue.put_nowait(None)
        await s.until(lambda: s.loop.status()["sources"]["probe"]["given_up"])
        streams = s.probe.streams
        assert streams == 3  # it worked once, which counts as the first loss, then failed twice
        assert s.seen[-1] == ("a", "observe", None)
        s.probe.broken = False
        await asyncio.sleep(0.2)
        assert s.probe.streams == streams and s.loop.status()["state"] == "running"


@run
async def test_a_source_that_ends_but_still_brings_samples_is_kept():
    async with Session() as s:
        for turn in range(6):
            s.probe.sample(10)
            s.probe.queue.put_nowait(None)
            await s.until(lambda: s.probe.streams == turn + 2)
        assert not s.loop.status()["sources"]["probe"]["given_up"]


@run
async def test_a_source_that_returns_with_the_same_sample_gives_no_new_review():
    async with Session() as s:
        s.probe.sample(10)
        await s.until(lambda: ("a", "proposed", "goal") in s.seen)
        old = s.probe.latest["x"]
        s.probe.queue.put_nowait(None)
        await s.until(lambda: s.probe.streams == 2)
        s.probe.queue.put_nowait(old)
        await asyncio.sleep(0.2)
        assert s.loop.status()["counts"]["proposed"] == 1
        s.probe.sample(20)
        await s.until(lambda: s.seen[-1] == ("a", "proposed", "delta"))


@run
async def test_revoked_evidence_stays_revoked():
    async with Session() as s:
        s.collector.revoke("probe", "x")
        for value in (10, 20, 30):
            s.probe.sample(value)
            await asyncio.sleep(0.05)
        assert {reason for _, reason, _ in s.seen} == {"observe"}
        assert s.loop.status()["results"][-1]["missing"] == [["gain", "withheld"]]
        s.collector.intake._critical.extend([None] * 32)  # more critical events than fit
        s.collector.revoke("probe", "y")
        assert s.loop.status()["degraded"]
        s.collector.intake._critical.clear()
        await asyncio.sleep(0.2)
        assert s.loop.status()["degraded"]  # it never resynchronizes by itself


@run
async def test_a_damaged_store_stops_reviews_not_the_loop(tmp_path):
    async with Session(store=FileStore(tmp_path)) as s:
        good = (tmp_path / "goals.json").read_bytes()
        (tmp_path / "goals.json").write_text("{}")
        s.probe.sample(10)
        await s.until(lambda: (None, "unavailable", None) in s.seen)
        await asyncio.sleep(0.2)
        assert s.loop.status()["counts"]["unavailable"] == 1
        (tmp_path / "goals.json").write_bytes(good)
        await s.until(lambda: ("a", "proposed", "goal") in s.seen)


# Limits and end

@run
async def test_withdrawn_goals_make_room_for_new_ones():
    async with Session(goals=[(f"g{n}", "x", 1) for n in range(33)]) as s:
        await s.until(lambda: any(r[1] == "full" for r in s.seen))
        await asyncio.sleep(0.2)
        assert s.loop.status()["counts"]["full"] == 1
        for n in range(32):
            s.book.cancel("alice", f"g{n}", 1, f"stop-{n}")
        s.probe.sample(10)
        await s.until(lambda: ("g32", "proposed", "goal") in s.seen)


@run
async def test_results_and_reviews_are_bounded():
    limits = replace(FAST, results=3, reviews=4)
    async with Session(limits=limits, policies={"trigger": {"name": "period", "options": {"every": 0.05, "debounce": 0.01}}}
                       ) as s:
        s.probe.sample(10)
        await s.until(lambda: s.loop.status()["counts"].get("budget"))
        status = s.loop.status()
        assert status["counts"]["proposed"] == 4 and status["reviews_left"] == 0 and len(status["results"]) == 3


@run
async def test_a_spent_goal_does_not_hold_up_another():
    always = {"trigger": {"name": "period", "options": {"every": 0.001, "debounce": 0.001}}}
    async with Session(goals=(("a", "x", 9),), budget=1, policies=always) as s:
        s.probe.sample(10)
        await s.until(lambda: ("a", "budget", "period") in s.seen)  # due again at every check
        s.add("b", "y")
        s.probe.sample(10, "y")
        await s.until(lambda: ("b", "proposed", "goal") in s.seen)


@run
async def test_stopping_as_a_sample_arrives_ends_the_loop():
    session = Session()
    received = asyncio.Event()
    receive = session.collector.intake.receive

    async def notify():
        sample = await receive()
        received.set()
        return sample

    session.collector.intake.receive = notify
    async with session as s:
        s.probe.sample(10)
        # Exit the session on the same turn that receive completes.
        await received.wait()
    assert s.task.cancelled() and s.probe.closed


@run
async def test_stopping_during_a_review_ends_everything():
    adviser = held()
    async with Session(adviser, limits=replace(FAST, timeout=60)) as s:
        s.probe.sample(10)
        await adviser.started.wait()
        assert s.loop.status()["state"] == "running"
    assert s.loop.status()["state"] == "stopped"
    with pytest.raises(ValueError):
        await s.loop.run()


@run
async def test_a_source_that_does_not_close_cannot_block_the_end(monkeypatch):
    monkeypatch.setattr("agentic_orchestrator.runtime.coordinator.CLOSING", 0.05)

    class Stuck(Probe):
        async def close(self):
            self.closed = True
            await asyncio.sleep(60)
    began = time.monotonic()
    async with Session(probe=Stuck()):
        pass
    assert time.monotonic() - began < 1


# Configuration

def document(**changes):
    source = {"source_id": "f", "producer": "dummy", "environment_type": "synthetic", "environment_id": "lab",
              "trusted_time": True, "metrics": [{"key": "gain", "type": "number", "unit": "dB"}],
              "resources": [{"node": "3", "resource": "node:3"}]}
    doc = {"version": 1, "environment": {"type": "synthetic", "id": "lab"},
           "sources": [{"type": "fixture", "source": source, "options": {"values": [
               {"metric": "gain", "node": "3", "value": 5}]}}],
           "needs": [{"resource": "node:3", "metrics": ["gain"]}],
           "limits": {"pause": 0.1, "gap": 0.05, "poll": 0.1}}
    return {k: v for k, v in {**doc, **changes}.items() if v is not None}


@pytest.mark.parametrize("changes", [
    {"version": 2}, {"version": True}, {"environment": None}, {"environment": {"type": "synthetic"}},
    {"environment": {"type": "synthetic", "id": "other"}}, {"environment": {"type": "synthetic", "id": "lab", "x": 1}},
    {"sources": None}, {"sources": {}}, {"sources": [1]}, {"sources": [{"type": "shell"}]}, {"needs": None}, {"needs": []},
    {"needs": {"node:3": ["gain"]}}, {"needs": [{"resource": "node:3"}]}, {"needs": [{"resource": "node:3", "metrics": []}]},
    {"needs": [{"resource": "node:3", "metrics": "gain"}]}, {"needs": [{"resource": "a b", "metrics": ["gain"]}]},
    {"needs": [{"resource": "node:3", "metrics": ["gain"]}] * 2}, {"needs": [{"resource": "node:3", "metrics": [{}]}]},
    {"needs": [{"resource": "node:3", "metrics": ["gain"], "x": 1}]}, {"other": 1}, {"adviser": "os.system"},
    {"adviser": ["mock"]}, {"follow": ["unknown"]}, {"follow": 1}, {"policies": {"trigger": {"name": "x"}}},
    {"policies": []}, {"limits": {"other": 1}}, {"limits": []}, *({"limits": {name: value}} for name, value in [
        ("pause", 0), ("pause", 61), ("gap", 0), ("gap", "1"), ("poll", 0.01), ("timeout", 0), ("timeout", 61),
        ("retry", 0), ("retry", 3601), ("retries", -1), ("retries", 1.5), ("results", 0), ("results", 1025),
        ("reviews", 0), ("reviews", True)])])
def test_a_wrong_configuration_is_refused(changes):
    with pytest.raises(ValueError):
        configure(document(**changes), GoalBook(lambda: datetime.now(timezone.utc), {}))


def test_the_local_advisers():
    class Review:
        missing = ()
    assert asyncio.run(ADVISERS["deterministic"](Review)) == asyncio.run(ADVISERS["mock"](Review)) == "review"
    Review.missing = (("gain", "expired"),)
    assert asyncio.run(ADVISERS["deterministic"](Review)) == "observe"


def test_configured_parts_are_used():
    seen = []

    async def own(review):
        seen.append(review)
    loop = configure(document(adviser="own", follow=["f"], needs=[{"resource": "node:3", "metrics": [
        {"metric": "gain", "source_id": "f"}]}], limits={"reviews": 7}), GoalBook(lambda: START, {}), advisers={"own": own})
    chosen = {"trigger": {"name": "period", "options": {"every": 9}}}
    built = configure(document(policies=chosen), GoalBook(lambda: START, {}))
    assert type(built._planner._policies.trigger) is Period
    assert loop.status() == {
        "state": "ready", "degraded": False, "adviser_busy": False, "reviews_left": 7, "counts": {}, "results": [],
        "sources": {"f": {"state": "unknown", "reason": "not-read", "given_up": False}}}


START = datetime(2026, 1, 1, tzinfo=timezone.utc)


# The service

def inspect(process):
    with socket.socket(socket.AF_UNIX) as link:
        link.settimeout(5)
        link.connect(f"\0agentic_orchestrator.inspection.{process.pid}")
        return json.loads(link.makefile().read())


def config(path, doc):
    path.unlink(missing_ok=True)
    path.write_text(json.dumps(doc))
    path.chmod(0o400)
    return str(path)


def eventually(check, seconds=5):
    end = time.monotonic() + seconds
    while not (found := check()):
        assert time.monotonic() < end
        time.sleep(0.02)
    return found


class Controller(BaseHTTPRequestHandler):
    """Answers like the controller's observation export, for six synthetic nodes, and notes every request."""

    requests, started = [], time.time()

    def do_GET(self):
        self.requests.append((self.command, self.path.split("?")[0]))
        now, nodes = time.time(), [str(n) for n in range(3, 9)]
        seq = int((now - self.started) * 10) + 1
        doc = {"schema": "controller-observations/1", "instance": "i", "now": now, "next": seq * 10 + 9,
               "nodes": {n: {"status": "ok", "gap": False, "refused": 0, "apps": {"A": {"measurements": "all"}}}
                         for n in nodes},
               "observations": [{"seq": seq * 10 + k, "node": int(n), "values": {"gain": 5}, "sent_at": now,
                                 "received_at": now, "source": n, "message_id": f"m{seq}-{n}", "correlation_id": None,
                                 "stale": False} for k, n in enumerate(nodes)]}
        body = json.dumps(doc).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _refuse(self):
        self.requests.append((self.command, self.path))
        self.send_error(405)
    do_POST = do_PUT = do_DELETE = do_PATCH = _refuse

    def log_message(self, *args):
        pass


def test_the_service_reviews_goals_on_six_nodes_and_only_reads(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Controller)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Controller.requests.clear()
    nodes = [f"node:{n}" for n in range(3, 9)]
    source = {"source_id": "c", "producer": "dummy", "environment_type": "synthetic", "environment_id": "lab",
              "trusted_time": True, "metrics": [{"key": "gain", "type": "number", "unit": "dB"}],
              "resources": [{"node": n[5:], "resource": n, "app": "A"} for n in nodes]}
    (tmp_path / "state").mkdir()
    env = {"AGENTIC_INSPECTION": "true", "AGENTIC_ORCHESTRATOR_STORE": str(tmp_path / "state"),
           "AGENTIC_GOAL_INTAKE": write(tmp_path / "operators.json", entry(resources=nodes)),
           "AGENTIC_COORDINATOR": config(tmp_path / "loop.json", document(
               adviser="mock", policies={"trigger": {"name": "change", "options": {"tolerant": True}}},
               needs=[{"resource": n, "metrics": ["gain"]} for n in nodes],
               sources=[{"type": "rest", "source": source, "options": {
                   "origin": f"http://127.0.0.1:{server.server_port}", "fields": {"gain": "gain"},
                   "sampled_on_send": True}}]))}
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    process = launch(tmp_path, **env)

    def proposed():
        doc = inspect(process)
        assert doc["mode"] == "observe-only" and doc["recommendation"] is None
        return {r["goal"] for r in doc["reviews"]["results"] if r["reason"] == "proposed"}
    try:
        assert inspect(process)["reviews"]["state"] == "running"
        for n in range(6):
            draft = {**DRAFT, "goal": f"g{n}", "request_id": f"r{n}", "resource": nodes[n], "expires_at": later}
            assert client(process, draft)[0] == 0
        time.sleep(0.4)
        assert proposed() == set()  # drafts are never reviewed
        for n in range(6):
            assert client(process, {"action": "activate", "goal": f"g{n}", "revision": 1, "request_id": f"a{n}"})[0] == 0
        eventually(lambda: proposed() == {f"g{n}" for n in range(6)})
        assert client(process, {"action": "revoke", "goal": "g0", "revision": 2, "request_id": "s0"})[0] == 0
    finally:
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=10)
    assert (process.returncode, err) == (0, "")
    assert DETAILS_TEXT not in out and '"audit": "review"' in out
    process = launch(tmp_path, **env)  # a restart keeps the goals and withdrawals, and reads anew
    try:
        eventually(lambda: proposed() == {f"g{n}" for n in range(1, 6)})
    finally:
        process.terminate()
        assert process.communicate(timeout=10)[1] == "" and process.returncode == 0
        server.shutdown()
        server.server_close()
    assert set(Controller.requests) == {("GET", "/observations")}


DETAILS_TEXT = DRAFT["text"]


def test_the_service_needs_a_valid_configuration_and_the_goal_intake(tmp_path):
    good = config(tmp_path / "loop.json", document())
    intake = write(tmp_path / "operators.json", entry())
    process = launch(tmp_path, wait=False, AGENTIC_COORDINATOR=good)
    assert process.communicate(timeout=10)[1] == "AGENTIC_COORDINATOR needs AGENTIC_GOAL_INTAKE\n"
    assert process.returncode == 2
    open_file = tmp_path / "open.json"
    open_file.write_text(json.dumps(document()))
    open_file.chmod(0o666)
    for path in ("", "loop.json", str(tmp_path / "none"), str(open_file), config(tmp_path / "bad.json", document(other=1))):
        process = launch(tmp_path, wait=False, AGENTIC_COORDINATOR=path, AGENTIC_GOAL_INTAKE=intake)
        assert process.communicate(timeout=10)[1] == "Invalid coordinator configuration\n" and process.returncode == 2
    process = launch(tmp_path, AGENTIC_COORDINATOR=good, AGENTIC_GOAL_INTAKE=intake)  # without inspection
    try:
        now = datetime.now(timezone.utc)
        assert client(process, {**DRAFT, "expires_at": (now + timedelta(hours=1)).isoformat()})[0] == 0
        assert client(process, {"action": "activate", "goal": "g1", "revision": 1, "request_id": "r2"})[0] == 0
        rows = []
        while not rows or rows[-1]["audit"] != "review" or rows[-1]["reason"] != "proposed":
            rows.append(json.loads(process.stdout.readline()))
    finally:
        process.terminate()
        process.communicate(timeout=10)
    assert process.returncode == 0


def test_off_means_that_nothing_is_added(tmp_path):
    env = {"AGENTIC_INSPECTION": "true", "AGENTIC_GOAL_INTAKE": write(tmp_path / "operators.json", entry())}
    process = launch(tmp_path, **env)
    try:
        assert "reviews" not in inspect(process)
    finally:
        process.terminate()
        assert process.communicate(timeout=10) == ("", "")
