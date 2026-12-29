"""Links what a turn knew and recommended to what was seen afterwards.

The journal stays the only place that says how a decision ended, and only independent readings
decide that. This adds the context version, the recommendation, the skills that an answer relied on
and what an operator chose. Lessons are counts, and suggestions wait for a person. Even an accepted
one changes no profile, policy or permission: somebody has to edit the profile and approve it again.
"""

from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from threading import RLock
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import LIMIT, _number
from ..observation.metrics import _environment, _pairs, _require, _tuple
from ..reasoning.context_reasoner import ContextAdvice
from ..retrieval.journal import MAX_KEEP, MAX_RUNS, Journal
from ..retrieval.journal import references as recent
from .action_planning import Recommendation
from .contracts import TERMS, Claim, Gap, Meaning, Snapshot, canonical
from .refresh import _closure, _content
from .storage import FEEDBACK, ContextStore, MemoryStore

SCHEMA = 1
APART = 300    # seconds between a turn and the record of its decision
MAX_SUGGESTIONS = 256
CHOICES = "approved", "rejected"
ORIGINS = "person", "model"
RULINGS = "accept", "reject"


def _digest(value):
    return sha256(canonical(value).encode()).hexdigest()


def _stand(found, refs):
    """Identify the content of these records, what they need and what is said of them, without times."""
    return _digest([[key, row and _content(row)] for key, row in sorted(_closure(found, refs).items())])


def _version(found, subject):
    """Identify what one record says, without what is said about it. None if it is not there."""
    row = found.find(subject) if found else None
    return None if row is None or type(row) is Gap else _digest(_content(row))


# Records

@dataclass(frozen=True, slots=True)
class Episode:
    """One turn. basis and stand say what it relied on, context is the digest of all that was known."""

    run: str
    goal: str
    revision: int
    resource: str
    node: str
    at: float
    context: str
    generation: int
    basis: tuple[str, ...]
    stand: str
    recommendation: str | None = None
    operation: str | None = None
    sha256: str | None = None
    action: str | None = None    # only if it was linked to a configured action
    skills: tuple[tuple[str, str], ...] = ()
    choice: str | None = None
    by: str | None = None

    def __post_init__(self):
        for value in (self.run, self.goal, self.resource, self.node, self.context, self.stand):
            _identifier(value)
        for value in (self.recommendation, self.operation, self.sha256, self.action, self.by):
            if value is not None:
                _identifier(value)
        _require(all(type(v) is int and v > 0 for v in (self.revision, self.generation)), "invalid number")
        _require(_number(self.at) and self.at >= 0, "invalid time")
        for value in _tuple(self.basis, str, MAX_RUNS, 1):
            _identifier(value)
        for version in _pairs(self.skills).values():
            _identifier(version)
        _require(self.choice in (None, *CHOICES) and (self.choice is None) == (self.by is None), "invalid choice")


@dataclass(frozen=True, slots=True)
class Outcome:
    """An episode with what the journal says now.

    receipt only says that a request arrived. outcome is the state of the journal, "contradictory"
    if sources disagree, or "revoked". stands says whether the context is still the same, or None
    if that was not asked.
    """

    episode: Episode
    verdict: str | None
    receipt: str | None
    outcome: str
    stands: bool | None


@dataclass(frozen=True, slots=True)
class ContextLesson:
    """Counts for one exact version at one node. current says if the context still has it."""

    kind: str
    name: str
    version: str
    node: str
    counts: tuple[tuple[str, int], ...]
    current: bool | None
    status: str = "candidate"


@dataclass(frozen=True, slots=True)
class Suggestion:
    """A correction of what is said about one record in one version. It has no effect by itself."""

    subject: str
    version: str
    term: str
    value: str
    origin: str
    by: str
    runs: tuple[str, ...]
    at: float
    ruling: str | None = None
    reviewer: str | None = None
    ruled_at: float | None = None

    def __post_init__(self):
        # The same rules as for a meaning. The claim is only needed to apply them.
        Meaning(self.subject, self.term, self.value, Claim("suggestion", "inferred", 0, 1))
        _require(self.origin in ORIGINS and (self.origin == "person" or self.term in TERMS), "invalid origin")
        for value in (self.version, self.by, *_tuple(self.runs, str, LIMIT)):
            _identifier(value)
        _require(_number(self.at) and self.at >= 0, "invalid time")
        ruled = self.ruling, self.reviewer, self.ruled_at
        if ruled != (None, None, None):
            _identifier(self.reviewer)
            _require(self.ruling in RULINGS and _number(self.ruled_at) and self.ruled_at >= self.at, "invalid ruling")

    @property
    def id(self):
        return _digest([self.subject, self.version, self.term, self.value, self.origin, self.by, self.runs])


def _judge(entry):
    """Return {(source, metric): whether its newest independent reading was as expected}."""
    found = {}
    for source in {s.source for s in entry.seen}:
        for metric, item in replace(entry, seen=tuple(s for s in entry.seen if s.source == source)).decisive().items():
            wanted = next(e for e in entry.run.expect if e.metric == metric)
            found[source, metric] = wanted.low <= item.value <= wanted.high
    return found


def _disagree(entry):
    """Return the metrics about which sources disagree."""
    judged = _judge(entry)
    return {m for _, m in judged if len({met for (_, metric), met in judged.items() if metric == m}) > 1}


def _outcome(entry):
    if entry.revoked:
        return "revoked"
    return "contradictory" if _disagree(entry) else entry.state


class ContextFeedback:
    """Bounded history of one environment. All callers are trusted, and every change is stored first.

    An episode goes when its run leaves the journal.
    """

    def __init__(self, environment, journal, store=None, *, clock=time.time, episodes=256, keep=7 * 86400):
        _environment(*environment)
        _require(type(journal) is Journal, "expected journal")
        _require(type(episodes) is int and 1 <= episodes <= MAX_RUNS, "invalid number of episodes")
        _require(_number(keep) and 0 < keep <= MAX_KEEP, "invalid retention")
        self._store = MemoryStore() if store is None else store
        _require(isinstance(self._store, ContextStore), "invalid store")
        self._environment, self._journal, self._clock = tuple(environment), journal, clock
        self._limit, self._keep, self._lock = episodes, keep, RLock()
        self._episodes, self._suggestions, self._dropped = {}, {}, 0
        with self._transaction():
            pass    # refuse an unusable store before anything relies on it

    # Storage

    @contextmanager
    def _transaction(self):
        """Work on what the store has now, and yield the runs of the journal. A failure changes nothing."""
        with self._lock:
            before = self._episodes, self._suggestions, self._dropped
            runs = {e.run.run: e for e in self._journal.entries()}    # never while the store is locked
            try:
                with self._store.transaction():
                    rows = self._store.read(FEEDBACK)
                    try:
                        self._restore(*rows)
                    except (AttributeError, KeyError, TypeError, RecursionError, OverflowError) as exc:
                        raise ValueError("invalid feedback") from exc
                    self._prune(runs)
                    yield runs
                    while len(self._episodes) > self._limit:
                        self._drop(next(iter(self._episodes)))
                    current = self._payload()
                    if rows != [current]:
                        self._store.write(FEEDBACK, current)
            except BaseException:
                self._episodes, self._suggestions, self._dropped = before
                raise

    def _prune(self, runs):
        now = self._clock()
        _require(_number(now) and all(e.at <= now for e in self._episodes.values()), "invalid clock")
        for key in [k for k, e in self._episodes.items() if k not in runs or now - e.at >= self._keep]:
            self._drop(key)
        self._suggestions = {k: s for k, s in self._suggestions.items() if now - s.at < self._keep}

    def _drop(self, key):
        del self._episodes[key]
        self._dropped += 1

    def _restore(self, payload=None):
        self._episodes, self._suggestions, self._dropped = {}, {}, 0
        if payload is None:
            return
        _require(type(payload["schema"]) is int and payload["schema"] == SCHEMA, "unsupported version")
        _require(payload["environment"] == list(self._environment), "another environment")
        _require(len(payload["episodes"]) <= MAX_RUNS and len(payload["suggestions"]) <= MAX_SUGGESTIONS,
                 "too much history")
        self._episodes = {e.run: e for e in (Episode(**item | {
            "basis": tuple(item["basis"]), "skills": tuple(map(tuple, item["skills"]))}) for item in payload["episodes"])}
        self._suggestions = {s.id: s for s in (Suggestion(**item | {"runs": tuple(item["runs"])})
                                               for item in payload["suggestions"])}
        self._dropped = payload["dropped"]
        _require(type(self._dropped) is int and self._dropped >= 0, "invalid count")
        _require(payload == self._payload(), "invalid feedback")

    def _payload(self):
        return json.loads(canonical({
            "schema": SCHEMA, "environment": self._environment, "dropped": self._dropped,
            "episodes": [asdict(e) for e in self._episodes.values()],
            "suggestions": [asdict(s) for s in self._suggestions.values()]}))

    # What happened

    def note(self, run, advice, found, recommendation=None):
        """Link a run of the journal to the turn that led to it. found is the context now.

        Return "accepted", or why it does not belong together. Nothing of the provider's words is kept.
        """
        _require(type(advice) is ContextAdvice and (found is None or type(found) is Snapshot),
                 "expected advice and context")
        _require(recommendation is None or type(recommendation) is Recommendation, "expected recommendation")
        if advice.response is None:
            return "no-answer"
        view, review, response = advice.prepared.view, advice.prepared.review, advice.response
        with self._transaction() as runs:
            if run not in runs:
                return "unknown-run"
            about = runs[run].run
            resource = review.readings[0].resource
            turn = view.goal, view.revision, review.environment_type, review.environment_id, resource
            if ((about.goal, about.revision, about.environment_type, about.environment_id, about.resource) != turn
                    or (about.environment_type, about.environment_id) != self._environment
                    or not 0 <= about.at - view.issued_at <= APART
                    or recommendation and (recommendation.goal, recommendation.revision, *recommendation.environment,
                                           recommendation.resource, recommendation.generation) != (*turn, view.generation)):
                return "another-turn"
            if found is None or found.generation != view.generation:
                return "context-changed"
            linked = recommendation is not None and recommendation.status == "linked"
            cited = {item.ref.removeprefix("guidance:") for item in view.items
                     if item.kind == "guidance" and item.id in response.cites}
            episode = Episode(
                run, *turn[:2], resource, dict(view.refs)["n1"], about.at, found.digest, found.generation,
                view.basis, _stand(found, view.basis), recommendation and recommendation.id,
                recommendation and recommendation.operation, recommendation and recommendation.sha256,
                recommendation.action if linked else None, tuple(tuple(ref.split("@", 1)) for ref in sorted(cited)))
            known = self._episodes.get(run)
            if known is not None:
                return "duplicate" if replace(known, choice=None, by=None) == episode else "conflict"
            self._episodes[run] = episode
            return "accepted"

    def decide(self, run, by, choice):
        """Note what an operator chose elsewhere. It approves nothing."""
        _identifier(by)
        _require(choice in CHOICES, "unknown choice")
        with self._transaction():
            known = self._episodes.get(run)
            if known is None:
                return "unknown-run"
            if known.choice is not None:
                return "duplicate" if (known.by, known.choice) == (by, choice) else "conflict"
            self._episodes[run] = replace(known, by=by, choice=choice)
            return "accepted"

    def history(self, found=None, *, about=None):
        """Return what happened, oldest first. about is the reference of a record that a turn relied on."""
        with self._transaction() as runs:
            return tuple(self._told(e, runs[key], found) for key, e in self._episodes.items()
                         if about is None or about in (e.node, e.operation, *e.basis))

    @staticmethod
    def _told(episode, entry, found):
        receipt = entry.receipt and ("accepted" if entry.receipt.accepted else "refused")
        return Outcome(episode, entry.run.verdict, receipt, _outcome(entry),
                       None if found is None else _stand(found, episode.basis) == episode.stand)

    def references(self, book, space, current, *, confidence=1.0):
        """Return a source for Exact, with recent verified outcomes from a context that still stands.

        current returns the context of now, or None. What this returns is history, never evidence.
        """
        read = recent(self._journal, book, space, confidence=confidence)

        def scoped():
            found = current()
            if found is None:
                return ()
            good = {o.episode.run for o in self.history(found) if o.stands and o.outcome in ("satisfied", "failed")}
            return tuple(row for row in read() if row.decision in good)
        return scoped

    # What can be learned

    def lessons(self, found=None):
        """Count verified outcomes for exact versions. An action counts only if it was approved and arrived."""
        counts = {}
        for told in self.history(found):
            episode = told.episode
            if told.outcome in ("unknown", "revoked"):
                continue
            keys = [("skill", name, version, episode.node) for name, version in episode.skills]
            if episode.action and episode.choice == "approved" and told.receipt == "accepted":
                keys.append(("operation", episode.operation, episode.sha256, episode.node))
            for key in keys:
                counts.setdefault(key, Counter())[told.outcome] += 1
        return tuple(ContextLesson(*key, tuple(sorted(count.items())), self._current(found, *key[:3]))
                     for key, count in counts.items())

    @staticmethod
    def _current(found, kind, name, version):
        if found is None or kind != "operation":
            return None
        operation = found.find(name)
        return operation is not None and operation.digest == version

    def quality(self):
        """Return (source, metric, agreed, disagreed) where at least two sources read the same metric."""
        counts = {}
        with self._transaction() as runs:
            entries = [runs[key] for key in self._episodes if not runs[key].revoked]
        for entry in entries:
            judged, bad = _judge(entry), _disagree(entry)
            for source, metric in judged:
                if sum(m == metric for _, m in judged) > 1:
                    counts.setdefault((source, metric), [0, 0])[metric in bad] += 1
        return tuple((*key, *count) for key, count in sorted(counts.items()))

    def suggest(self, found, subject, term, value, *, origin, by, runs=()):
        """Keep a correction for review and return its ID. A model may only suggest plain names."""
        version = _version(found, subject)
        _require(version is not None, "unknown record")
        with self._transaction():
            item = Suggestion(subject, version, term, value, origin, by, runs, self._clock())
            _require(set(runs) <= self._episodes.keys(), "unknown run")
            if item.id not in self._suggestions:
                _require(len(self._suggestions) < MAX_SUGGESTIONS, "too many suggestions")
                self._suggestions[item.id] = item
            return item.id

    def review(self, key, reviewer, ruling, found):
        """Record what a person decided about one suggestion. found is the context now."""
        _identifier(reviewer)
        _require(ruling in RULINGS, "unknown ruling")
        with self._transaction() as runs:
            item = self._suggestions.get(key)
            if item is None:
                return "unknown-suggestion"
            if item.ruling is not None:
                return "already-reviewed"
            if ruling == "accept":
                if _version(found, item.subject) != item.version:
                    return "context-changed"
                if item.origin != "person" and not any(
                        k in self._episodes and _outcome(runs[k]) in ("satisfied", "failed") for k in item.runs):
                    return "unverified"
            self._suggestions[key] = replace(item, ruling=ruling, reviewer=reviewer, ruled_at=self._clock())
            return "accepted"

    def suggestions(self):
        with self._transaction():
            return tuple(self._suggestions.values())

    def corrections(self, found):
        """Return what was accepted for records that are still the same, for whoever edits the profile."""
        return tuple(s for s in self.suggestions()
                     if s.ruling == "accept" and _version(found, s.subject) == s.version)

    # Everything

    def status(self):
        with self._transaction():
            return {"episodes": len(self._episodes), "dropped": self._dropped,
                    "suggestions": sum(s.ruling is None for s in self._suggestions.values())}

    def export(self):
        with self._transaction():
            return canonical(self._payload())

    def delete(self, *runs):
        """Delete these episodes, or everything with all suggestions. The journal keeps its runs."""
        with self._transaction():
            gone = [key for key in (runs or tuple(self._episodes)) if key in self._episodes]
            for key in gone:
                del self._episodes[key]
            if not runs:
                self._suggestions, self._dropped = {}, 0
            return len(gone)
