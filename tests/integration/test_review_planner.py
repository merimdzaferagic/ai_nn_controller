"""Replaceable policies choose the next review. Fixed rules and the H08 defaults stay."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import random

import pytest

from agentic_orchestrator.goal_lifecycle.goals import GoalBook, Proposal
from agentic_orchestrator.observation.collector import Collector, Need
from agentic_orchestrator.observation.evidence import Evidence, Ledger
from agentic_orchestrator.observation.metrics import Metric, MetricObservation, Resource, Source
from agentic_orchestrator.reasoning.planner import ReviewPlanner
from agentic_orchestrator.reasoning.policies import (Assessment, BudgetPolicy, Change, Policies, PriorityPolicy,
                                                     Registry, SufficiencyPolicy, TriggerPolicy, Watch)
from agentic_orchestrator.reasoning.scheduler import Scheduler, mock
from agentic_orchestrator.retrieval.memory import Namespace

START = 1_000_000.0
GAIN, TEMP = Metric("gain", "number", "dB", 0, 99), Metric("temp", "number", "C", 0, 99, max_age=60)
MODE = Metric("mode", "state", "none", states=("auto", "manual", "off"))
PLACES = {name: Resource(name, name) for name in ("x", "y", "z")}
SOURCE = Source("probe", "dummy", "synthetic", "lab", (GAIN, TEMP, MODE), tuple(PLACES.values()), trusted_time=True)
ONE, ALL = (Need("gain"),), (Need("gain"), Need("temp"), Need("mode"))


class Feed:
    """Declares the source. The tests hand over its samples directly."""

    source = SOURCE

    async def unused(self, *args):
        raise AssertionError("not needed")

    discover = read = health = close = unused


class Lab:
    """Goals on synthetic resources, a collector, and a planner under test."""

    def __init__(self, policies=None, goals=(("a", "x", 1),), budget=50, registry=None, **limits):
        self.now, self.count = START, 0
        self.book = GoalBook(self.utc, {"alice": ("operator", {("lab", name) for name in PLACES})})
        self.goals = {}
        for key, place, priority in goals:
            self.goals[key] = Proposal(key, "alice", "operator", "lab", place, "Review", (), priority, budget, 30,
                                       self.utc(), self.utc() + timedelta(hours=1), "v", "c", "l", "active")
            self.book.create("alice", self.goals[key], f"create-{key}")
        self.collector = Collector("synthetic", "lab", (Feed(),), self.clock)
        built = (registry or Registry()).build({"version": 1, **(policies or {})})
        self.planner = ReviewPlanner(self.book, self.collector, self.clock, built, **limits)

    def clock(self):
        return self.now

    def utc(self):
        return datetime.fromtimestamp(self.now, timezone.utc)

    def see(self, value, metric=GAIN, place="x"):
        self.count += 1
        record = MetricObservation(f"s{self.count}", "probe", "dummy", "synthetic", "lab", place, place, metric.key,
                                   metric.unit, value, self.now, self.now, self.now + metric.max_age)
        self.collector.accept("probe", record)
        return record

    def wait(self, seconds):
        self.now += seconds

    def revise(self, key="a", revision=1, **changes):
        self.goals[key] = replace(self.goals[key], **changes)
        self.book.update("alice", self.goals[key], revision, f"revise-{key}-{revision}")

    def step(self, reply="review"):
        """Take one review to its end. Returns the reason and trigger."""
        step = self.planner.next()
        if step.reason == "review":
            step = self.planner.settle(step.review, reply)
        return step.reason, step.trigger


def named(**roles):
    return {role: {"name": name, "options": options} for role, (name, options) in roles.items()}


# The same evidence under other policies

def follow(policies):
    lab, seen = Lab(policies), []
    lab.planner.track("a", ONE)
    for value in (10, 10.4, 11, 11.2, 10.7, 10.4, 11, 11):
        lab.see(value)
        seen.append(lab.step()[1])
        lab.wait(1)
    return seen


def test_a_policy_change_alone_changes_the_reviews():
    assert follow(None) == ["goal", None, "delta", None, None, None, "delta", None]  # rearmed at 10.4
    assert follow(named(trigger=("change", {"low": 0.1, "high": 0.2}))) == [
        "goal", "delta", None, None, None, None, None, None]
    assert follow(named(trigger=("change", {"metrics": {"gain": {"low": 0, "high": 5}}}))) == ["goal"] + [None] * 7
    assert follow(named(trigger=("period", {"every": 3}))) == [
        "goal", None, None, "period", None, None, "period", None]


@pytest.mark.parametrize("seed", range(40))
def test_the_defaults_decide_like_the_earlier_scheduler(seed):
    chance = random.Random(seed)
    lab = Lab(goals=(("a", "x", 3), ("b", "y", chance.choice((3, 5)))), budget=chance.randint(4, 30), reviews=1024)
    ledger = Ledger("synthetic", "lab", lab.clock, limit=1024)
    sensor = ledger.bind("probe", "measurement")
    old = Scheduler(lab.book, ledger, Namespace("o", "synthetic", "lab"), lab.clock, adapter=mock, tokens=1024)
    level = {"a": 50.0, "b": 50.0}
    seen, revision = set(), 1

    async def both():
        nonlocal revision
        for turn in range(60):
            if turn == 30:
                lab.revise("a", revision, objective="Again")
            # A requested time that is still open at a revision is the one intended difference.
            quiet = 18 <= turn <= 30
            observe = {key: lab.now + chance.random() if chance.random() < 0.1 and not quiet else None
                       for key in level}
            for key, place in (("a", "x"), ("b", "y")):
                level[key] += chance.choice((-1, -0.5, 0, 0, 0.3, 0.5, 1))
                record = lab.see(level[key], place=place)
                ledger.append(sensor, Evidence("synthetic", "lab", "probe", record.observation_id, place, "measurement",
                                               lab.now, lab.now + 5, "fixture", gain=level[key]))
                old.offer(key, record.observation_id, observe_at=observe[key])
                lab.planner.track(key, ONE, observe_at=observe[key])
            for _ in range(chance.randint(1, 3)):
                before = await old.step()
                step = lab.planner.next()
                goal, trigger = step.goal, step.trigger
                if step.review:
                    step = lab.planner.settle(step.review, "review")
                assert (step.reason, goal, trigger, step.intent) == (
                    before.reason, before.goal, before.trigger, before.intent), turn
                seen.add((step.reason, trigger))
            lab.wait(chance.choice((0.1, 0.2, 0.3, 1)))
    asyncio.run(both())
    assert {("proposed", "goal"), ("proposed", "delta")} <= seen


# Evidence

def test_missing_evidence_asks_for_observation_and_costs_nothing():
    lab = Lab()
    lab.planner.track("a", ALL)
    lab.see(10)
    step = lab.planner.next()
    assert (step.reason, step.goal, step.review) == ("observe", "a", None)
    assert step.missing == (("temp", "undeclared"), ("mode", "undeclared")) and lab.planner.remaining == 32
    lab.see(20, TEMP)
    lab.see("auto", MODE)
    review = lab.planner.next().review
    assert {(r.metric, r.value) for r in review.readings} == {("gain", 10), ("temp", 20), ("mode", "auto")}
    assert (review.goal, review.revision, review.trigger, review.missing) == ("a", 1, "goal", ())
    assert (review.environment_type, review.environment_id, review.started_at) == ("synthetic", "lab", START)


def test_one_metric_can_need_fresher_readings():
    lab = Lab(named(sufficiency=("every-need", {"max_age": {"temp": 2}})))
    lab.planner.track("a", (Need("gain"), Need("temp")))
    lab.see(20, TEMP)
    lab.wait(2)
    lab.see(10)
    assert lab.planner.next().missing == (("temp", "too-old"),)
    lab.see(21, TEMP)
    lab.wait(1.9)
    assert lab.planner.next().reason == "review"


def test_a_quorum_works_with_part_of_the_evidence_and_says_what_is_missing():
    lab = Lab(named(sufficiency=("at-least", {"count": 2, "required": ["gain"]})))
    lab.planner.track("a", ALL)
    lab.see(20, TEMP)
    lab.see("auto", MODE)
    assert lab.planner.next().reason == "observe"  # the required one is missing
    lab.wait(6)  # only temp lasts this long
    lab.see("auto", MODE)
    lab.wait(60)
    lab.see(10)
    assert lab.planner.next().reason == "observe"  # one of two
    lab.see(20, TEMP), lab.see("auto", MODE)
    lab.wait(6)
    lab.see(10)
    step = lab.planner.next()
    assert [r.metric for r in step.review.readings] == ["gain", "temp"]
    assert [metric for metric, _ in step.review.missing] == ["mode"] and step.missing == step.review.missing


def test_a_need_can_name_its_source():
    lab = Lab()
    lab.planner.track("a", (Need("gain", "probe"), Need("gain", "other")))
    lab.see(10)
    assert lab.planner.next().missing == (("gain", "undeclared"),)
    lab.planner.track("a", (Need("gain", "probe"),))
    assert lab.planner.next().reason == "review"


def test_new_needs_start_a_new_comparison():
    lab = Lab()
    lab.planner.track("a", ONE)
    lab.see(10)
    assert lab.step() == ("proposed", "goal")
    lab.wait(1)
    lab.planner.track("a", (Need("gain", "probe"),))
    assert lab.step() == ("proposed", "goal") and lab.step() == ("idle", None)


# Triggers

def test_any_metric_can_trigger_with_its_own_limits():
    lab = Lab(named(trigger=("change", {"metrics": {"temp": {"low": 1, "high": 10}}})))
    lab.planner.track("a", ALL)

    def show(gain, temp, mode):
        lab.wait(1)
        lab.see(gain), lab.see(temp, TEMP), lab.see(mode, MODE)
        return lab.step()[1]
    assert show(10, 20, "auto") == "goal"
    assert show(10, 29, "auto") is None
    assert show(10, 30, "auto") == "delta"
    assert show(10, 30, "auto") is None
    assert show(10, 30, "manual") == "delta"
    assert show(10, 30, "manual") is None
    assert show(10, 30, "auto") == "delta"  # every change of a state
    assert show(11, 30, "auto") == "delta"
    assert show(11, 21, "auto") is None  # temp rearms
    assert show(11, 30, "auto") == "delta"


def test_reviews_of_one_goal_keep_their_distance():
    lab = Lab(named(trigger=("change", {"debounce": 2})))
    lab.planner.track("a", ONE)
    lab.see(10)
    assert lab.step() == ("proposed", "goal")
    lab.wait(1.9)
    lab.see(12)
    assert lab.step() == ("debounce", None)
    lab.wait(0.1)
    assert lab.step() == ("proposed", "delta")


def test_the_earliest_observation_time_asks_once():
    lab = Lab()
    for at in (START + 9, START + 3, START + 5, None):
        lab.planner.track("a", ONE, observe_at=at)
    seen = []
    for _ in range(12):
        lab.see(10)
        seen.append(lab.step()[1])
        lab.wait(1)
    assert seen == ["goal", None, None, "deadline"] + [None] * 8


def test_a_requested_time_survives_a_revision():
    lab = Lab()
    lab.planner.track("a", ONE, observe_at=START + 2)
    lab.see(10)
    assert lab.step()[1] == "goal"
    lab.wait(1)
    lab.revise(objective="Again")
    lab.see(10)
    assert lab.step()[1] == "goal"
    lab.wait(1)
    lab.see(10)
    assert lab.step()[1] == "deadline" and lab.step()[1] is None


# Order and budget

def test_priority_decides_and_the_goal_id_breaks_a_tie():
    goals = (("c", "x", 5), ("b", "y", 9), ("a", "z", 5))

    def order(policies):
        lab, seen = Lab(policies, goals), []
        for key, _, _ in goals:
            lab.planner.track(key, ONE)
        for value in (10, 20):
            lab.wait(1)
            for place in PLACES:
                lab.see(value, place=place)
            for _ in goals:
                step = lab.planner.next()
                seen.append(step.goal)
                lab.planner.settle(step.review, "review")
                lab.wait(0.3)
        assert lab.planner.next().reason == "idle"
        return "".join(seen)
    assert order(None) == "bacbac"
    assert order(named(priority=("longest-waiting", {}))) == "abcabc"


def test_longest_waiting_puts_the_least_recent_review_first():
    lab = Lab(named(priority=("longest-waiting", {}), trigger=("period", {"every": 1})), (("a", "x", 1), ("b", "y", 1)))
    lab.planner.track("b", ONE)
    for turn, wanted in enumerate("babab"):
        lab.see(10), lab.see(10, place="y")
        step = lab.planner.next()
        assert step.goal == wanted, turn
        lab.planner.settle(step.review, "review")
        lab.planner.track("a", ONE)
        lab.wait(1)


def test_a_reserve_keeps_the_last_reviews_for_important_goals():
    lab = Lab(named(budget=("reserve", {"reviews": 1, "priority": 5}), trigger=("period", {"every": 1})),
              (("a", "x", 4), ("b", "y", 5)), reviews=3)
    lab.planner.track("a", ONE)
    seen = []
    for turn in range(5):
        lab.see(10), lab.see(10, place="y")
        seen.append(lab.step()[0])
        if turn == 2:
            lab.planner.track("b", ONE)
        lab.wait(1)
    assert seen == ["proposed", "proposed", "budget", "proposed", "budget"] and lab.planner.remaining == 0


def test_spending_survives_revisions_and_stops_at_the_goals_budget():
    lab = Lab(named(trigger=("period", {"every": 1})), budget=2)
    lab.planner.track("a", ONE)
    seen = []
    for turn in range(4):
        lab.see(10)
        seen.append(lab.step())
        if turn == 1:
            lab.revise(objective="Again")
        lab.wait(1)
    assert seen == [("proposed", "goal"), ("proposed", "period"), ("budget", "goal"), ("budget", "period")]


# One review at a time, checked again before a reply counts

@pytest.fixture
def opened():
    lab = Lab()
    lab.planner.track("a", ONE)
    lab.see(10)
    lab.review = lab.planner.next().review
    return lab


def test_one_review_is_open_at_a_time(opened):
    assert (opened.planner.next().reason, opened.planner.next().goal) == ("busy", "a")
    with pytest.raises(ValueError):
        opened.planner.settle(replace(opened.review), "review")
    step = opened.planner.settle(opened.review, "observe")
    assert (step.reason, step.intent, step.trigger) == ("proposed", "observe", "goal")
    with pytest.raises(ValueError):
        opened.planner.settle(opened.review, "review")
    assert opened.planner.next().reason == "idle"


class Word(str):
    pass


@pytest.mark.parametrize("reply", [Word("review"), None, "", "Review", "review ", "act", b"review", ["review"], True])
def test_only_two_replies_exist(opened, reply):
    step = opened.planner.settle(opened.review, reply)
    assert (step.reason, step.intent) == ("malformed", None) and opened.planner.next().reason == "idle"


@pytest.mark.parametrize("event,reason", [
    (lambda lab: lab.planner.cancel("a"), "cancelled"),
    (lambda lab: lab.book.cancel("alice", "a", 1, "stop"), "stale"),
    (lambda lab: lab.revise(objective="Other"), "stale"),
    (lambda lab: lab.wait(5), "stale"),  # the reading expires
    (lambda lab: lab.wait(3600), "stale"),
    (lambda lab: lab.collector.revoke("probe", "x"), "stale"),
    (lambda lab: lab.planner.track("a", (Need("gain"), Need("temp"))), "stale"),
    (lambda lab: lab.planner.track("a", (Need("gain", "probe"),)), "stale"),
    (lambda lab: (lab.wait(1), lab.see(10)), "superseded"),
    (lambda lab: lab.wait(-1), "unavailable")])
def test_a_reply_that_comes_too_late_is_refused(opened, event, reason):
    event(opened)
    step = opened.planner.settle(opened.review, "review")
    assert (step.reason, step.intent) == (reason, None)


def test_only_a_clear_no_keeps_a_reply_to_changed_readings(opened, monkeypatch):
    monkeypatch.setattr(type(opened.planner._slots["a"].watch), "changed", lambda *args: None)
    opened.wait(1)
    opened.see(10)
    assert opened.planner.settle(opened.review, "review").reason == "superseded"


def test_a_goal_that_changes_during_the_check_is_stale(monkeypatch):
    lab = Lab()
    lab.planner.track("a", ONE)
    lab.see(10)
    real = lab.collector.evidence

    def evidence(*args):
        found = real(*args)
        lab.revise(objective="Other")
        return found
    monkeypatch.setattr(lab.collector, "evidence", evidence)
    assert lab.planner.next().reason == "stale"


def test_a_tolerant_policy_accepts_a_reply_after_a_small_change():
    def reply(value, more=None, **options):
        lab = Lab(named(trigger=("change", {"tolerant": True, **options}),
                        sufficiency=("at-least", {"count": 1})))
        lab.planner.track("a", ALL)
        lab.see(10)
        review = lab.planner.next().review
        lab.wait(1)
        lab.see(value)
        if more:
            lab.see(more, MODE)
        return lab.planner.settle(review, "review").reason
    assert reply(10.5) == reply(9.5) == "proposed"
    assert reply(10.6) == reply(10, "auto") == reply(10.5, tolerant=False) == "superseded"


def test_cancelling_lasts_and_the_list_is_bounded():
    lab = Lab(goals=(("a", "x", 1), ("b", "y", 1)), capacity=1)
    assert lab.planner.track("a", ONE) == lab.planner.track("a", ONE) == "tracked"
    assert lab.planner.track("b", ONE) == "full"
    lab.see(10)
    lab.planner.cancel("a"), lab.planner.cancel("unknown")
    assert lab.planner.track("a", ONE) == "cancelled" and lab.planner.next().reason == "idle"


def test_only_the_preferred_active_goal_is_reviewed():
    lab = Lab(goals=(("a", "x", 1), ("b", "x", 2)))
    lab.planner.track("a", ONE)
    lab.see(10)
    assert lab.planner.next().reason == "stale"
    lab.planner.track("b", ONE)
    assert lab.planner.next().goal == "b"


def test_only_a_withdrawn_goal_is_forgotten():
    lab = Lab(goals=(("a", "x", 1), ("b", "y", 1)), capacity=1)
    lab.planner.track("a", ONE)
    lab.planner.release("a")  # still active
    assert lab.planner.track("b", ONE) == "full"
    lab.see(10)
    review = lab.planner.next().review
    lab.planner.release("a"), lab.planner.release("unknown")
    assert lab.planner.track("b", ONE) == "full"
    lab.book.cancel("alice", "a", 1, "stop")
    lab.planner.release("a")  # its review is still open
    assert lab.planner.settle(review, "review").reason == "stale"
    lab.planner.release("a")
    assert lab.planner.track("b", ONE) == "tracked"


def test_a_review_can_be_given_up(opened):
    for review, reason in ((replace(opened.review), "timeout"), (opened.review, "proposed")):
        with pytest.raises(ValueError):
            opened.planner.fail(review, reason)
    step = opened.planner.fail(opened.review, "timeout")
    assert (step.reason, step.goal, step.intent) == ("timeout", "a", None)
    assert opened.planner.next().reason == "idle" and opened.planner.remaining == 31
    assert opened.planner.track("a", None, observe_at=START) == "tracked"
    opened.wait(1)
    assert opened.step() == ("proposed", "deadline")
    with pytest.raises(ValueError):
        opened.planner.track("unknown", None)


# Policies cannot change the fixed rules

def test_no_policy_can_lift_a_fixed_limit():
    class Eager(Watch, TriggerPolicy, SufficiencyPolicy, PriorityPolicy, BudgetPolicy):
        debounce = 0.001

        def watch(self):
            return self

        def due(self, readings, since, now):
            return "again"

        def taken(self, readings):
            pass

        def changed(self, before, after):
            return False

        def assess(self, needs, readings, missing, now):
            return Assessment(True, readings, missing)

        def rank(self, candidate, now):
            return 0

        def allows(self, candidate, remaining):
            return True
    eager = Eager()
    lab = Lab(budget=2)
    lab.planner = ReviewPlanner(lab.book, lab.collector, lab.clock, Policies(eager, eager, eager, eager))
    lab.planner.track("a", ONE)
    assert lab.planner.next().reason == "observe"  # nothing was seen, whatever the policy says
    lab.see(10)
    review = lab.planner.next().review
    lab.revise(objective="Other")
    assert lab.planner.settle(review, "review").reason == "stale"
    seen = []
    for _ in range(3):
        lab.wait(1)
        seen.append(lab.step()[0])
    assert seen == ["proposed", "budget", "budget"]
    lab.wait(5)
    assert lab.planner.next().reason == "observe"  # the reading has expired
    lab.see(10)
    lab.book.cancel("alice", "a", 2, "stop")
    assert lab.planner.next().reason == "stale"
    session = ReviewPlanner(Lab().book, lab.collector, lab.clock, Policies(eager, eager, eager, eager), reviews=1)
    session.track("a", ONE)
    lab.wait(1)
    lab.see(10)
    session.settle(session.next().review, "review")
    lab.wait(1)
    assert session.next().reason == "budget"


INVENTED = MetricObservation("s1", "probe", "dummy", "synthetic", "lab", "x", "x", "gain", "dB", 1, START, START,
                             START + 5)


@pytest.mark.parametrize("role,method,answer", [
    ("sufficiency", "assess", None), ("sufficiency", "assess", Assessment(1, ())),
    ("sufficiency", "assess", Assessment(True, (INVENTED,))), ("sufficiency", "assess", Assessment(True, [], ())),
    ("sufficiency", "assess", Assessment(True, (), [])), ("sufficiency", "assess", ZeroDivisionError()),
    ("trigger", "due", 5), ("trigger", "due", "not a name"), ("trigger", "due", ZeroDivisionError()),
    ("priority", "rank", None), ("priority", "rank", float("nan")), ("priority", "rank", ZeroDivisionError()),
    ("budget", "allows", ZeroDivisionError())])
def test_a_faulty_policy_stops_reviews(monkeypatch, role, method, answer):
    lab = Lab()
    lab.planner.track("a", ONE)
    lab.see(10)
    assert lab.step()[0] == "proposed"
    lab.wait(1)
    lab.see(20)
    policy = getattr(lab.planner._policies, role)
    target = type(policy.watch()) if method == "due" else type(policy)

    def fail(self, *args):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(target, method, fail)
    assert lab.step() == ("unavailable", None)


def test_a_budget_policy_must_answer_true(monkeypatch):
    lab = Lab()
    lab.planner.track("a", ONE)
    lab.see(10)
    monkeypatch.setattr(type(lab.planner._policies.budget), "allows", lambda *args: "yes")
    assert lab.step()[0] == "budget"


# Configuration

def test_trusted_code_can_add_a_policy_by_name():
    class Loudest(PriorityPolicy):
        def __init__(self, *, sign=1):
            self.sign = sign

        def rank(self, candidate, now):
            return self.sign * candidate.priority
    registry = Registry()
    registry.register("priority", "lowest", Loudest)
    assert registry.names("priority") == ("highest-priority", "longest-waiting", "lowest")
    assert "lowest" not in Registry().names("priority")
    lab = Lab(named(priority=("lowest", {})), (("a", "x", 9), ("b", "y", 1)), registry=registry)
    for key in "ab":
        lab.planner.track(key, ONE)
    lab.see(10), lab.see(10, place="y")
    assert lab.planner.next().goal == "b"
    for role, name, policy in (("priority", "lowest", Loudest), ("other", "x", Loudest), ("budget", "x", Loudest),
                               ("priority", "a b", Loudest), ("priority", "x", Loudest()), ("priority", "x", print)):
        with pytest.raises(ValueError):
            registry.register(role, name, policy)


@pytest.mark.parametrize("document", [
    {}, {"version": 2}, {"version": True}, {"version": 1, "other": {}}, {"version": 1, "trigger": "change"},
    {"version": 1, "trigger": {}}, {"version": 1, "trigger": {"name": "change", "class": "x"}},
    {"version": 1, "trigger": {"name": "os.system"}}, {"version": 1, "trigger": {"name": "reserve"}},
    {"version": 1, "trigger": {"name": ["change"]}}, {"version": 1, "trigger": {"name": "change", "options": []}},
    *({"version": 1, **named(**{role: (name, options)})} for role, name, options in [
        ("trigger", "change", {"other": 1}), ("trigger", "change", {"low": 1, "high": 1}),
        ("trigger", "change", {"low": -1}), ("trigger", "change", {"high": "1"}), ("trigger", "change", {"debounce": 0}),
        ("trigger", "change", {"debounce": 6}), ("trigger", "change", {"tolerant": 1}),
        ("trigger", "change", {"metrics": {"gain": {"low": 1}}}), ("trigger", "change", {"metrics": {"a b": {}}}),
        ("trigger", "change", {"metrics": ["gain"]}), ("trigger", "change", {"high": float("inf")}),
        ("trigger", "change", {"high": True}), ("sufficiency", "every-need", {"max_age": {"a b": 1}}), ("trigger", "change", {"metrics": {"gain": 1}}),
        ("trigger", "period", {}), ("trigger", "period", {"every": 0}), ("trigger", "period", {"every": 3601}),
        ("sufficiency", "every-need", {"max_age": {"gain": -1}}), ("sufficiency", "every-need", {"max_age": 5}),
        ("sufficiency", "every-need", {"max_age": {f"m{n}": 1 for n in range(33)}}),
        ("sufficiency", "at-least", {}), ("sufficiency", "at-least", {"count": 0}),
        ("sufficiency", "at-least", {"count": True}), ("sufficiency", "at-least", {"count": 1, "required": "gain"}),
        ("sufficiency", "at-least", {"count": 1, "required": ["a b"]}), ("priority", "highest-priority", {"x": 1}),
        ("budget", "reserve", {"reviews": 0, "priority": 1}), ("budget", "reserve", {"reviews": 1, "priority": 101}),
        ("budget", "reserve", {"reviews": 1})])])
def test_a_wrong_configuration_is_refused(document):
    with pytest.raises(ValueError):
        Registry().build(document)


def test_the_planner_checks_its_own_arguments():
    lab = Lab()
    parts = Registry().build()
    for kwargs in ({"capacity": 0}, {"reviews": 0}, {"reviews": 1025}, {"policies": object()}):
        with pytest.raises(ValueError):
            ReviewPlanner(lab.book, lab.collector, lab.clock, **kwargs)
    with pytest.raises(ValueError):
        replace(parts, trigger=parts.budget)
    odd = Change()
    odd.debounce = 0
    with pytest.raises(ValueError):
        replace(parts, trigger=odd)
    for args, kwargs in ((("a b", ONE), {}), (("a", ()), {}), (("a", [Need("gain")]), {}),
                         (("a", ONE), {"observe_at": -1}), (("a", ONE), {"observe_at": "now"})):
        with pytest.raises(ValueError):
            lab.planner.track(*args, **kwargs)
