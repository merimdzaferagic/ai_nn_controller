"""Matched offline comparison of simple rules and the shadow scheduler.

Synthetic, unitless and caller-driven. Advice is scored against a sealed reference.
Only the separate toy path changes anything, and only an in-memory score.
"""

import asyncio
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from functools import cached_property, partial
import hashlib
import json
import math
from random import Random
import statistics
import sys
import time
import tracemalloc
from typing import Callable, Protocol

from dummy_lifecycle import Lifecycle
from dummy_reconciliation import Observation, Request
from shadow_admission import Assessment, Intent

from .evidence import MAX_AGE, Evidence, Ledger, _number
from .goals import GoalBook, Proposal
from .memory import Namespace
from .scheduler import Scheduler, configure

VERSION = "matched-v1"
SENSOR, RESOURCE, GOAL, SITE = "sensor-a", "node:3", "goal", "toy"
OPPORTUNITIES, SPACING, START = 8, 16, 100
NOMINAL, PATIENCE = 2, 3  # ticks for a second reading: expected, longest wait
EXTRA_COST = 0.1  # demand units, used only to choose the shared rule
TOLERANCE = 0.01


class Mismatch(ValueError):
    """The arms would not face the same episode."""


class Leak(RuntimeError):
    """The reference was read before every choice was fixed."""


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


# Exogenous events

@dataclass(frozen=True, slots=True)
class Scenario:
    noise: float
    window: tuple[int, int]
    faulty: bool = False


SCENARIOS = {
    "clean": Scenario(0.8, (8, 12)),
    "tight": Scenario(0.8, (3, 5)),
    "noisy": Scenario(1.6, (8, 12)),
    "faulty": Scenario(0.8, (8, 12), faulty=True),
}


@dataclass(frozen=True, slots=True)
class Reading:
    source: str
    resource: str
    observed: int
    arrives: int
    value: float | None

    def valid(self, now):
        """The same checks for every arm that makes any."""
        return (self.source == SENSOR and self.resource == RESOURCE and _number(self.value)
                and 0 <= now - self.observed < MAX_AGE)


@dataclass(frozen=True, slots=True)
class Extra:
    delay: int
    value: float


@dataclass(frozen=True, slots=True)
class Event:
    """Everything outside a policy's control, fixed before any arm runs."""

    at: int
    deadline: int
    demand: int
    first: Reading | None
    extra: Extra | None
    interrupted: bool
    check: float  # the toy owner's own reading, never shown to a policy
    request_lost: bool
    receipt_lost: bool
    observer_up: bool


@dataclass(frozen=True)
class Trace:
    episode: str
    scenario: str
    events: tuple[Event, ...]

    @cached_property
    def digest(self):
        return _digest(asdict(self))


class Oracle:
    """Reference answers. Reading them before open() is an error."""

    def __init__(self, needs):
        self._needs, self._opened = tuple(needs), False

    def open(self):
        self._opened = True
        return self.needs

    @property
    def needs(self):
        if not self._opened:
            raise Leak("reference is sealed until all choices are fixed")
        return self._needs


def make(scenario, episode) -> tuple[Trace, Oracle]:
    """Key every draw by its own identity, so no draw can shift another."""
    plan = SCENARIOS[scenario]

    def uniform(event, name):
        key = json.dumps([VERSION, scenario, episode, event, name]).encode()
        return (int.from_bytes(hashlib.sha256(key).digest()[:8], "big") + 0.5) / 2**64

    def normal(event, name):
        return statistics.NormalDist().inv_cdf(uniform(event, name))

    def whole(event, name, low, high):
        return low + int(uniform(event, name) * (high - low + 1))

    def chance(event, name, rate):
        return plan.faulty and uniform(event, name) < rate

    events, needs = [], []
    state = normal("start", "state")
    for i in range(OPPORTUNITIES):
        at = START + i * SPACING
        previous, state = state, 0.8 * state + 0.6 * normal(i, "state")
        level, before = state - 0.3, previous - 0.3
        arrives = at + whole(i, "delay", 0, 1)

        def seen(value, name, noise=plan.noise):
            return round(value + noise * normal(i, name), 6)

        first = Reading(SENSOR, RESOURCE, arrives, arrives, seen(level, "first"))
        fault = uniform(i, "fault") if plan.faulty else 1
        if fault < 0.10:
            first = replace(first, observed=at - SPACING, value=seen(before, "first"))
        elif fault < 0.16:
            first = replace(first, source="sensor-b", value=seen(0, "other", 1))
        elif fault < 0.20:
            first = replace(first, value=None)
        elif fault < 0.25:
            first = None
        extra = Extra(whole(i, "extra-delay", 1, 3), seen(level, "extra"))
        events.append(Event(
            at=at, deadline=at + whole(i, "window", *plan.window), demand=whole(i, "demand", 1, 3),
            first=first, extra=None if chance(i, "extra-missing", 0.10) else extra,
            interrupted=chance(i, "interrupted", 0.05), check=seen(level, "check", 0.5),
            request_lost=chance(i, "request-lost", 0.05),
            receipt_lost=chance(i, "receipt-lost", 0.15),
            observer_up=not chance(i, "observer-down", 0.10)))
        needs.append(level > 0)
    return Trace(episode, scenario, tuple(events)), Oracle(needs)


# Policies

@dataclass(frozen=True, slots=True)
class Budget:
    """Per episode and equal for every arm. One raise per opportunity."""

    extras: int = 4
    calls: int = 12


BUDGET = Budget()


@dataclass(frozen=True, slots=True)
class Rule:
    """The one judgement shared by the conventional and scheduler arms."""

    threshold: float
    band: float

    def judge(self, value, can_ask):
        if can_ask and abs(value - self.threshold) <= self.band:
            return "more"
        return "raise" if value > self.threshold else "hold"


@dataclass(frozen=True, slots=True)
class View:
    """All that a policy may see."""

    at: int
    now: int
    deadline: int
    demand: int
    readings: tuple[Reading, ...]
    can_ask: bool


@dataclass(frozen=True, slots=True)
class Answer:
    action: str
    now: int
    reason: str = ""


class Policy(Protocol):
    async def advise(self, view: View) -> Answer: ...


@dataclass(frozen=True, slots=True)
class Setup:
    budget: Budget
    ticks: int
    rule: Rule


@dataclass(frozen=True, slots=True)
class Variant:
    name: str
    start: Callable[[Setup], Policy]
    budget: Budget = BUDGET
    ticks: int = 0  # assumed planner time per call, not a measurement
    rule: Rule = Rule(0, 0)


class Hold:
    def __init__(self, setup):
        pass

    async def advise(self, view):
        return Answer("hold", view.now)


class Conventional:
    """A few lines of ordinary code with no orchestrator."""

    def __init__(self, setup, *, band=None, checked=True):
        self._rule = setup.rule if band is None else replace(setup.rule, band=band)
        self._checked = checked

    async def advise(self, view):
        good = all(r.valid(view.now) if self._checked else _number(r.value) for r in view.readings)
        if not view.readings or not good:
            return Answer("abstain", view.now, "evidence")
        value = statistics.fmean(r.value for r in view.readings)
        return Answer(self._rule.judge(value, view.can_ask), view.now)


def utc(tick):
    return datetime.fromtimestamp(tick, timezone.utc)


class Shadow:
    """One scheduler session per episode, through the existing interfaces only."""

    def __init__(self, setup, *, mode=None, split=False, on_change=False):
        self._setup, self._split, self._on_change = setup, split, on_change
        self._now, self._at, self._can_ask, self._undecided = START, None, False, False
        self._refs: dict[Reading, str] = {}
        goals = GoalBook(lambda: utc(self._now), {"alice": ("operator", {(SITE, RESOURCE)})})
        goals.create("alice", Proposal(
            GOAL, "alice", "operator", SITE, RESOURCE, "Meet the toy demand", ("Hold",), 1,
            setup.budget.calls, MAX_AGE, utc(START), utc(START + 1000), "p1", "trace", "line",
            "active"), "create")
        self._ledger = Ledger("synthetic", SITE, self._clock)
        self._sensor = self._ledger.bind(SENSOR, "measurement")
        if mode is None:
            self._scheduler = Scheduler(goals, None, None, self._clock, adapter=self._plan)
        else:
            self._scheduler = configure({"AGENTIC_SHADOW": mode}, goals, None, self._clock)
        self._scheduler.bind(self._ledger, Namespace("observer", "synthetic", SITE))

    def _clock(self):
        return self._now

    async def _plan(self, request):
        self._now += self._setup.ticks
        word = self._setup.rule.judge(request.measurement.gain, self._can_ask)
        self._undecided = word == "more"
        # The scheduler accepts only these two words.
        return "review" if word == "raise" else "observe"

    def _record(self, readings):
        """Keep each reading, then their mean with its lineage."""
        for r in readings:
            if r not in self._refs:
                self._refs[r] = self._append(r.source, r.resource, r.observed,
                                             r.observed + MAX_AGE, r.value)
        refs = tuple(self._refs[r] for r in readings)
        if len(refs) == 1:
            return refs[0]
        return self._append(SENSOR, RESOURCE, readings[-1].observed,
                            min(r.observed for r in readings) + MAX_AGE,
                            statistics.fmean(r.value for r in readings),
                            transformation="mean", source_ids=refs)

    def _append(self, source, resource, observed, until, value, **lineage):
        ref = f"s-{len(self._ledger.records)}"
        self._ledger.append(self._sensor, Evidence(
            "synthetic", SITE, source, ref, resource, "measurement", observed, until,
            "fixture", value, **lineage))
        return ref

    async def advise(self, view):
        self._now, self._can_ask, self._undecided = view.now, view.can_ask, False
        wake = not self._on_change or view.at == self._at  # a requested reading is always due
        self._at = view.at
        if not view.readings:
            return Answer("abstain", self._now, "evidence")
        try:
            ref = self._record(view.readings)
        except ValueError:
            return Answer("abstain", self._now, "evidence")
        status = self._scheduler.offer(GOAL, ref, observe_at=self._now if wake else None)
        if status not in ("queued", "coalesced"):
            return Answer("abstain", self._now, status)
        decision = await self._scheduler.step()
        if decision.reason != "proposed":
            return Answer("abstain", self._now, decision.reason)
        if decision.intent == "review":
            return Answer("raise", self._now, "proposed")
        ask = view.can_ask and (self._undecided or not self._split)
        return Answer("more" if ask else "hold", self._now, "proposed")


# Split and frozen settings

@dataclass(frozen=True)
class Manifest:
    version: str
    calibration: tuple[str, ...]
    held_out: tuple[str, ...]
    rule: Rule
    budget: Budget

    def validate(self):
        ids = self.calibration + self.held_out
        if len(set(ids)) != len(ids):
            raise Mismatch("split overlap or repeated episode")

    @property
    def digest(self):
        return _digest([asdict(self), {k: asdict(v) for k, v in SCENARIOS.items()},
                        [OPPORTUNITIES, SPACING, START, NOMINAL, PATIENCE, EXTRA_COST, TOLERANCE]])


MANIFEST = Manifest(VERSION, tuple(f"cal-{i}" for i in range(100)),
                    tuple(f"held-{i}" for i in range(200)), Rule(0.0, 0.4), BUDGET)
MANIFEST_SHA = "639cba9200e7617e2ad1bf83d46e890bf63dd955a848706330750e86888ac68d"

VARIANTS = {name: Variant(name, start, rule=MANIFEST.rule) for name, start in {
    "hold": Hold,
    "threshold-raw": partial(Conventional, band=-1, checked=False),
    "threshold": partial(Conventional, band=-1),
    "poll": partial(Conventional, band=math.inf),
    "band": Conventional,
    "mock": partial(Shadow, mode="mock"),
    "deterministic": partial(Shadow, mode="deterministic"),
    "shadow": Shadow,
    "shadow-split": partial(Shadow, split=True),
    "event": partial(Shadow, split=True, on_change=True),
}.items()}


def pick(*names):
    return {name: VARIANTS[name] for name in names}


# Running and scoring

@dataclass(frozen=True, slots=True)
class Choice:
    action: str
    now: int
    reason: str
    age: int  # oldest reading, in ticks
    extras: int
    calls: int
    usable: bool  # false if a raise relied on a reading that fails the common checks


async def decide(variant, trace, budget, timer=None) -> tuple[Choice, ...]:
    """Drive one policy over one trace. It never receives the reference."""
    policy = variant.start(Setup(budget, variant.ticks, variant.rule))
    made, extras, calls = [], 0, 0
    for event in trace.events:
        readings = () if event.first is None else (event.first,)
        now = event.first.arrives if event.first else event.at + PATIENCE
        used, spent = 0, 0
        while True:
            if calls == budget.calls:
                answer = Answer("budget", now)
                break
            calls, spent = calls + 1, spent + 1
            if event.interrupted:
                answer = Answer("unavailable", now)
                break
            can_ask = (not used and extras < budget.extras and calls < budget.calls
                       and now + NOMINAL < event.deadline)
            view = View(event.at, now, event.deadline, event.demand, readings, can_ask)
            begin = time.perf_counter_ns()
            answer = await policy.advise(view)
            if timer is not None:
                timer.append(time.perf_counter_ns() - begin)
            if type(answer.now) is not int or answer.now < now:
                raise Mismatch("policy moved the clock back")
            now = answer.now
            if answer.action != "more":
                break
            if not can_ask:
                answer = Answer("refused", now, "no second reading allowed")
                break
            extras, used = extras + 1, 1
            if event.extra is None:
                now += PATIENCE
            else:
                now += event.extra.delay
                readings += (Reading(SENSOR, RESOURCE, now, now, event.extra.value),)
        age = max((now - r.observed for r in readings), default=0)
        usable = answer.action != "raise" or all(r.valid(now) for r in readings)
        made.append(Choice(answer.action, now, answer.reason, age, used, spent, usable))
    return tuple(made)


def served(event, needed, choice):
    """Demand accrues evenly and is served while the setting is right."""
    window = event.deadline - event.at
    held = min(choice.now - event.at, window) if choice.action == "raise" else window
    return event.demand * ((window - held) if needed else held) / window


@dataclass(frozen=True, slots=True)
class Score:
    opportunities: int
    offered: int
    served: float
    needed: int
    raises: int
    beneficial: int
    harmful: int
    late: int
    missed: int
    unsafe: int
    extras: int
    calls: int
    outcomes: dict = field(default_factory=dict)
    reasons: dict = field(default_factory=dict)


def score(events, needs, made) -> Score:
    if not len(events) == len(needs) == len(made):
        raise Mismatch("every opportunity needs one choice")
    timely = [c.action == "raise" and c.now < e.deadline for e, c in zip(events, made)]
    good = sum(t and n for t, n in zip(timely, needs))
    return Score(
        opportunities=len(events), offered=sum(e.demand for e in events),
        served=math.fsum(map(served, events, needs, made)), needed=sum(needs),
        raises=sum(timely), beneficial=good, harmful=sum(timely) - good,
        late=sum(c.action == "raise" for c in made) - sum(timely), missed=sum(needs) - good,
        unsafe=sum(not c.usable for c in made), extras=sum(c.extras for c in made),
        calls=sum(c.calls for c in made), outcomes=dict(Counter(c.action for c in made)),
        reasons=dict(Counter(c.reason for c in made if c.action == "abstain")))


@dataclass(frozen=True, slots=True)
class Row:
    scenario: str
    episode: str
    arm: str
    trace: str
    choices: tuple[Choice, ...]
    score: Score


async def compare(scenario, episodes, arms, *, source=make, budget=BUDGET) -> list[Row]:
    """Regenerate the trace for each arm and refuse any difference."""
    if any(v.budget != budget for v in arms.values()):
        raise Mismatch("budget differs between arms")
    rows = []
    for episode in episodes:
        supplied = {name: source(scenario, episode) for name in arms}
        if len({trace.digest for trace, _ in supplied.values()}) != 1:
            raise Mismatch(f"trace differs between arms in {episode}")
        made = {n: await decide(v, supplied[n][0], budget) for n, v in arms.items()}
        # Only now, with every arm's choices fixed, may the reference be read.
        needs = {oracle.open() for _, oracle in supplied.values()}
        if len(needs) != 1:
            raise Mismatch(f"reference differs between arms in {episode}")
        truth, = needs
        for name, choices in made.items():
            trace = supplied[name][0]
            rows.append(Row(scenario, episode, name, trace.digest, choices,
                            score(trace.events, truth, choices)))
    return rows


# Toy guarded path. The owner approves and checks. A policy only proposes.

@dataclass(frozen=True, slots=True)
class Effect:
    state: str
    now: int = 0
    receipt: bool = False
    refused: bool = False
    applied: bool = False  # confirmed by the observer while it still mattered
    recovered_after: int | None = None


_OPEN = ("unknown", "delivered", "partial")


def guarded(trace, made) -> tuple[Effect, ...]:
    """Fresh fixture and approval per raise, one shared journal per episode."""
    life = Lifecycle("guarded", now=trace.events[0].at)
    intent = Intent(1, GOAL, "synthetic", RESOURCE, "raise-score", "p1")
    effects, pending = [], None

    def observe(key, request, now):
        life.advance(now)
        reader = life.reader(key)
        reader.observe(Observation(request, "meter", now, life.score(key)), now=now)
        return reader.outcome.state

    for i, (event, choice) in enumerate(zip(trace.events, made, strict=True)):
        if pending is not None and event.observer_up:
            j, key, request = pending
            state = observe(key, request, event.at)
            if state not in _OPEN:
                effects[j] = replace(effects[j], state=state,
                                     recovered_after=event.at - effects[j].now)
                pending = None
        if choice.action != "raise" or choice.now >= event.deadline:
            effects.append(Effect("none"))
            continue
        now, key = choice.now, f"r-{i}"
        life.advance(now)
        life.queue(Request(intent, f"c-{i}", key, "planner", "client", "app", "meter"))
        life.approve(key, expires_at=event.deadline)
        checks = Assessment(1, intent, "validated-app", True, event.deadline, "dummy:3", now, 8,
                            "hold", valid=True, safe=event.check > 0, conflict=False)
        attempt = life.submit(key, checks, drop=event.request_lost)
        if attempt.status == "held":
            life.cancel(key)  # an old proposal must not run later
            effects.append(Effect("held", now))
            continue
        if attempt.status == "no-delivery":
            effects.append(Effect("no-delivery", now, refused=True))
            continue
        reader = life.reader(key)
        request = life.inspect(key).request
        receipt = not event.receipt_lost and reader.receive(attempt.receipt)
        if event.observer_up:
            observe(key, request, now + 1)
        state = reader.outcome.state
        if state in _OPEN:
            pending = i, key, request
        effects.append(Effect(state, now, receipt, applied=state == "verified"))
    return tuple(effects)


def toy(events, needs, effects):
    """An effect with no timely independent reading earns nothing."""
    total = Counter(proposed=0, verified=0, harmful=0, refused=0, near_misses=0, held=0, lost=0,
                    unresolved=0, recovered=0)
    credit = []
    for event, needed, e in zip(events, needs, effects, strict=True):
        unconfirmed = e.state in _OPEN or e.recovered_after is not None
        total.update(proposed=e.state != "none", verified=e.applied, refused=e.refused,
                     harmful=e.applied and not needed, near_misses=e.refused and not needed,
                     held=e.state == "held", recovered=e.recovered_after is not None,
                     lost=e.state == "no-delivery" and not e.refused and not unconfirmed,
                     unresolved=e.state in _OPEN)
        shown = Choice("raise" if e.applied else "hold", e.now, "", 0, 0, 0, True)
        credit.append(0 if unconfirmed else served(event, needed, shown))
    return dict(total, served=math.fsum(credit))


# Statistics

def interval(values, level=0.95, resamples=4000):
    """Percentile bootstrap over independent episodes."""
    values, size = list(values), len(values)
    pick_ = Random(18).choices
    means = sorted(math.fsum(pick_(values, k=size)) / size for _ in range(resamples))
    tail = (1 - level) / 2
    return (math.fsum(values) / size, means[int(tail * resamples)],
            means[min(resamples - 1, math.ceil((1 - tail) * resamples) - 1)])


def verdict(low, high):
    if low > 0:
        return "added value"
    if high < 0:
        return "worse"
    if -TOLERANCE <= low and high <= TOLERANCE:
        return "practically equal"
    return "no demonstrated difference"


def recommend(verdicts):
    if "added value" in verdicts and "worse" not in verdicts:
        return "adopt the scheduler in place of the rule"
    return "keep the conventional rule; the scheduler stays an optional shadow example"


def calibrate(manifest=MANIFEST):
    """Tune the conventional arm only. Everyone else inherits its rule."""
    async def objective(rule, traces):
        arm = replace(VARIANTS["band"], rule=rule)
        total = []
        for trace, needs in traces:
            made = await decide(arm, trace, BUDGET)
            total += map(served, trace.events, needs, made)
            total.append(-EXTRA_COST * sum(c.extras for c in made))
        return math.fsum(total)

    traces = [(t, o.open()) for s in SCENARIOS for t, o in
              (make(s, e) for e in manifest.calibration)]
    grid = [Rule(t / 10, b / 10) for t in range(-5, 11) for b in range(1, 16)]

    async def search():
        return max([(await objective(r, traces), -r.threshold, -r.band) for r in grid])
    best = asyncio.run(search())
    return Rule(-best[1] + 0.0, -best[2])


def _fractions(rows, arm):
    return [r.score.served / r.score.offered for r in rows if r.arm == arm]


def _paired(rows, arm, reference, level, resamples):
    a, b = _fractions(rows, arm), _fractions(rows, reference)
    mean, low, high = interval([x - y for x, y in zip(a, b, strict=True)], level, resamples)
    return {"difference": mean, "low": low, "high": high}


def _summary(rows, arm, resamples):
    scores = [r.score for r in rows if r.arm == arm]
    chosen = [c for r in rows if r.arm == arm for c in r.choices]
    result = {name: math.fsum(getattr(s, name) for s in scores) if name == "served"
              else sum(getattr(s, name) for s in scores)
              for name in Score.__slots__ if name not in ("outcomes", "reasons")}
    for name in ("outcomes", "reasons"):
        result[name] = dict(sorted(sum((Counter(getattr(s, name)) for s in scores),
                                       Counter()).items()))
    raises = [c for c in chosen if c.action == "raise"]
    result["mean_age_when_raising"] = statistics.fmean(c.age for c in raises) if raises else None
    mean, low, high = interval(_fractions(rows, arm), resamples=resamples)
    return result | {"served_fraction": [mean, low, high]}


def _headroom(traces, fractions, resamples):
    """Perfect advice after a delay. A reference only, since it reads the answers."""
    result = {}
    for ticks in (0, 1, 2, 4):
        gaps = []
        for (trace, needs), fraction in zip(traces, fractions, strict=True):
            starts = [e.first.arrives if e.first else e.at + PATIENCE for e in trace.events]
            made = [Choice("raise" if n else "hold", s + ticks, "", 0, 0, 0, True)
                    for n, s in zip(needs, starts)]
            best = score(trace.events, needs, made)
            gaps.append(best.served / best.offered - fraction)
        result[f"{ticks}-ticks"] = interval(gaps, resamples=resamples)
    return result


async def _matched_coverage(scenario, episodes, shadow):
    """Shift the conventional threshold until it raises about as often as shadow."""
    band = VARIANTS["band"]
    sweep = {f"{t / 20}": replace(band, rule=replace(band.rule, threshold=t / 20))
             for t in range(-20, 41)}
    rows = await compare(scenario, episodes, sweep)
    counts = {n: [sum(getattr(r.score, k) for r in rows if r.arm == n)
                  for k in ("raises", "harmful")] for n in sweep}
    nearest = min(counts, key=lambda n: (abs(counts[n][0] - shadow["raises"]), float(n)))
    return {"threshold": float(nearest), "band_raises": counts[nearest][0],
            "band_harmful": counts[nearest][1], "shadow_raises": shadow["raises"],
            "shadow_harmful": shadow["harmful"]}


def _toy_path(traces, rows, resamples):
    result, fractions = {}, {}
    for arm in ("hold", "band", "shadow", "shadow-split"):
        made = [r.choices for r in rows if r.arm == arm]
        totals = [toy(t.events, n, guarded(t, c)) for (t, n), c in zip(traces, made, strict=True)]
        result[arm] = {k: math.fsum(t[k] for t in totals) if k == "served"
                       else sum(t[k] for t in totals) for k in totals[0]}
        fractions[arm] = [total["served"] / sum(e.demand for e in t.events)
                          for total, (t, _) in zip(totals, traces)]
    for arm in ("shadow", "shadow-split"):
        gaps = [x - y for x, y in zip(fractions[arm], fractions["band"])]
        result[arm]["minus_band"] = interval(gaps, resamples=resamples)
    return result


async def _scenario(scenario, episodes, resamples):
    rows = await compare(scenario, episodes, VARIANTS)
    traces = [(t, o.open()) for t, o in (make(scenario, e) for e in episodes)]
    arms = {name: _summary(rows, name, resamples) for name in VARIANTS}
    primary = _paired(rows, "shadow", "band", 1 - 0.05 / len(SCENARIOS), resamples)
    primary["verdict"] = verdict(primary["low"], primary["high"])
    pairs = (("threshold", "threshold-raw"), ("poll", "threshold"), ("band", "threshold"),
             ("shadow-split", "band"), ("event", "band"), ("mock", "threshold"), ("band", "hold"))
    slow = {f"{t}-ticks": replace(VARIANTS["shadow-split"], ticks=t) for t in (0, 1, 2)}
    delayed = await compare(scenario, episodes, pick("band") | slow)
    return rows, {
        "traces": _digest([t.digest for t, _ in traces]), "arms": arms, "primary": primary,
        "secondary": {f"{a} - {b}": _paired(rows, a, b, 0.95, resamples) for a, b in pairs},
        "delay": {name: _paired(delayed, name, "band", 0.95, resamples) for name in slow},
        "headroom": _headroom(traces, _fractions(rows, "band"), resamples),
        "matched_coverage": await _matched_coverage(scenario, episodes, arms["shadow"]),
        "guarded": _toy_path(traces, rows, resamples)}


def evaluate(episodes=None, resamples=4000, keep=None):
    """Run the frozen design. A shortened run uses calibration episodes only."""
    from .research_faults import CASES

    MANIFEST.validate()
    if MANIFEST.digest != MANIFEST_SHA:
        raise Mismatch("the frozen design changed")
    ids = MANIFEST.held_out if episodes is None else MANIFEST.calibration[:episodes]

    async def everything():
        parts = {}
        for name in SCENARIOS:
            rows, parts[name] = await _scenario(name, ids, resamples)
            if keep is not None:
                keep.extend(rows)
        return parts, [asdict(await case.check()) for case in CASES]

    parts, faults = asyncio.run(everything())
    report = {"result": "held-out" if episodes is None else "smoke only",
              "manifest": MANIFEST.digest, "rule": asdict(MANIFEST.rule),
              "budget": asdict(BUDGET), "episodes_per_scenario": len(ids),
              "traces": {name: part.pop("traces") for name, part in parts.items()},
              "scenarios": {name: part.pop("arms") for name, part in parts.items()}}
    for key in ("primary", "secondary", "delay", "headroom", "matched_coverage", "guarded"):
        report[key] = {name: part[key] for name, part in parts.items()}
    report["recommendation"] = recommend([p["verdict"] for p in report["primary"].values()])
    return report | {"faults": faults}


def timing(episodes=20, rounds=20):
    """Wall clock per policy call, interleaved. Machine-dependent and never scored."""
    arms = pick("threshold", "band", "shadow-split", "shadow")
    traces = [make("clean", e)[0] for e in MANIFEST.calibration[:episodes]]
    calls, starts, cpu = ({n: [] for n in arms} for _ in range(3))

    async def measure():
        for turn in range(rounds + 2):
            for name, arm in arms.items():
                for trace in traces:
                    timer = []
                    begin = time.process_time_ns()
                    await decide(arm, trace, BUDGET, timer)
                    spent = time.process_time_ns() - begin
                    began = time.perf_counter_ns()
                    arm.start(Setup(BUDGET, 0, arm.rule))
                    opened = time.perf_counter_ns() - began
                    if turn >= 2:
                        calls[name] += timer
                        cpu[name].append(spent)
                        starts[name].append(opened)

    async def peak(arm):
        await decide(arm, traces[0], BUDGET)
        tracemalloc.start()
        await decide(arm, traces[0], BUDGET)
        high = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        return high

    asyncio.run(measure())
    result = {}
    for name, arm in arms.items():
        cuts = statistics.quantiles(calls[name], n=20)
        result[name] = {"calls": len(calls[name]), "p50_us": cuts[9] / 1000,
                        "p95_us": cuts[18] / 1000,
                        "session_start_p50_us": statistics.median(starts[name]) / 1000,
                        "episode_cpu_mean_us": statistics.fmean(cpu[name]) / 1000,
                        "episode_peak_bytes": asyncio.run(peak(arm))}
    return result


def main(args):
    if args == ["--calibrate"]:
        return asdict(calibrate())
    if args == ["--quick"]:
        return evaluate(episodes=6, resamples=200)
    if args:
        sys.exit("expected --quick, --calibrate or no argument")
    return evaluate() | {"python": sys.version.split()[0], "wall_clock": timing()}


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:]), indent=1, sort_keys=True))
