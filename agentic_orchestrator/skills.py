"""One offline workflow review. No registry, dispatch or operational policy."""

from dataclasses import dataclass

from .evidence import MAX_AGE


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

# Independent fixture labels. No caller-supplied cases, expected answers or scores.
_REPLAY = ((2, False), (8, True))
_HOLDOUT = ((3, False), (4, False), (5, True), (7, True))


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


def _matches(name, version, scope):
    return (type(name) is type(version) is type(scope) is str
            and (name, version, scope) == (SKILL.name, SKILL.version, SKILL.scope))


def _valid(item, now):
    return (type(item) is Lesson and _matches(item.name, item.version, item.scope)
            and type(item.provenance) is str and item.provenance == SKILL.provenance
            and type(item.observed_at) is int and 0 <= item.observed_at <= now
            and now - item.observed_at < MAX_AGE
            and type(item.cutoff) is int and 1 <= item.cutoff <= 10)


def _score(cases, cutoff):
    return sum((gain >= cutoff) == label for gain, label in cases), len(cases)


def review(*, mode="off", name=None, version=None, scope=None, now=None,
           lesson=None, approval=None) -> Report | None:
    """Explicit local client call. Trust the caller's UTC seconds and separate review input."""
    if type(mode) is not str or mode not in ("off", "synthetic"):
        raise ValueError("invalid review mode")
    if mode == "off":
        return None
    if not _matches(name, version, scope):
        raise ValueError("unknown workflow, version or scope")
    if type(now) is not int or not 0 <= now < 2**63 or not _valid(lesson, now):
        raise ValueError("invalid or stale lesson")
    if approval is not None and not (
        type(approval) is Approval and type(approval.reviewer) is str
        and approval.reviewer == "reviewer" and type(approval.at) is int
        and lesson.observed_at <= approval.at <= now
        and _valid(approval.lesson, now) and approval.lesson == lesson
    ):
        raise ValueError("invalid review record")

    replay = _score(_REPLAY, lesson.cutoff)
    holdout = _score(_HOLDOUT, lesson.cutoff)
    verified = replay[0] == replay[1] and holdout[0] == holdout[1]
    return Report(SKILL, SPECIALIST, lesson, replay, holdout,
                  "verified" if verified else "failed",
                  "approved" if approval else "pending",
                  lesson if verified and approval else None)
