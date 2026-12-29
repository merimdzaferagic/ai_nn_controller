"""Lets a provider ask for more before it answers, within fixed limits.

A provider can only point to what its view lists. The Mediator decides whether that may be read or
consulted, does it, and checks the result like any other. It reads through configured observation
sources and runs reviewed consultants, and has no way to call an operation or an address. The next
turn starts from the newest samples and context. The result is advice and permits nothing.
"""

import asyncio
from collections import Counter
from dataclasses import dataclass, field, replace
import json
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.collector import MAX_TIMEOUT
from ..observation.evidence import LIMIT, _number
from ..observation.metrics import _require, _tuple
from ..observation.sources import Selection
from ..reasoning.consult import Consultant, Panel
from ..reasoning.context import TurnContext
from ..reasoning.context_reasoner import ContextAdvice, ContextReasoner
from ..reasoning.reasoner import NoAdvice
from .bindings import Binding
from .builder import Guidance, Refused
from .correlation import evidence

SETTLED = "review", "draft", "plan"


@dataclass(frozen=True, slots=True)
class Limits:
    """For one consultation, except total, which counts the requests of the whole session."""

    rounds: int = 3             # questions to a provider
    requests: int = 4
    total: int = 256
    seconds: float = 30
    uncertainty: float = 0.9    # an answer above this ends the consultation

    def __post_init__(self):
        for value, most in ((self.rounds, 8), (self.requests, LIMIT), (self.total, 65536)):
            _require(type(value) is int and 1 <= value <= most, "invalid limit")
        _require(_number(self.seconds) and 0 < self.seconds <= 3600, "invalid seconds")
        _require(_number(self.uncertainty) and 0 <= self.uncertainty <= 1, "invalid uncertainty")


@dataclass(frozen=True, slots=True)
class Request:
    """Something from a view that a provider wants. key is a metric or the reference of an entry."""

    kind: str
    key: str
    ref: str
    bindings: tuple[Binding, ...] = ()
    skill: str | None = None


@dataclass(frozen=True, slots=True)
class Round:
    """One answer, and what became of its requests as (kind, key, outcome)."""

    provider: str
    decision: str
    requests: tuple[tuple[str, str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Consultation:
    """advice is the last answer that still stands, or None. reason says why it ended there."""

    reason: str
    advice: ContextAdvice | None = None
    rounds: tuple[Round, ...] = ()
    authorized: bool = field(default=False, init=False)


def decision(found):
    """Return what the review loop understands, or raise NoAdvice. A plan is something to review."""
    if found.advice is None:
        raise NoAdvice(found.reason)
    if found.reason == "uncertain":
        return "abstain"
    chosen = found.advice.response.decision
    return "review" if chosen == "plan" else chosen


class Mediator:
    """Decides about requests and carries out the allowed ones.

    bindings returns the current Bindings of the collector that the turns use. sources names those
    that may be read on request, and skills maps skill names to consultants. Without them nothing
    can be asked for. wait limits each request, in seconds.
    """

    def __init__(self, turns, bindings, *, sources=(), skills=None, clock=time.time, wait=2):
        _require(type(turns) is TurnContext and callable(bindings), "expected turns and bindings")
        _require(_number(wait) and 0 < wait <= MAX_TIMEOUT, "invalid wait")
        _require(set(_tuple(sources, str, LIMIT)) <= set(turns.collector.sources), "unknown source")
        skills = {} if skills is None else skills
        _require(type(skills) is dict and all(isinstance(c, Consultant) for c in skills.values()),
                 "invalid skills")
        self.turns, self._bindings, self._sources = turns, bindings, frozenset(sources)
        self._clock, self._wait = clock, wait
        self._panels = {name: Panel({name: item}, clock=clock, timeout=wait)
                        for name, item in skills.items()}

    def requests(self, prepared, response):
        """Return what a checked answer asks for, each thing once."""
        review = prepared.review
        items = {item.id: item for item in prepared.view.items}
        goal = {r.metric for r in review.readings} | dict(review.missing).keys()
        bound = [b for b in self._bindings() if b.place == review.readings[0].place]
        found = {}
        for name in response.observations:
            # The metrics of the goal come first, as in the check of the answer.
            key = name if name in goal else items[name].ref
            rows = tuple(b for b in bound
                         if (b.metric == name if name in goal else key in b.measurements))
            metrics = sorted({b.metric for b in rows}) or [key]
            for metric in metrics:
                found.setdefault(("observation", metric), Request(
                    "observation", metric, key, tuple(b for b in rows if b.metric == metric)))
        for name in response.skills:
            item = items[name]
            skill = json.loads(item.facts)["skill"]
            found.setdefault(("skill", skill), Request("skill", skill, item.ref, skill=skill))
        return tuple(found.values())

    async def fetch(self, request, prepared, review):
        """Return an outcome with the new samples or the guidance. Only "found" brings any."""
        if self.turns.objection(prepared, readings=False):
            return "stale", ()
        try:
            async with asyncio.timeout(self._wait):
                found = await (self._consult if request.skill else self._observe)(request, review)
        except TimeoutError:
            return "timeout", ()
        except Refused:    # the goal or a sample has ended meanwhile
            return "stale", ()
        return ("stale", ()) if self.turns.objection(prepared, readings=False) else found

    async def _observe(self, request, review):
        if not request.bindings:
            return "not-qualified", ()
        allowed = [b for b in request.bindings if b.source_id in self._sources]
        if not allowed:
            return "not-allowed", ()
        collector = self.turns.collector
        for b in allowed:
            await collector.refresh(Selection((b.metric,), (b.place,)), only=(b.source_id,))
        series = {(b.source_id, b.metric, b.place) for b in allowed}
        rows = tuple(r for r in evidence(collector) if (r.source_id, r.metric, r.place) in series
                     and self.turns.usable(review, r))
        known = {r.observation_id for r in review.readings}
        if not rows:
            return "no-sample", ()
        rows = tuple(r for r in rows if r.observation_id not in known)
        return ("found", rows) if rows else ("nothing-new", ())

    async def _consult(self, request, review):
        panel = self._panels.get(request.skill)
        if panel is None:
            return "not-allowed", ()
        note, = await panel.ask(review)
        if note.reason != "noted":
            return note.reason, ()
        try:
            return "found", self._guidance(request, note.details, review)
        except (AttributeError, KeyError, TypeError, ValueError):
            return "unfit-result", ()

    def _guidance(self, request, details, review):
        """Take over only what belongs to this skill and rests on these samples."""
        row, = details["outcomes"]
        found = Guidance(
            row["skill"], row["version"], row["digest"], row["node"],
            tuple(tuple(sorted(output.items())) for output in row["outputs"]),
            tuple(row["capabilities"]), tuple(row["evidence"]), row["valid_until"])
        # Compare with the declaration again. The answer named a match of an earlier moment.
        match = next((m for m in self.turns.matches(review) if m.skill == request.skill), None)
        _require(match and match.reason is None and found.ref == request.ref
                 and (found.node, set(found.capabilities)) == (match.node, set(match.capabilities))
                 and set(found.evidence) <= {r.observation_id for r in review.readings}
                 and all(dict(output).keys() == set(match.outputs) for output in found.outputs)
                 and self._clock() < found.valid_until, "another result")
        return found


@dataclass(slots=True)
class _Work:
    review: object
    readings: dict = field(default_factory=dict)    # series that were asked for
    guidance: dict = field(default_factory=dict)
    absent: dict = field(default_factory=dict)       # reference -> why there is nothing
    seen: set = field(default_factory=set)
    advice: ContextAdvice | None = None
    rounds: list = field(default_factory=list)


class ContextConsultation:
    """Asks a ContextReasoner, answers its requests and asks again. One review at a time."""

    def __init__(self, session, mediator, *, limits=Limits()):
        _require(type(session) is ContextReasoner and type(mediator) is Mediator
                 and session.turns is mediator.turns and type(limits) is Limits,
                 "expected a session and a mediator over the same turns")
        self._session, self._mediator, self._turns = session, mediator, session.turns
        self._limits, self._left, self._busy = limits, limits.total, False
        self._outcomes = Counter()

    def status(self):
        return {"busy": self._busy, "requests_left": self._left,
                "outcomes": dict(sorted(self._outcomes.items())),
                "reasoning": self._session.status()}

    async def __call__(self, review):
        """Return a Consultation. Cancelling it stops whatever it has started."""
        if self._busy:
            return Consultation("busy")
        self._busy, work = True, _Work(review)
        try:
            try:
                async with asyncio.timeout(self._limits.seconds):
                    reason = await self._run(work)
            except TimeoutError:
                reason = "timeout"
        finally:
            self._busy = False
        advice = work.advice
        if advice and self._turns.objection(advice.prepared):
            advice = None
            if reason in ("answered", "uncertain", "no-progress", "rounds", "requests"):
                reason = "stale"
        return Consultation(reason, advice, tuple(work.rounds))

    async def adviser(self, review):
        """Serve the review loop, which knows no plans."""
        return decision(await self(review))

    async def _run(self, work):
        for turn in range(self._limits.rounds):
            if turn:
                await self._turns.renew()
                if not self._latest(work):
                    return "stale"
            advice = await self._session(
                work.review, guidance=tuple(work.guidance.values()),
                absent=tuple(sorted(work.absent.items())))
            response = advice.response
            if response is None:
                return advice.reason
            work.advice = advice
            work.rounds.append(Round(advice.provider, response.decision))
            if response.uncertainty > self._limits.uncertainty:
                return "uncertain"
            if response.decision == "abstain":
                return "answered"
            reason = await self._gather(work, last=turn + 1 == self._limits.rounds)
            if reason:
                return "answered" if response.decision in SETTLED and reason != "stale" else reason
        raise AssertionError("the last round always ends it")

    async def _gather(self, work, last):
        """Carry out what the last answer asks for. Return why there should be no further turn."""
        prepared, response = work.advice.prepared, work.advice.response
        wanted = [r for r in self._mediator.requests(prepared, response)
                  if (r.kind, r.key) not in work.seen]
        if not wanted:
            return "no-progress"
        if last:
            return "rounds"
        outcomes, new = [], False
        for request in wanted:
            if len(work.seen) >= self._limits.requests or not self._left:
                outcomes.append((request.kind, request.key, "limit"))
                continue
            work.seen.add((request.kind, request.key))
            self._left -= 1
            if not self._latest(work):
                return "stale"
            outcome, found = await self._mediator.fetch(request, prepared, work.review)
            outcomes.append((request.kind, request.key, outcome))
            self._outcomes[outcome] += 1
            work.rounds[-1] = replace(work.rounds[-1], requests=tuple(outcomes))
            if outcome == "stale":
                return "stale"
            if outcome != "found":
                work.absent[request.ref] = outcome
                continue
            new = True
            if request.skill:
                work.guidance[request.skill] = found
            else:
                work.readings |= {r.series: r for r in found}
        work.rounds[-1] = replace(work.rounds[-1], requests=tuple(outcomes))
        if new:
            return None
        return "requests" if all(o[2] == "limit" for o in outcomes) else "no-progress"

    def _latest(self, work):
        """Take the newest samples. Say whether every series that the review began with has one."""
        work.review = self._turns.latest(work.review, tuple(work.readings.values()))
        return work.review is not None
