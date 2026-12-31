"""Chooses which goal to review next, from qualified evidence and replaceable policies.

Fixed here, whatever the policies say: only the preferred active goal of a resource,
only current evidence from the collector, the goal's budget, the session's limit, one
review at a time, cancellation, and a fresh check before a reply counts. A result is
advice. Nothing here sends a command, and nothing runs unless a caller asks.
"""

from dataclasses import dataclass
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.collector import Need
from ..observation.evidence import LIMIT, _bounded, _number
from ..observation.metrics import MetricObservation, _require, _tuple
from .policies import Assessment, Candidate, Policies, Registry, Watch

INTENTS = "review", "observe", "draft"  # a draft is only a suggestion to an operator


@dataclass(frozen=True, slots=True)
class Review:
    """What to reason about: one goal revision and the readings chosen for it."""

    goal: str
    revision: int
    trigger: str
    environment_type: str
    environment_id: str
    started_at: float
    readings: tuple[MetricObservation, ...]
    missing: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Step:
    """The result of asking for a review or settling one. missing asks for observation."""

    reason: str
    goal: str | None = None
    trigger: str | None = None
    review: Review | None = None
    missing: tuple[tuple[str, str], ...] = ()
    intent: str | None = None


@dataclass(slots=True)
class _Slot:
    needs: tuple[Need, ...]
    watch: Watch
    observe_at: float | None = None
    revision: int | None = None
    last: float | None = None
    spent: int = 0
    cancelled: bool = False
    resting: int | None = None    # the revision that needs no further review


class ReviewPlanner:
    """One bounded session. Spending survives new revisions and cancellation."""

    def __init__(self, book, collector, clock=time.time, policies=None, *,
                 capacity=LIMIT, reviews=32):
        self._policies = Registry().build() if policies is None else policies
        _require(type(self._policies) is Policies, "expected policies")
        self._book, self._collector, self._clock = book, collector, clock
        self._capacity, self._reviews = _bounded(capacity), _bounded(reviews)
        self._slots: dict[str, _Slot] = {}
        self._open = None
        self._last_time = 0

    @property
    def remaining(self):
        return self._reviews

    def track(self, goal_id, needs, *, observe_at=None):
        """Follow a goal. observe_at asks for one more review at or after that time.

        For a goal that is already followed, needs may be None to keep them.
        """
        _identifier(goal_id)
        if needs is None and goal_id in self._slots:
            needs = self._slots[goal_id].needs
        _tuple(needs, Need, LIMIT, 1)
        _require(observe_at is None or (_number(observe_at) and observe_at >= 0),
                 "invalid observation time")
        slot = self._slots.get(goal_id)
        if slot is None:
            if len(self._slots) >= self._capacity:
                return "full"
            self._slots[goal_id] = _Slot(needs, self._policies.trigger.watch(), observe_at)
            return "tracked"
        if slot.cancelled:
            return "cancelled"
        if slot.needs != needs:
            slot.needs, slot.revision = needs, None  # starts a new comparison
        if observe_at is not None and (slot.observe_at is None or observe_at < slot.observe_at):
            slot.observe_at = observe_at
        return "tracked"

    def cancel(self, goal_id):
        """Stop a goal for the rest of the session. A reply still to come is refused."""
        slot = self._slots.get(goal_id)
        if slot:
            slot.cancelled = True

    def rest(self, goal_id, revision):
        """Review this revision of a goal no more, until it changes or somebody wakes it."""
        if goal_id in self._slots:
            self._slots[goal_id].resting = revision

    def wake(self, goal_id, at):
        """Review a followed goal at this time or soon after it. Its budget still counts."""
        if goal_id not in self._slots:
            return False
        slot = self._slots[goal_id]
        slot.resting = None
        return not slot.cancelled and self.track(goal_id, None, observe_at=at) == "tracked"

    def release(self, goal_id):
        """Make room by forgetting a withdrawn goal. Its ID can never be active again."""
        if goal_id in self._slots and not (self._open and self._open.goal == goal_id):
            if self._book.inspect(goal_id).terminal_reason:
                del self._slots[goal_id]

    def fail(self, review, reason):
        """Give up the open review without a reply. What it spent stays spent."""
        _require(self._open is not None and review is self._open, "not the open review")
        _require(reason in ("timeout", "failed"), "unknown reason")
        self._open = None
        return Step(reason, review.goal, review.trigger)

    def next(self):
        """Start at most one review, or say why there is none."""
        if self._open:
            return Step("busy", self._open.goal)
        try:
            return self._choose()
        except Exception:  # noqa: BLE001 - fail closed when a policy or a store fails
            return Step("unavailable")

    def settle(self, review, reply):
        """Accept a reply only if its goal and evidence still stand. Frees the planner."""
        _require(self._open is not None and review is self._open, "not the open review")
        self._open = None
        try:
            return self._judge(review, reply)
        except Exception:  # noqa: BLE001 - fail closed when a policy or a store fails
            return Step("unavailable", review.goal, review.trigger)

    # Fixed rules

    def _now(self):
        now = self._clock()
        _require(_number(now) and now >= self._last_time, "invalid clock")
        self._last_time = now
        return now

    def _look(self, key, slot, now):
        """Return the goal's view and an assessment of its current evidence."""
        found = self._collector.evidence(self._book, key, slot.needs)
        view = self._book.inspect(key)
        # The collector reports "goal" unless this is the preferred active goal.
        if view.revision != found.revision or any(r == "goal" for _, r in found.missing):
            return None, None
        readings = tuple(r for r in map(self._collector.current, found.references) if r)
        result = self._policies.sufficiency.assess(slot.needs, readings, found.missing, now)
        _require(type(result) is Assessment and type(result.sufficient) is bool
                 and type(result.readings) is tuple and type(result.missing) is tuple
                 and all(any(r is known for known in readings) for r in result.readings),
                 "invalid assessment")
        if not result.readings:
            result = Assessment(False, (), result.missing or found.missing)
        return view, result

    def _choose(self):
        now, due, fallback = self._now(), [], Step("idle")
        for key, slot in self._slots.items():
            if slot.cancelled:
                continue
            view, found = self._look(key, slot, now)
            if view is None:
                fallback = Step("stale", key)
                continue
            if view.revision != slot.revision:
                slot.revision, slot.last = view.revision, None
                slot.watch = self._policies.trigger.watch()
            if slot.resting == view.revision:
                continue
            if not found.sufficient:
                fallback = Step("observe", key, missing=found.missing)
                continue
            trigger = self._trigger(slot, found.readings, now)
            if not trigger:
                continue
            if slot.last is not None and now - slot.last < self._policies.trigger.debounce:
                fallback = Step("debounce", key)
                continue
            candidate = Candidate(key, view.goal.priority, trigger,
                                  view.goal.expires_at.timestamp(), slot.last)
            rank = self._policies.priority.rank(candidate, now)
            _require(_number(rank), "invalid rank")
            due.append((rank, key, candidate, view, found))
        if not due:
            return fallback
        return self._start(*min(due, key=lambda item: item[:2])[2:], now)

    @staticmethod
    def _trigger(slot, readings, now):
        if slot.last is None:
            return "goal"
        if slot.observe_at is not None and now >= slot.observe_at:
            return "deadline"
        trigger = slot.watch.due(readings, slot.last, now)
        if trigger is not None:
            _identifier(trigger)
        return trigger

    def _start(self, candidate, view, found, now):
        key, trigger = candidate.goal, candidate.trigger
        slot = self._slots[key]
        slot.watch.taken(found.readings)
        slot.last = now
        if slot.observe_at is not None and slot.observe_at <= now:
            slot.observe_at = None
        if (slot.spent >= view.goal.budget or self._reviews < 1
                or self._policies.budget.allows(candidate, self._reviews) is not True):
            return Step("budget", key, trigger)
        slot.spent += 1
        self._reviews -= 1
        self._open = Review(key, view.revision, trigger, found.readings[0].environment_type,
                            view.goal.environment, now, found.readings, found.missing)
        return Step("review", key, trigger, self._open, found.missing)

    def _judge(self, review, reply):
        def step(reason, **more):
            return Step(reason, review.goal, review.trigger, **more)

        slot = self._slots[review.goal]
        if slot.cancelled:
            return step("cancelled")
        if type(reply) is not str or reply not in (*INTENTS, "abstain"):
            return step("malformed")
        view, found = self._look(review.goal, slot, self._now())
        if view is None or view.revision != review.revision or slot.revision != review.revision:
            return step("stale")
        if not found.sufficient:
            return step("stale", missing=found.missing)
        if found.readings != review.readings and slot.watch.changed(
                review.readings, found.readings) is not False:
            return step("superseded")
        if reply == "abstain":
            return step("abstained")
        return step("proposed", intent=reply)
