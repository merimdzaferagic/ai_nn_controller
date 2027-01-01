"""What happens to a finished judgement: the configured stages, one after another, and then the end or the next look.

    [correlation, skills] -> judgement -> [planning] -> [twin] -> [assurance] -> [governance] -> [execution]
                 ^                                                                                         |
                 +---- [evaluation]: later readings, if it was carried out <------------------------------+

The coordinator gathers the evidence and asks for the judgement. This part runs the stages in
brackets that the configuration names, and no other. A stage that fails leaves its reason and
no result, and is never taken as a consent. Only the execution stage can carry something out, and it
is off unless the operator's file turns it on.
"""

from abc import ABC, abstractmethod
import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field

from ..goal_lifecycle.conditions import conditions, met

MAX_GOALS = 1024


@dataclass(frozen=True, slots=True)
class Outcome:
    """What came of one stage. details are for display and stay out of the log."""

    status: str
    reason: str | None = None
    details: dict | None = None

    def document(self, *, private):
        doc = {"status": self.status} | ({"reason": self.reason} if self.reason else {})
        return doc | (self.details if private and self.details else {})


class Stage(ABC):
    """One step after the judgement. mode says how it decides, and seconds how long it may take."""

    name: str
    mode: str
    seconds: float

    @abstractmethod
    async def run(self, turn) -> Outcome: ...

    def passes(self, outcome):
        """Say whether a suggestion may go on to the next stage after this outcome."""
        return True


@dataclass(slots=True)
class Turn:
    """What the stages of one review share. Each one may add to it."""

    review: object
    view: object    # the goal as it was judged
    decision: str
    answer: object = None    # the ContextResponse, if there is one
    candidate: object = None
    earlier: list = field(default_factory=list)    # what is known about earlier choices, for a model
    record: dict | None = None    # the reviewed decision record, if there is a reviewer
    said: dict = field(default_factory=dict)    # what each stage has answered so far
    simulated: tuple = ()    # Predictions about earlier suggestions for this goal
    known: dict = field(default_factory=dict)    # {part before the judgement: what it found}
    trials: tuple = ()    # what somebody carried out for this goal, newest first
    execution: str = "none"    # what the service itself did with the suggestion
    waits: bool = False    # the execution stage may send the next one without anybody's help
    withheld: tuple | None = None    # (stage, id of the suggestion that it did not let through)

    @property
    def goal(self):
        return self.view.goal

    @property
    def values(self):
        return {r.metric: r.value for r in self.review.readings}

    @property
    def evidence(self):
        return tuple(r.observation_id for r in self.review.readings)

    def describe(self, words):
        """Return what a model may know. words says whether the text of the goal may be told."""
        now = self.review.started_at
        found = {"readings": [{"metric": r.metric, "value": r.value, "unit": r.unit, "age_seconds": round(now - r.measured_at, 1)}
                              for r in self.review.readings],
                 "judgement": {"decision": self.decision} | ({
                     "rationale": self.answer.rationale, "uncertainty": self.answer.uncertainty} if self.answer else {})}
        if words:
            found["goal"] = {"objective": self.goal.objective, "constraints": list(self.goal.constraints)}
            if self.earlier:
                found["earlier"] = list(self.earlier)
        if self.simulated:
            found["simulations"] = [s.tell(now) for s in self.simulated if s.verdict]
        if any(t.outcome for t in self.trials):
            found["outcomes"] = [t.tell(now) for t in self.trials if t.outcome][:8]
        return found

    @property
    def observing(self):
        return any(t.state == "observing" for t in self.trials)

    def failed(self, what):
        """Say whether the last time that exactly this was done for this goal was a failure."""
        return next((t.outcome == "failure" for t in self.trials if t.outcome and t.what == what), False)

    def achieved(self, one):
        """Say whether the last change of this goal was exactly this, worked, and still shows what was expected."""
        last = next((t for t in self.trials if t.outcome), None)
        return (last is not None and last.outcome == "success" and last.what == one.what and bool(one.expect)
                and all(m in self.values and low <= self.values[m] <= high for m, low, high in one.expect))

    def contradicted(self, what):
        """Say whether a simulation that still counts spoke against exactly this."""
        return any(s.verdict == "contradicts" and s.candidate.what == what for s in self.simulated)


@dataclass(frozen=True, slots=True)
class Ending:
    """When a goal needs no further review. units maps the known metrics to their units.

    steady is how many reviews in a row must see all measurable limits hold, and None never ends a
    goal in this way. repeats is how often the same suggestion may come while nothing changes, and
    0 means always.
    """

    units: dict
    steady: int | None = 2
    repeats: int = 5


@dataclass(frozen=True, slots=True)
class Result:
    document: dict
    line: dict
    ending: str | None
    record: dict | None = None


class Cycle:
    """The stages of one session, in their order. answer(review) returns the response of the reasoner."""

    def __init__(self, book, stages, ending, *, mode, answer=lambda review: None, recall=lambda goal: [], simulated=lambda goal: (), before=(), trials=lambda goal: (), desk=None):
        self._book, self.stages, self._ending = book, tuple(stages), ending
        self._mode, self._answer, self._recall = mode, answer, recall
        self._simulated, self._before, self._desk = simulated, before, desk
        self._trials = trials
        self._held, self._same = OrderedDict(), OrderedDict()

    def _stands(self, review):
        try:
            view = self._book.inspect(review.goal)
        except (OSError, ValueError):    # the store cannot say that the goal still stands
            return None
        return view if view.revision == review.revision and not view.terminal_reason else None

    async def run(self, review, decision):
        """Return what came of all stages for one judgement."""
        view = self._stands(review)
        turn = Turn(review, view, decision, self._answer(review))
        done = [*self._prepared(turn), ("reasoning", self._mode, Outcome(decision))]
        if view and self.stages:
            turn.earlier, turn.simulated = self._recall(view.goal), self._simulated(review.goal)
            turn.trials = self._trials(review.goal)
        for stage in self.stages if view else ():
            outcome = await self._one(stage, turn)
            if self._stands(review) is None:    # what was found is about something that is over
                if turn.execution != "none":    # except that it was done
                    done.append((stage.name, stage.mode, outcome))
                    break
                outcome, turn.candidate = Outcome("stopped", "goal"), None
            done.append((stage.name, stage.mode, outcome))
            turn.said[stage.name] = outcome.status
            if turn.candidate and not stage.passes(outcome):
                # One that waits stays the same, so that a person can answer about exactly this one.
                (self._desk.hold if outcome.status == "waiting" else self._desk.withdraw)(turn.candidate)
                turn.withheld, turn.candidate = (stage.name, turn.candidate.id), None
            if outcome.status == "stopped":
                break
        ending = self._ends(turn) if view and self._stands(review) else None
        return Result(self._describe(done, turn, ending, private=True), self._describe(done, turn, ending, private=False), ending, turn.record)

    def _prepared(self, turn):
        """Yield what was found before the judgement. These parts have a name, a key, a mode and found(review)."""
        for one in self._before if turn.view else ():
            try:
                outcome, rows = one.found(turn.review)
            except Exception:  # noqa: BLE001 - it only informs
                outcome, rows = Outcome("failed", "error"), []
            if rows:
                turn.known[one.key] = rows
            yield one.name, one.mode, outcome

    @staticmethod
    async def _one(stage, turn):
        try:
            async with asyncio.timeout(stage.seconds):
                return await stage.run(turn)
        except TimeoutError:
            return Outcome("failed", "timeout")
        except Exception:  # noqa: BLE001 - one stage must not end the session, and never counts as a consent
            return Outcome("failed", "error")

    @staticmethod
    def _describe(done, turn, ending, *, private):
        doc = {"stages": [{"stage": name, "mode": mode, **outcome.document(private=private)} for name, mode, outcome in done]}
        if turn.candidate:
            doc["candidate"] = turn.candidate.document() if private else turn.candidate.id
            doc["reviewed"] = {name: turn.said.get(name, "off") for name in ("assurance", "governance")}
        if turn.withheld:
            doc["withheld"] = dict(zip(("stage", "candidate"), turn.withheld))
        return doc | {"execution": turn.execution, "next": ending or "review"}

    # The end

    def _count(self, table, goal, key):
        """Return how often the key has come for this goal without another one in between."""
        known, count = table.pop(goal, (None, 0))
        count = count + 1 if known == key else 1
        table[goal] = key, count
        while len(table) > MAX_GOALS:
            table.popitem(last=False)
        return count

    def _ends(self, turn):
        goal, ending = turn.goal, self._ending
        limits = conditions(goal.constraints, ending.units) if ending.steady else None
        if limits:
            holds = self._count(self._held, goal.record_id, (turn.view.revision, met(limits, turn.values) is True))
            if self._held[goal.record_id][0][1] and holds >= ending.steady:
                return "achieved"
        if turn.said.get("execution") == "held-back" and turn.waits:
            return None    # it goes on by itself later
        if ending.repeats and turn.candidate:
            key = turn.view.revision, turn.candidate.what, tuple(sorted(turn.values.items()))
            if self._count(self._same, goal.record_id, key) >= ending.repeats:
                return "no-progress"
        elif not turn.candidate:
            self._same.pop(goal.record_id, None)
        return None

    def again(self, goal):
        """Forget what counted towards the end, because someone wants to go on."""
        self._held.pop(goal, None)
        self._same.pop(goal, None)
