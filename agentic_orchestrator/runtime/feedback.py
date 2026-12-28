"""Writes the results of the review loop to an outcome journal."""

import time
from uuid import uuid4

from ..goal_lifecycle.goals import _identifier
from ..goal_lifecycle.storage import FileStore
from ..observation.evidence import LIMIT
from ..observation.metrics import _require
from ..retrieval.journal import NAMESPACE, STATES, Expect, Journal, Run, Used
from ..retrieval.memory import _absolute

_KINDS = {"skill": ("skill", "skill"), "simulation": ("twin", "twin")}


class Feedback:
    """The loop only opens runs. Receipts and later readings come from trusted code."""

    def __init__(self, journal, *, expect=None, window=60, clock=time.time):
        self.journal = journal
        self._expect, self._window, self._clock = expect or {}, window, clock
        self._failures = 0
        self._summary = None
        self._summarize()

    def _summarize(self):
        entries = self.journal.entries()
        states = [e.state for e in entries]
        self._summary = {"runs": len(entries), "states": {s: states.count(s) for s in STATES}}

    def status(self):
        try:
            self._summarize()
        except (OSError, ValueError):
            return {**self._summary, "available": False, "failures": self._failures}
        return {**self._summary, "available": True, "failures": self._failures}

    def review(self, review, decision, notes, record):
        """Return the ID of the new run, or None if it could not be written."""
        now = self._clock()
        candidate = record["candidate"] if record else None
        key = candidate["id"] if candidate else uuid4().hex
        try:
            resource, = {r.resource for r in review.readings}
            self.journal.open(Run(
                key, key, review.goal, review.revision, review.environment_type,
                review.environment_id, resource, decision, record["verdict"] if record else None,
                tuple(r.observation_id for r in review.readings), now, now + self._window,
                self._expect.get(resource, ()), self._used(notes, record)))
        except (OSError, TypeError, ValueError):
            self._failures += 1
            return None
        return key

    @staticmethod
    def _used(notes, record):
        found = []
        if record and record["rule"]:
            found.append(Used("rule", record["policy"], record["rule"]))
        for note in notes:
            if note.reason == "noted" and note.kind in _KINDS:
                kind, name = _KINDS[note.kind]
                found.append(Used(kind, note.details[name], note.details["version"]))
        return tuple(dict.fromkeys(found))[:LIMIT]


def feedback(document, clock=time.time):
    """Build it from decoded trusted configuration. Without a path it stays in memory."""
    _require(type(document) is dict, "invalid journal configuration")
    options = dict(document)
    path, expect, window = (options.pop(k, d) for k, d in (
        ("path", None), ("expect", {}), ("window", 60)))
    _require(type(expect) is dict and all(type(v) is list for v in expect.values()),
             "invalid expectations")
    for resource in expect:
        _identifier(resource)
    expect = {k: tuple(Expect(**e) for e in v) for k, v in expect.items()}
    # A window or a list of expectations that no run could have is refused now.
    for items in (*expect.values(), ()):
        Run("r", "r", "g", 1, "synthetic", "e", "r", "review", None, (), 0, window, items)
    store = None if path is None else FileStore(_absolute(path), name="journal.json",
                                               namespace=NAMESPACE)
    return Feedback(Journal(store, clock=clock, **options), expect=expect, window=window,
                    clock=clock)
