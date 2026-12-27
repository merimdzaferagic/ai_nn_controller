"""From sources to evidence for a goal: qualification, withdrawal, limits and failures."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from agentic_orchestrator.goal_lifecycle.goals import GoalBook, Proposal
from agentic_orchestrator.observation.collector import Collector, GoalEvidence, Need
from agentic_orchestrator.observation.evidence import Evidence, Ledger
from agentic_orchestrator.observation.intake import Event, Intake
from agentic_orchestrator.observation.metrics import (Metric, MetricObservation, NoSample, Resource, Source,
                                                      to_evidence)
from agentic_orchestrator.observation.rest import rest_sources

START = 1_000_000.0
LEVEL, MODE = Metric("level", "number", "dB", 0, 99), Metric("mode", "state", "none", states=("auto", "manual"))
AMP, ROADM = Resource("3", "node:3"), Resource("4", "node:4")
SOURCE = Source("probe", "dummy", "synthetic", "lab", (LEVEL, MODE), (AMP, ROADM), trusted_time=True)
NEED = (Need("level"),)


class Clock:
    now = START

    def __call__(self):
        return self.now


class Feed:
    """A source whose reads and stream are scripted by the test."""

    def __init__(self, source=SOURCE, read=(), stream=()):
        self.source, self.answer, self.stream = source, read, stream
        self.active = self.peak = self.closed = 0

    async def discover(self):
        return self.source.metrics

    async def read(self, selection):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0.01)
            answer = self.answer() if callable(self.answer) else self.answer
            if answer == "hang":
                await asyncio.sleep(60)
            return answer
        finally:
            self.active -= 1

    async def subscribe(self, selection):
        try:
            for item in self.stream:
                if item == "hang":
                    await asyncio.sleep(60)
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            self.closed += 1

    async def health(self):
        raise AssertionError("not needed")

    async def close(self):
        self.closed += 1


def sample(value=1, at=START, metric=LEVEL, place=AMP, source=SOURCE, identity=None, **changes):
    fields = dict(observation_id=identity or f"{source.source_id}-{metric.key}-{place.node}-{at}",
                  source_id=source.source_id, producer=source.producer,
                  environment_type=source.environment_type, environment_id=source.environment_id,
                  node=place.node, resource=place.resource, metric=metric.key, unit=metric.unit, value=value,
                  measured_at=at, received_at=at, valid_until=at + metric.max_age, app=place.app)
    return MetricObservation(**{**fields, **changes})


def absence(reason="no-sample", status="unknown", metric=LEVEL, place=AMP, source=SOURCE):
    return NoSample(status, source.source_id, metric.key, place, reason, START)


def goal(clock, record_id="goal", resource="node:3", environment="lab", freshness=5, state="active", **changes):
    book = GoalBook(lambda: datetime.fromtimestamp(clock(), timezone.utc),
                    {"alice": ("operator", {(environment, resource)})})
    begin = datetime.fromtimestamp(START - 10, timezone.utc)
    book.create("alice", replace(Proposal(record_id, "alice", "operator", environment, resource, "Keep level", (), 1, 5,
                                          freshness, begin, begin + timedelta(hours=1), "p1", "c1", "l1", state),
                                 **changes), "r1")
    return book


def setup(*sources, **limits):
    clock = Clock()
    return Collector("synthetic", "lab", sources or (Feed(),), clock, **limits), clock, goal(clock)


def missing(collector, book, needs=NEED):
    found = collector.evidence(book, "goal", needs)
    assert not found.sufficient
    return dict(found.missing)


# Qualified and displayed

def test_a_current_sample_supports_only_the_goal_for_its_resource():
    collector, clock, book = setup()
    record = sample(3)
    assert collector.accept("probe", record) == "accepted"
    assert collector.accept("probe", sample(9, place=ROADM)) == "accepted"
    found = collector.evidence(book, "goal", NEED)
    assert found == GoalEvidence("goal", 1, "synthetic", "lab", START, (record.observation_id,))
    assert found.sufficient and collector.current(record.observation_id) == record
    other = goal(clock, resource="node:4")
    assert collector.evidence(other, "goal", NEED).references == ("probe-level-4-1000000.0",)


def test_every_need_must_be_met():
    collector, _, book = setup()
    collector.accept("probe", sample())
    found = collector.evidence(book, "goal", (Need("level"), Need("mode"), Need("other")))
    assert len(found.references) == 1 and not found.sufficient
    assert found.missing == (("mode", "undeclared"), ("other", "undeclared"))
    for needs in ((), [Need("level")], (Need("level"),) * 33):
        with pytest.raises(ValueError):
            collector.evidence(book, "goal", needs)


def test_a_source_without_measurement_times_is_displayed_but_never_evidence():
    source = replace(SOURCE, trusted_time=False)
    collector, _, book = setup(Feed(source))
    record = sample(source=source)
    assert collector.accept("probe", record) == "displayed"
    assert collector.shown == (record,) and missing(collector, book) == {"level": "untrusted-time"}
    assert collector.current(record.observation_id) is None


@pytest.mark.parametrize("change", [
    {"state": "draft"}, {"created_at": datetime.fromtimestamp(START - 20, timezone.utc),
                         "expires_at": datetime.fromtimestamp(START + 1, timezone.utc)}])
def test_an_inactive_or_expired_goal_gets_nothing(change):
    collector, clock, _ = setup()
    book = goal(clock, **change)
    clock.now += 2
    collector.accept("probe", sample(at=START + 2))
    assert missing(collector, book) == {"level": "goal"}


def test_a_withdrawn_or_superseded_goal_gets_nothing():
    collector, clock, book = setup()
    collector.accept("probe", sample())
    first = book.inspect("goal").goal
    book.create("alice", replace(first, record_id="other", priority=9), "r2")
    assert missing(collector, book) == {"level": "goal"}
    assert collector.evidence(book, "other", NEED).sufficient
    book.cancel("alice", "other", 1, "r3")
    assert collector.evidence(book, "goal", NEED).sufficient
    book.cancel("alice", "goal", 1, "r4", revoke=True)
    assert missing(collector, book) == {"level": "goal"}


def test_the_goals_environment_and_freshness_apply():
    collector, clock, _ = setup()
    collector.accept("probe", sample())
    assert missing(collector, goal(clock, environment="field")) == {"level": "environment"}
    book = goal(clock, freshness=2)
    clock.now += 1.9
    assert collector.evidence(book, "goal", NEED).sufficient
    clock.now += 0.1
    assert missing(collector, book) == {"level": "too-old"}


def test_evidence_expires():
    collector, clock, book = setup()
    record = sample()
    collector.accept("probe", record)
    clock.now += 5
    book = goal(clock, freshness=60)
    assert missing(collector, book) == {"level": "expired"} and collector.current(record.observation_id) is None


# Repeats, order and conflicts

def test_a_repeated_sample_counts_once_and_keeps_its_age():
    collector, clock, book = setup()
    record = sample()
    assert collector.accept("probe", record) == "accepted"
    clock.now += 3
    assert collector.accept("probe", replace(record, received_at=clock.now)) == "duplicate"
    assert collector.evidence(book, "goal", NEED).references == (record.observation_id,)
    assert collector.current(record.observation_id).received_at == START and collector.intake.pending == 1
    clock.now += 2
    assert collector.accept("probe", replace(record, received_at=clock.now)) == "refused"
    assert missing(collector, book) == {"level": "refused"}


def test_a_newer_sample_with_the_same_value_replaces_the_old_one():
    collector, clock, book = setup()
    old, new = sample(at=START), sample(at=START + 1)
    collector.accept("probe", old)
    clock.now += 1
    assert collector.accept("probe", new) == "accepted"
    assert collector.evidence(book, "goal", NEED).references == (new.observation_id,)
    assert collector.current(old.observation_id) is None


def test_an_older_sample_never_replaces_a_newer_one():
    collector, clock, book = setup()
    clock.now += 2
    new = sample(at=START + 2)
    collector.accept("probe", new)
    assert collector.accept("probe", sample(7, at=START + 1)) == "out-of-order"
    assert collector.evidence(book, "goal", NEED).references == (new.observation_id,)
    assert collector.shown == (new,)


@pytest.mark.parametrize("change", [
    {"identity": "other", "value": 8}, {"identity": "other"}, {"value": 8},
    {"at": START + 1, "identity": "probe-level-3-1000000.0"}])
def test_conflicting_samples_count_for_nothing_until_a_newer_one(change):
    collector, clock, book = setup()
    first = sample()
    collector.accept("probe", first)
    clock.now += 1
    assert collector.accept("probe", sample(**{"value": 1, **change})) == "conflict"
    assert missing(collector, book) == {"level": "conflict"}
    if "at" not in change:
        assert collector.accept("probe", first) == "conflict"
    else:
        assert collector.accept("probe", first) == "out-of-order"
    assert missing(collector, book) == {"level": "conflict"}
    clock.now += 1
    assert collector.accept("probe", sample(at=START + 2)) == "accepted"
    assert collector.evidence(book, "goal", NEED).sufficient


def test_one_identity_for_two_series_withdraws_both():
    collector, _, book = setup()
    collector.accept("probe", sample(identity="same", place=ROADM))
    assert collector.accept("probe", sample(identity="same")) == "conflict"
    assert missing(collector, book) == {"level": "conflict"} and collector.current("same") is None


def test_disagreeing_sources_need_an_explicit_choice():
    second = replace(SOURCE, source_id="second")
    collector, _, book = setup(Feed(), Feed(second))
    collector.accept("probe", sample(1))
    collector.accept("second", sample(1, source=second))
    assert len(collector.evidence(book, "goal", NEED).references) == 2
    clock = collector._clock
    clock.now += 1
    collector.accept("second", sample(2, at=START + 1, source=second))
    assert missing(collector, book) == {"level": "conflict"}
    chosen = collector.evidence(book, "goal", (Need("level", "second"),))
    assert chosen.references == ("second-level-3-1000001.0",)


def test_one_good_source_is_enough_and_apps_on_one_node_do_not_disagree():
    second = replace(SOURCE, source_id="second")
    apps = replace(SOURCE, resources=(Resource("3", "node:3", "One"), Resource("3", "node:3", "Two")))
    collector, clock, book = setup(Feed(apps), Feed(second))
    collector.accept("second", absence("timeout", "unavailable", source=second))
    clock.now += 1
    collector.accept("probe", sample(1, place=apps.resources[0], source=apps, identity="a"))
    collector.accept("probe", sample(2, START + 1, place=apps.resources[1], source=apps, identity="b"))
    assert collector.evidence(book, "goal", NEED).references == ("b",)


def test_labelled_values_are_separate_quantities():
    metric = replace(LEVEL, labels=(("port", ("a", "b")),))
    source = replace(SOURCE, metrics=(metric,))
    collector, _, book = setup(Feed(source))
    collector.accept("probe", sample(1, identity="a", labels=(("port", "a"),)))
    collector.accept("probe", sample(2, identity="b", labels=(("port", "b"),)))
    assert collector.evidence(book, "goal", NEED).references == ("a", "b")
    collector.accept("probe", absence(source=source))
    assert missing(collector, book) == {"level": "no-sample"}


# Scope

@pytest.mark.parametrize("change", [
    {"source_id": "other"}, {"producer": "x"}, {"environment_id": "field"}, {"environment_type": "physical"},
    {"node": "9"}, {"resource": "node:9"}, {"app": "x"}, {"metric": "power"}, {"unit": "W"}, {"value": 100},
    {"value": "auto"}, {"valid_until": START + 6}, {"received_at": START + 1}, {"labels": (("a", "b"),)}])
def test_a_report_outside_the_declaration_is_refused(change):
    collector, _, book = setup()
    assert collector.accept("probe", replace(sample(), **change)) == "refused"
    assert not collector.evidence(book, "goal", NEED).references and collector.intake.pending == 0


def test_a_source_cannot_speak_for_another():
    second = replace(SOURCE, source_id="second")
    collector, _, _ = setup(Feed(), Feed(second))
    assert collector.accept("second", sample()) == "refused"
    collector.accept("probe", sample())
    assert collector.accept("second", absence()) == "refused"
    assert collector.accept("probe", absence(place=Resource("9", "node:9"))) == "refused"
    assert len(collector.shown) == 1
    assert collector.current("probe-level-3-1000000.0")
    with pytest.raises(KeyError):
        collector.accept("third", sample())
    with pytest.raises(ValueError):
        collector.accept("probe", {"value": 1})


def test_environments_do_not_mix_and_a_twin_is_never_evidence():
    twin = replace(SOURCE, environment_type="twin")
    untimed = replace(SOURCE, trusted_time=False)
    many = tuple(Feed(replace(untimed, source_id=f"s{n}")) for n in range(33))
    assert setup(*many[:32])
    for sources in ((Feed(twin),), (Feed(replace(twin, trusted_time=False)),), (Feed(), Feed()),
                    (Feed(untimed), Feed(untimed)), (object(),), many):
        with pytest.raises(ValueError):
            setup(*sources)
    clock = Clock()
    collector = Collector("twin", "lab", (Feed(twin),), clock)
    record = sample(source=twin)
    assert collector.accept("probe", record) == "accepted" and collector.shown == (record,)
    assert missing(collector, goal(clock)) == {"level": "twin"} and collector.current(record.observation_id) is None


def test_derived_samples_never_stand_in_for_raw_ones():
    collector, clock, book = setup()
    raw = sample(4)
    derived = replace(sample(5, identity="d1"), transformation="mean", source_ids=(raw.observation_id,))
    assert collector.accept("probe", derived) == "refused"
    collector.accept("probe", raw)
    assert collector.accept("probe", derived) == "derived"
    assert collector.evidence(book, "goal", NEED).references == (raw.observation_id,)
    assert collector.current("d1") is None and set(collector.shown) == {raw, derived}
    collector.accept("probe", absence())
    assert missing(collector, book) == {"level": "no-sample"}


def test_a_derived_sample_does_not_hide_why_there_is_no_raw_one():
    collector, _, book = setup()
    raw = sample(4)
    collector.accept("probe", raw)
    collector.accept("probe", replace(raw, observation_id="d1", transformation="mean",
                                      source_ids=(raw.observation_id,)))
    collector.accept("probe", sample(5))
    assert missing(collector, book) == {"level": "conflict"}


# Loss, revocation and restart

@pytest.mark.parametrize("reason,status", [("connection", "unavailable"), ("gap", "unknown"), ("expired", "stale")])
def test_an_absence_withdraws_evidence_until_the_source_reports_again(reason, status):
    collector, clock, book = setup()
    record = sample()
    collector.accept("probe", record)
    assert collector.accept("probe", absence(reason, status)) == "absent"
    assert missing(collector, book) == {"level": reason}
    assert collector.accept("probe", record) == "duplicate"  # still valid, so it counts again
    assert collector.evidence(book, "goal", NEED).sufficient


def test_an_overlapping_read_changes_nothing():
    collector, _, book = setup()
    collector.accept("probe", sample())
    assert collector.accept("probe", absence("busy", "unavailable")) == "busy"
    assert collector.evidence(book, "goal", NEED).sufficient and collector.health("probe").state == "ready"


def test_revocation_holds_until_resync_and_old_samples_stay_out():
    collector, clock, book = setup()
    record = sample()
    collector.accept("probe", record)
    collector.accept("probe", sample(place=ROADM))
    assert collector.revoke("probe", "node:3") == "queued"
    assert missing(collector, book) == {"level": "withheld"} and collector.intake.take().kind == "revoked"
    clock.now += 1
    assert collector.accept("probe", record) == "withheld"
    newer = sample(at=START + 1)
    assert collector.accept("probe", newer) == "withheld" and missing(collector, book) == {"level": "withheld"}
    assert collector.current("probe-level-4-1000000.0")
    clock.now += 1
    collector.resync()
    assert missing(collector, book) == {"level": "undeclared"}
    assert collector.accept("probe", record) == collector.accept("probe", newer) == "superseded"
    assert missing(collector, book) == {"level": "superseded"}
    assert collector.accept("probe", sample(at=START + 2)) == "accepted"
    assert collector.evidence(book, "goal", NEED).sufficient
    for bad in (("probe", "node:9"), ("probe", "node:3", "telemetry")):
        with pytest.raises(ValueError):
            collector.revoke(*bad)
    assert collector.evidence(book, "goal", NEED).sufficient


def test_a_new_process_starts_without_evidence_and_ignores_earlier_samples():
    _, clock, book = setup()
    clock.now += 1
    restarted = Collector("synthetic", "lab", (Feed(),), clock)
    assert missing(restarted, book) == {"level": "undeclared"}
    assert restarted.accept("probe", sample(at=START + 0.5)) == "superseded"
    assert missing(restarted, book) == {"level": "superseded"}


# Limits

def test_too_many_critical_events_withhold_everything_until_resync():
    collector, _, book = setup(pending=1)
    collector.accept("probe", sample())
    assert collector.revoke("probe", "node:4") == "queued"
    assert collector.revoke("probe", "node:4", "cancelled") == "degraded"
    assert missing(collector, book) == {"level": "degraded"}
    assert collector.current("probe-level-3-1000000.0") is None
    assert collector.accept("probe", sample(at=START, metric=MODE, value="auto")) == "withheld"
    collector.resync()
    assert collector.accept("probe", sample(identity="new", at=START, metric=MODE, value="auto")) == "accepted"


def test_a_full_queue_loses_a_notice_but_not_the_evidence():
    collector, _, book = setup(pending=1)
    assert collector.accept("probe", sample(place=ROADM)) == "accepted"
    assert collector.accept("probe", sample()) == "not-queued"
    assert collector.evidence(book, "goal", NEED).sufficient
    assert collector.intake.take().identity == "node:4"
    assert collector.accept("probe", sample()) == "duplicate" and collector.intake.take().identity == "node:3"


def test_a_full_ledger_refuses_new_evidence_and_recovers():
    collector, clock, book = setup(records=1)
    collector.accept("probe", sample(place=ROADM))
    assert collector.accept("probe", sample()) == "ledger-full"
    assert missing(collector, book) == {"level": "ledger-full"}
    clock.now += 5
    assert collector.accept("probe", sample(at=START + 5)) == "accepted"


def test_the_number_of_series_is_bounded(monkeypatch):
    monkeypatch.setattr("agentic_orchestrator.observation.collector.MAX_SERIES", 1)
    collector, _, _ = setup()
    assert collector.accept("probe", sample()) == "accepted"
    assert collector.accept("probe", sample(place=ROADM)) == "full"
    assert len(collector.shown) == 1


@pytest.mark.parametrize("limits", [
    {"records": 0}, {"records": 1025}, {"pending": 0}, {"pending": 1025}, {"pending": True}, {"reads": 0},
    {"reads": 33}, {"timeout": 0}, {"timeout": 61}, {"timeout": "1"}])
def test_limits_are_bounded(limits):
    with pytest.raises(ValueError):
        setup(**limits)


def test_older_limits_keep_their_defaults_and_can_be_raised():
    clock = Clock()

    def event(n):
        return Event("telemetry", "s", "lab", f"r{n}", START, 1)

    def evidence(n):
        return Evidence("synthetic", "lab", "s", f"ref{n}", "r", "measurement", START, START + 5, "p", gain=1)
    for kwargs, size in (({}, 32), ({"limit": 40}, 40)):
        intake, ledger = Intake(clock, **kwargs), Ledger("synthetic", "lab", clock, **kwargs)
        key = ledger.bind("s", "measurement")
        assert [intake.offer(event(n)) for n in range(size + 1)] == ["queued"] * size + ["full"]
        for n in range(size):
            ledger.append(key, evidence(n))
        with pytest.raises(ValueError, match="full"):
            ledger.append(key, evidence(size))
        critical = Intake(clock, **kwargs)
        results = [critical.offer(Event("revoked", "s", "lab", f"r{n}", START)) for n in range(size + 1)]
        assert results == ["queued"] * size + ["degraded"]
    for limit in (0, 1025, 1.0, True):
        with pytest.raises(ValueError):
            Intake(clock, limit=limit)
        with pytest.raises(ValueError):
            Ledger("synthetic", "lab", clock, limit=limit)


# Events

def test_series_queue_apart_and_a_critical_event_clears_the_whole_scope():
    collector, clock, _ = setup()
    collector.accept("probe", sample())
    collector.accept("probe", sample("auto", metric=MODE))
    collector.accept("probe", sample(place=ROADM))
    assert collector.intake.pending == 3
    collector.revoke("probe", "node:3")
    taken = [collector.intake.take() for _ in range(3)]
    assert taken[0].kind == "revoked" and taken[1].sample.place == ROADM and taken[2] is None


def test_a_waiting_sample_with_a_long_life_does_not_expire_early():
    source = replace(SOURCE, metrics=(replace(LEVEL, max_age=60),))
    collector, clock, _ = setup(Feed(source))
    collector.accept("probe", sample(source=source, valid_until=START + 60))
    clock.now += 59
    assert collector.intake.take().sample.value == 1
    collector.accept("probe", sample(at=START + 59, source=source, valid_until=START + 119))
    clock.now += 60
    assert collector.intake.take() is None


@pytest.mark.parametrize("change", [
    {"gain": 1}, {"kind": "revoked"}, {"source": "x"}, {"environment": "x"}, {"identity": "x"},
    {"observed_at": START - 1}, {"sample": "x"}])
def test_an_event_must_match_its_sample(change):
    fields = dict(kind="telemetry", source="probe", environment="lab", identity="node:3", observed_at=START,
                  sample=sample())
    Intake(Clock()).offer(Event(**fields))
    with pytest.raises(ValueError):
        Intake(Clock()).offer(Event(**{**fields, **change}))


def test_a_collected_gain_converts_to_version_1_evidence():
    metric = Metric("gain", "number", "dB")
    source = replace(SOURCE, metrics=(metric,))
    collector, clock, book = setup(Feed(source))
    collector.accept("probe", sample(4, metric=metric))
    ref, = collector.evidence(book, "goal", (Need("gain"),)).references
    ledger = Ledger("synthetic", "lab", clock)
    ledger.append(ledger.bind("probe", "measurement"), to_evidence(collector.current(ref), provenance="collected"))
    assert ledger.current(ref).evidence.gain == 4


# Reading and following

def test_reads_are_bounded_and_one_failure_does_not_stop_the_others():
    sources = [Feed(replace(SOURCE, source_id=f"s{n}")) for n in range(6)]
    for item in sources[:3]:
        item.answer = (sample(source=item.source, identity=item.source.source_id),)
    sources[3].answer, sources[4].answer = "hang", lambda: 1 / 0
    sources[5].answer = ("not a report",)
    active, peak = [], []
    for item in sources:
        inner = item.read

        async def read(selection, inner=inner):
            active.append(1)
            peak.append(len(active))
            try:
                return await inner(selection)
            finally:
                active.pop()
        item.read = read
    collector, _, book = setup(*sources, reads=2, timeout=0.1)
    began = time.monotonic()
    asyncio.run(collector.refresh())
    assert max(peak) == 2 and time.monotonic() - began < 2
    assert [collector.health(f"s{n}").state for n in range(6)] == ["ready"] * 3 + ["unavailable"] * 3
    assert [collector.health(f"s{n}").reason for n in (3, 4, 5)] == ["timeout", "failed", "failed"]
    assert collector.evidence(book, "goal", NEED).references == ("s0", "s1", "s2")
    assert collector.health("s0").outcomes == (("accepted", 1),)


def test_a_failed_read_withdraws_what_the_source_said_before():
    feed = Feed(read=(sample(), sample("auto", metric=MODE)))
    collector, _, book = setup(feed, timeout=0.1)
    assert collector.health("probe").state == "unknown"
    asyncio.run(collector.refresh())
    assert collector.evidence(book, "goal", (Need("level"), Need("mode"))).sufficient
    feed.answer = "hang"
    asyncio.run(collector.refresh())
    assert missing(collector, book, (Need("level"), Need("mode"))) == {"level": "timeout", "mode": "timeout"}
    feed.answer = (sample(),) * 1025
    asyncio.run(collector.refresh())
    assert missing(collector, book) == {"level": "failed"}


def test_following_ends_visibly_and_one_failed_stream_leaves_the_rest():
    a, b = (Feed(replace(SOURCE, source_id=name)) for name in ("a", "b"))
    a.stream = (sample(source=a.source, identity="a1"), RuntimeError("private detail"))
    b.stream = (sample(source=b.source, identity="b1"), "hang")

    class ReadOnly(Feed):
        subscribe = None
    plain = type("Plain", (), {name: getattr(Feed, name) for name in ("discover", "read", "health", "close")})()
    plain.source = replace(SOURCE, source_id="plain")

    async def go():
        collector, _, book = setup(a, b, plain)
        task = asyncio.create_task(collector.follow())
        await asyncio.sleep(0.05)
        assert not task.done() and collector.evidence(book, "goal", (Need("level", "b"),)).sufficient
        assert missing(collector, book, (Need("level", "a"),)) == {"level": "failed"}
        assert "private" not in repr(collector.shown) + repr(collector.health("a"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert a.closed == b.closed == 1
        b.stream = ()
        a.stream = ()
        await collector.follow()
        assert missing(collector, book, (Need("level", "b"),)) == {"level": "ended"}
        assert collector.health("plain").state == "unknown"
    asyncio.run(go())


def test_cancelling_a_refresh_stops_its_reads_and_closing_reaches_every_source():
    async def go():
        feeds = [Feed(replace(SOURCE, source_id=f"s{n}"), read="hang") for n in range(3)]

        async def broken():
            raise RuntimeError
        feeds[0].close = broken
        collector, _, _ = setup(*feeds)
        task = asyncio.create_task(collector.refresh())
        await asyncio.sleep(0.05)
        assert [f.active for f in feeds] == [1, 1, 1]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [f.active for f in feeds] == [0, 0, 0]
        await collector.close()
        assert [f.closed for f in feeds] == [0, 1, 1]
    asyncio.run(go())


# The controller's own export

@pytest.mark.parametrize("follow", [False, True])
def test_a_cached_reading_from_the_real_export_counts_once(monkeypatch, follow):
    """One acquisition in two messages is one sample. A new acquisition with the same value is another."""
    pytest.importorskip("fastapi")
    pytest.importorskip("zmq")
    uvicorn = pytest.importorskip("uvicorn")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "controller_components"))
    from ai_nn_controller.managers.AicManager import AicManager
    from ai_nn_controller.observations import SETTING, ObservationStore
    from ai_nn_controller.server import create_app
    from controlled_entity.NodeRunner import NodeRunner

    app = type("Reader", (), {"u_name": "Reader", "cell_ids": [3], "control_functions": {3: ["SET"]},
                              "read_measurements": {3: ["level", "acquired_at", "sample_id"]}})
    controller = type("Controller", (), {"observations": ObservationStore([app], 9), "shutdown": lambda self: None,
                                         "_run_controller_only": lambda self: None})()
    monkeypatch.setenv(SETTING, "9")
    monkeypatch.setattr(AicManager, "get_routers", classmethod(lambda cls: {}))
    api, requests = create_app(controller), set()

    @api.middleware("http")
    async def note(request, call_next):
        requests.add((request.method, request.url.path))
        return await call_next(request)

    def send(values):
        controller.observations.record(3, NodeRunner._build_measurement_payload(
            type("R", (), {"node_id": 3}), values))

    place = Resource("3", "node:3", "Reader")
    source = replace(SOURCE, metrics=(LEVEL,), resources=(place,))
    clock = Clock()
    clock.now = time.time()
    begin = datetime.fromtimestamp(clock.now - 10, timezone.utc)
    book = goal(time.time, created_at=begin, expires_at=begin + timedelta(hours=1))

    async def go(origin):
        def make(**options):
            return rest_sources([origin])(source, {"origin": origin, "fields": {"level": "level"}, "timeout": 5,
                                                   "interval": 0.1, **options})
        item = make(time="acquired_at", identity="sample_id")
        collector = Collector("synthetic", "lab", (item,))
        task = asyncio.create_task(collector.follow()) if follow else None

        async def settle():
            await (asyncio.sleep(0.35) if follow else collector.refresh())
        await settle()
        reading = {"level": 7, "acquired_at": time.time(), "sample_id": "s1"}
        send(reading)
        await settle()
        first = collector.evidence(book, "goal", NEED)
        send(reading)
        await settle()
        again = collector.evidence(book, "goal", NEED)
        assert first.sufficient and first.references == again.references
        assert collector.current(first.references[0]).measured_at == reading["acquired_at"]
        assert dict(collector.health("probe").outcomes)["accepted"] == 1
        assert dict(collector.health("probe").outcomes)["duplicate"] >= 1
        send({"level": 7, "acquired_at": time.time(), "sample_id": "s2"})
        await settle()
        newer = collector.evidence(book, "goal", NEED)
        assert newer.sufficient and newer.references != first.references
        send({"level": 7})
        await settle()
        assert missing(collector, book) == {"level": "no-identity"}
        plain = Collector("synthetic", "lab", (make(),))
        send({"level": 7})
        await plain.refresh()
        assert missing(plain, book) == {"level": "unqualified"}
        await collector.close()
        if task:
            await task

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(api, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.01)
        asyncio.run(go("http://127.0.0.1:%d" % listener.getsockname()[1]))
        server.should_exit = True
        thread.join(5)
    assert requests == {("GET", "/observations")}
