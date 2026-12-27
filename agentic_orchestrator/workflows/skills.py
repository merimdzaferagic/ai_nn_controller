"""Local synthetic workflow reviews. No dispatch or operational policy."""

from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType

from ..observation.evidence import MAX_AGE


@dataclass(frozen=True, slots=True)
class Description:
    name: str
    version: str
    scope: str
    inputs: str
    outputs: str
    max_samples: int
    owner: str
    verification: str
    provenance: str


_SCOPE = "synthetic-fixture/node:3"
SKILL = Description("gain-review", "1.0.0", _SCOPE, "one gain cutoff lesson",
                    "replay and holdout counts", 6, "observer", "fixture-only", "fixture-v1")
SPECIALIST = Description("gain-classifier", "1.0.0", _SCOPE, "integer gain",
                         "review flag", 1, "specialist", "unverified", "fixture-v1")


@dataclass(frozen=True, slots=True)
class _Fixture:
    skill: Description
    specialist: Description
    low: bool
    replay: tuple[tuple[int, bool], ...]
    holdout: tuple[tuple[int, bool], ...]
    revision: str = "cutoff-v1"


def _key(item):
    return item.name, item.version, item.scope


# Closed set of data fixtures with independent reference labels.
_SIGNAL = Description("signal-review", "2.0.0", "synthetic-fixture/node:4",
                      "one signal cutoff lesson", "replay and holdout counts", 6,
                      "observer", "fixture-only", "signal-v2")
_REGISTRY = MappingProxyType({
    _key(SKILL): _Fixture(SKILL, SPECIALIST, False, ((2, False), (8, True)),
                          ((3, False), (4, False), (5, True), (7, True))),
    _key(_SIGNAL): _Fixture(
        _SIGNAL, Description("signal-classifier", "2.0.0", _SIGNAL.scope, "integer signal",
                             "review flag", 1, "specialist", "unverified", "signal-v2"),
        True, ((2, True), (9, False)), ((1, True), (3, True), (4, False), (6, False)),
    ),
})


@dataclass(frozen=True, slots=True)
class Lesson:
    name: str
    version: str
    scope: str
    provenance: str
    observed_at: int
    cutoff: int


@dataclass(frozen=True, slots=True)
class Approval:
    lesson: Lesson
    reviewer: str
    at: int
    evaluator: str | None = None

    def __post_init__(self):
        if self.evaluator is None and type(self.lesson) is Lesson:
            object.__setattr__(self, "evaluator", evaluator(*_key(self.lesson)))


@dataclass(frozen=True, slots=True)
class Report:
    skill: Description
    specialist: Description
    candidate: Lesson
    replay: tuple[int, int]
    holdout: tuple[int, int]
    status: str
    approval: str
    guidance: Lesson | None


def _select(name, version, scope):
    if (type(name) is type(version) is type(scope) is str
            and max(len(name), len(version), len(scope)) <= 64):
        fixture = _REGISTRY.get((name, version, scope))
        if fixture is not None:
            return fixture
    raise ValueError("unknown workflow, version or scope")


def evaluator(name, version, scope):
    """Local comparison label for frozen data and scoring revision, not a signature."""
    fixture = _select(name, version, scope)
    return sha256(repr(fixture).encode("ascii")).hexdigest()


def _valid(item, now, skill):
    return (type(item) is Lesson and _select(*_key(item)).skill == skill
            and type(item.provenance) is str and item.provenance == skill.provenance
            and type(item.observed_at) is int and 0 <= item.observed_at <= now
            and now - item.observed_at < MAX_AGE
            and type(item.cutoff) is int and 1 <= item.cutoff <= 10)


def _score(cases, cutoff, low):
    correct = sum((value <= cutoff if low else value >= cutoff) == label
                  for value, label in cases)
    return correct, len(cases)


def _enabled(mode):
    if type(mode) is not str or mode not in ("off", "synthetic"):
        raise ValueError("invalid review mode")
    return mode == "synthetic"


def review(*, mode="off", name=None, version=None, scope=None, now=None,
           lesson=None, approval=None) -> Report | None:
    """Explicit local client call. Trust the caller's UTC seconds and separate review input."""
    if not _enabled(mode):
        return None
    fixture = _select(name, version, scope)
    if type(now) is not int or not 0 <= now < 2**63 or not _valid(lesson, now, fixture.skill):
        raise ValueError("invalid or stale lesson")
    if approval is not None and not (
        type(approval) is Approval and type(approval.reviewer) is str
        and approval.reviewer == "reviewer" and type(approval.at) is int
        and type(approval.evaluator) is str and approval.evaluator == evaluator(name, version, scope)
        and lesson.observed_at <= approval.at <= now
        and _valid(approval.lesson, now, fixture.skill) and approval.lesson == lesson
    ):
        raise ValueError("invalid review record")

    replay = _score(fixture.replay, lesson.cutoff, fixture.low)
    holdout = _score(fixture.holdout, lesson.cutoff, fixture.low)
    verified = replay[0] == replay[1] and holdout[0] == holdout[1]
    return Report(fixture.skill, fixture.specialist, lesson, replay, holdout,
                  "verified" if verified else "failed",
                  "approved" if approval else "pending",
                  lesson if verified and approval else None)


def configure(mode="off"):
    return _Session() if _enabled(mode) else None


class _Session:
    """Single caller. At most one candidate and one approval per registry key."""

    def __init__(self):
        self._now = 0
        self._candidates = {}
        self._approved = {}

    def _advance(self, now):
        if type(now) is not int or not self._now <= now < 2**63:
            raise ValueError("expected nondecreasing UTC seconds")
        self._now = now
        for key, (lesson, _) in tuple(self._candidates.items()):
            if now - lesson.observed_at >= MAX_AGE:
                del self._candidates[key]
                self._approved.pop(key, None)

    def candidates(self, *, now):
        self._advance(now)
        return tuple(lesson for lesson, _ in self._candidates.values())

    def submit(self, lesson, *, now):
        self._advance(now)
        if type(lesson) is not Lesson:
            raise ValueError("expected lesson")
        result = review(mode="synthetic", name=lesson.name, version=lesson.version,
                        scope=lesson.scope, now=now, lesson=lesson)
        key = _key(lesson)
        previous = self._candidates.get(key)
        if previous and lesson.observed_at <= previous[0].observed_at:
            raise ValueError("expected newer lesson")
        self._candidates[key] = lesson, now
        self._approved.pop(key, None)
        return result

    def approve(self, record, *, now):
        self._advance(now)
        if type(record) is not Approval or type(record.lesson) is not Lesson:
            raise ValueError("expected approval")
        lesson = record.lesson
        result = review(mode="synthetic", name=lesson.name, version=lesson.version,
                        scope=lesson.scope, now=now, lesson=lesson, approval=record)
        key = _key(lesson)
        current = self._candidates.get(key)
        if not current or current[0] != lesson or record.at < current[1] or result.guidance is None:
            raise ValueError("expected verified current candidate")
        self._approved[key] = record

    def guidance(self, name, version, scope, *, now):
        self._advance(now)
        key = _key(_select(name, version, scope).skill)
        record = self._approved.get(key)
        if record and record.evaluator != evaluator(*key):
            del self._approved[key]
            return None
        return record.lesson if record else None
