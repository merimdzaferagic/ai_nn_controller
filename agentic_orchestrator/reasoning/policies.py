"""Replaceable policies that decide when a goal is worth reviewing.

A policy compares data it is given. It never sees the goal book, a source or a
credential. The planner keeps the rules that no policy can change.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from types import MappingProxyType

from ..goal_lifecycle.goals import _identifier
from ..observation.collector import Need
from ..observation.evidence import LIMIT, MAX_AGE, _number
from ..observation.metrics import MAX_LIFETIME, MetricObservation, _require

VERSION = 1
ROLES = "sufficiency", "trigger", "priority", "budget"


def _seconds(value, maximum=MAX_LIFETIME):
    _require(_number(value) and 0 < value <= maximum, "invalid duration")
    return value


def _by_metric(value):
    _require(type(value) is dict and len(value) <= LIMIT, "expected options by metric")
    for key in value:
        _identifier(key)
    return value


@dataclass(frozen=True, slots=True)
class Assessment:
    """The readings to reason about, and why any need has none."""

    sufficient: bool
    readings: tuple[MetricObservation, ...] = ()
    missing: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Candidate:
    """A goal that is due for review. reviewed_at is None before its first review."""

    goal: str
    priority: int
    trigger: str
    expires_at: float
    reviewed_at: float | None = None


# Interfaces

class SufficiencyPolicy(ABC):
    @abstractmethod
    def assess(self, needs: tuple[Need, ...], readings: tuple[MetricObservation, ...],
               missing: tuple[tuple[str, str], ...], now: float) -> Assessment:
        """Choose among current readings. Report what is missing, never replace it."""


class Watch(ABC):
    """What a trigger policy remembers about one revision of one goal."""

    @abstractmethod
    def due(self, readings: tuple[MetricObservation, ...], since: float, now: float) -> str | None:
        """Name the reason for another review, or return None. since is the last review."""

    @abstractmethod
    def taken(self, readings: tuple[MetricObservation, ...]) -> None:
        """Remember what this review looks at."""

    def changed(self, before: tuple[MetricObservation, ...],
                after: tuple[MetricObservation, ...]) -> bool:
        """Say whether newer readings make a reply about the earlier ones useless."""
        return True


class TriggerPolicy(ABC):
    debounce: float  # seconds between two reviews of one goal revision

    @abstractmethod
    def watch(self) -> Watch: ...


class PriorityPolicy(ABC):
    @abstractmethod
    def rank(self, candidate: Candidate, now: float) -> float:
        """The lowest rank goes first. The goal ID settles a tie."""


class BudgetPolicy(ABC):
    @abstractmethod
    def allows(self, candidate: Candidate, remaining: int) -> bool:
        """Refuse a review to save some of the session's remaining ones."""


# Sufficiency

class EveryNeed(SufficiencyPolicy):
    """Every need must have a reading. max_age limits single metrics further."""

    def __init__(self, *, max_age=None):
        self._max_age = {k: _seconds(v) for k, v in _by_metric(max_age or {}).items()}

    def assess(self, needs, readings, missing, now):
        found, gaps = self._fresh(needs, readings, missing, now)
        return Assessment(not gaps, found, gaps)

    def _fresh(self, needs, readings, missing, now):
        found = tuple(r for r in readings
                      if now - r.measured_at < self._max_age.get(r.metric, MAX_LIFETIME))
        reasons, gaps = dict(missing), {}
        for need in needs:
            if not any(r.metric == need.metric and need.source_id in (None, r.source_id)
                       for r in found):
                gaps[need.metric] = reasons.get(need.metric, "too-old")
        return found, tuple(gaps.items())


class AtLeast(EveryNeed):
    """At least count needed metrics must have readings, and all of those in required."""

    def __init__(self, *, count, required=(), max_age=None):
        super().__init__(max_age=max_age)
        _require(type(count) is int and 1 <= count <= LIMIT, "invalid count")
        _require(type(required) in (list, tuple) and len(required) <= LIMIT, "invalid metrics")
        for key in required:
            _identifier(key)
        self._count, self._required = count, frozenset(required)

    def assess(self, needs, readings, missing, now):
        found, gaps = self._fresh(needs, readings, missing, now)
        have = {need.metric for need in needs} - dict(gaps).keys()
        return Assessment(len(have) >= self._count and self._required <= have, found, gaps)


# Triggers

def _meter(reading):
    # Two apps may show one node's metric in turn, so the app is not part of this.
    return reading.source_id, reading.metric, reading.node, reading.labels


class _ChangeWatch(Watch):
    def __init__(self, policy):
        self._policy = policy
        self._anchor, self._armed = {}, {}

    def due(self, readings, since, now):
        found = False
        for reading in readings:
            key = _meter(reading)
            anchor = self._anchor.setdefault(key, reading.value)
            low, high = self._policy.limits(reading.metric)
            distance = self._policy.distance(anchor, reading.value, high)
            if distance <= low:
                self._armed[key] = True
            found |= self._armed.get(key, True) and distance >= high
        return "delta" if found else None

    def taken(self, readings):
        for reading in readings:
            key, value = _meter(reading), reading.value
            if not _number(value):
                self._anchor[key] = value
            anchor = self._anchor.setdefault(key, value)
            _, high = self._policy.limits(reading.metric)
            if self._policy.distance(anchor, value, high) >= high:
                self._armed[key] = False

    def changed(self, before, after):
        if not self._policy.tolerant:
            return True
        old, new = ({_meter(r): r for r in readings} for readings in (before, after))
        return old.keys() != new.keys() or any(
            self._policy.distance(old[key].value, new[key].value, high) > low
            for key in old for low, high in [self._policy.limits(old[key].metric)])


class Change(TriggerPolicy):
    """Review when a number moves by high from the first reviewed one.

    It must come back within low before it can trigger again. Any change of a state or
    boolean triggers. metrics sets other limits for single metrics. A tolerant policy
    accepts a reply when no reading has since moved by more than low.
    """

    def __init__(self, *, low=0.5, high=1, debounce=0.25, metrics=None, tolerant=False):
        self.debounce = _seconds(debounce, MAX_AGE)
        _require(type(tolerant) is bool, "expected boolean tolerant")
        self.tolerant = tolerant
        self._default = self._pair(low, high)
        self._metrics = {}
        for key, limits in _by_metric(metrics or {}).items():
            self._metrics[key] = self._pair(**limits)

    @staticmethod
    def _pair(low, high):
        _require(_number(low) and _number(high) and 0 <= low < high, "invalid limits")
        return low, high

    def limits(self, metric):
        return self._metrics.get(metric, self._default)

    @staticmethod
    def distance(before, after, high):
        if _number(before) and _number(after):
            return abs(after - before)
        return 0 if before == after else high

    def watch(self):
        return _ChangeWatch(self)


class _PeriodWatch(Watch):
    def __init__(self, every, tolerant=False):
        self._every, self._tolerant = every, tolerant

    def due(self, readings, since, now):
        return "period" if now - since >= self._every else None

    def taken(self, readings):
        pass

    def changed(self, before, after):
        return not self._tolerant or set(map(_meter, before)) != set(map(_meter, after))


class Period(TriggerPolicy):
    """Review again after a fixed time, whatever the readings show.

    A tolerant policy accepts a reply although newer samples of the same series have arrived.
    """

    def __init__(self, *, every, debounce=0.25, tolerant=False):
        self._every, self.debounce = _seconds(every), _seconds(debounce, MAX_AGE)
        _require(type(tolerant) is bool, "expected boolean tolerant")
        self._tolerant = tolerant

    def watch(self):
        return _PeriodWatch(self._every, self._tolerant)


class _RequestWatch(_PeriodWatch):
    def due(self, readings, since, now):
        return None


class OnRequest(TriggerPolicy):
    """Review a new goal once, and again only when somebody asks for it."""

    debounce = 0.25

    def watch(self):
        return _RequestWatch(None, tolerant=True)


# Priority and budget

class HighestPriority(PriorityPolicy):
    def rank(self, candidate, now):
        return -candidate.priority


class LongestWaiting(PriorityPolicy):
    """Goals that were never reviewed go first, then the least recently reviewed."""

    def rank(self, candidate, now):
        return -1 if candidate.reviewed_at is None else candidate.reviewed_at


class GoalBudget(BudgetPolicy):
    """Only the fixed limits apply: the goal's own budget and the session's reviews."""

    def allows(self, candidate, remaining):
        return True


class Reserve(BudgetPolicy):
    """Keep the session's last reviews for goals of at least this priority."""

    def __init__(self, *, reviews, priority):
        _require(type(reviews) is int and 1 <= reviews <= 1024, "invalid reserve")
        _require(type(priority) is int and 0 <= priority <= 100, "invalid priority")
        self._reviews, self._priority = reviews, priority

    def allows(self, candidate, remaining):
        return candidate.priority >= self._priority or remaining > self._reviews


# Selection by name

@dataclass(frozen=True, slots=True)
class Policies:
    sufficiency: SufficiencyPolicy
    trigger: TriggerPolicy
    priority: PriorityPolicy
    budget: BudgetPolicy

    def __post_init__(self):
        for role, kind in _KINDS.items():
            _require(isinstance(getattr(self, role), kind), f"not a {role} policy")
        _seconds(self.trigger.debounce, MAX_AGE)


_KINDS = dict(zip(ROLES, (SufficiencyPolicy, TriggerPolicy, PriorityPolicy, BudgetPolicy)))
_DEFAULTS = dict(zip(ROLES, ("every-need", "change", "highest-priority", "goal-budget")))


class Registry:
    """The classes that a configuration may name. Only trusted code can add one."""

    def __init__(self):
        self._classes = {
            "sufficiency": {"every-need": EveryNeed, "at-least": AtLeast},
            "trigger": {"change": Change, "period": Period},
            "priority": {"highest-priority": HighestPriority, "longest-waiting": LongestWaiting},
            "budget": {"goal-budget": GoalBudget, "reserve": Reserve}}

    def names(self, role):
        return tuple(sorted(self._classes[role]))

    def register(self, role, name, policy):
        _identifier(name)
        _require(role in _KINDS and isinstance(policy, type) and issubclass(policy, _KINDS[role]),
                 "expected a policy class for a known role")
        _require(name not in self._classes[role], "name already registered")
        self._classes[role][name] = policy

    def build(self, document=MappingProxyType({"version": VERSION})):
        """Create the policies that a decoded configuration names. Others keep the default."""
        _require(set(document) <= {"version", *ROLES} and type(document.get("version")) is int
                 and document["version"] == VERSION, "invalid policy configuration")
        return Policies(**{role: self._create(role, document.get(role, {"name": _DEFAULTS[role]}))
                           for role in ROLES})

    def _create(self, role, choice):
        _require(type(choice) is dict and "name" in choice and set(choice) <= {"name", "options"},
                 f"invalid {role} policy")
        name, options = choice["name"], choice.get("options", {})
        _require(type(name) is str and name in self._classes[role], f"unknown {role} policy")
        try:
            return self._classes[role][name](**options)
        except TypeError as exc:
            raise ValueError(f"invalid {role} options") from exc
