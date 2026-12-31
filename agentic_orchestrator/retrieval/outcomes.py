"""What was carried out after a suggestion, and what independent readings showed afterwards.

    suggestion -> somebody reports it as done -> observation window -> readings -> outcome

The journal decides which reading counts and whether the expected values were seen. This adds what
was known when the suggestion was made. A report alone is never an outcome, and an outcome never
says what caused it. Everything here is for display and for later reviews. Nothing sends anything.
"""

from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
import hashlib
import json
from threading import RLock
import time

from ..observation.metrics import _environment, _require
from .journal import NAMESPACE as JOURNAL
from .journal import Expect, Journal, Receipt, Run

NAMESPACE = "agentic_orchestrator.outcomes"
SCHEMA = 1
OUTCOMES = "success", "failure", "partial", "unknown"
CHECKS = {"satisfied": "success", "failed": "failure", "partial": "partial", "unknown": "unknown"}
MAX_TRIALS = 256
MAX_TEXT = 512
KEEP = 90 * 86400
SAMPLES = 16    # readings of one window that are written down, besides the last one


@dataclass(frozen=True, slots=True)
class Trial:
    """One suggestion that was carried out. candidate is its document, and the other facts are of the same moment."""

    candidate: dict
    resource: str
    before: dict       # {metric: value}
    expect: tuple      # (metric, unit, low, high)
    decisions: dict    # {stage: how it decided and what it said}
    context: str | None    # digest of what was known about the network
    applied: dict | None = None    # at, by and the receipt, if there is one
    until: float | None = None     # end of the observation
    after: dict | None = None      # the newest reading that counts, by metric
    check: str | None = None       # what the readings show
    doubts: tuple = ()
    opinion: dict | None = None    # of a model
    outcome: str | None = None
    by: str | None = None
    said: dict | None = None       # by a person
    ended: str | None = None

    @property
    def id(self):
        return self.candidate["id"]

    @property
    def goal(self):
        return self.candidate["goal"]

    @property
    def what(self):
        """Identify what was done, like Candidate.what."""
        c = self.candidate
        return c["controller"], c["operation"], c["node"], json.dumps(c["values"], sort_keys=True)

    @property
    def state(self):
        if self.ended:
            return self.ended
        return "judged" if self.outcome else "observing" if self.check is None else "waiting"

    def document(self):
        return json.loads(json.dumps(asdict(self))) | {
            "state": self.state, "revision": self.candidate["revision"], "evidence": list(self.candidate["evidence"]), "cause": "unconfirmed"}

    def tell(self, now):
        """Return what a model may know. The words of people are not among it."""
        return {"operation": self.candidate["operation"], "values": self.candidate["values"],
                "expected": [{"metric": m, "low": low, "high": high} for m, _, low, high in self.expect],
                "before": self.before, "after": self.after, "outcome": self.outcome, "by": self.by, "cause": "unconfirmed",
                "doubts": list(self.doubts), "age_seconds": round(now - self.applied["at"], 1)}


class _Memory:
    def __init__(self):
        self._rows = []

    def transaction(self):
        return nullcontext()

    def read(self, query):
        return self._rows

    def write(self, key, value, tags=None):
        self._rows = [value]


class _Inside:
    """The place of the journal in the file of this book, so that one write covers both."""

    def __init__(self):
        self.payload = None

    def transaction(self):
        return nullcontext()

    def read(self, query):
        _require(query == JOURNAL, "unknown namespace")
        return [] if self.payload is None else [self.payload]

    def write(self, key, value, tags=None):
        self.payload = value


class OutcomeBook:
    """Bounded trials of one environment. Every change is stored before it is returned."""

    def __init__(self, environment, store=None, *, window, clock=time.time):
        _environment(*environment)
        self._environment, self._store = list(environment), store or _Memory()
        self._window, self._clock, self._lock = window, clock, RLock()
        self._trials, self._inside = {}, _Inside()
        with self._transaction():
            pass    # refuse an unusable store before anything relies on it

    @contextmanager
    def _transaction(self):
        with self._lock:
            before = self._trials
            try:
                with self._store.transaction():
                    rows = self._store.read(NAMESPACE)
                    self._restore(*rows)
                    now = self._clock()
                    yield now
                    kept = [t for t in self._trials.values() if now - t.applied["at"] < KEEP][-MAX_TRIALS:]
                    gone = self._trials.keys() - {t.id for t in kept}
                    self._trials = {t.id: t for t in kept}
                    if gone:
                        self._journal.delete(*gone)
                    current = self._payload()
                    if rows != [current]:
                        self._store.write(NAMESPACE, current)
            except BaseException:
                self._trials = before
                raise

    def _payload(self):
        return json.loads(json.dumps({"schema": SCHEMA, "environment": self._environment, "journal": self._inside.payload,
                                      "trials": [asdict(t) for t in self._trials.values()]}, allow_nan=False))

    def _restore(self, payload=None):
        try:
            if payload is not None:
                _require(payload.keys() == {"schema", "environment", "journal", "trials"} and payload["schema"] == SCHEMA, "invalid outcomes")
                _require(payload["environment"] == self._environment, "another environment")
                _require(len(payload["trials"]) <= MAX_TRIALS, "invalid outcomes")
            self._inside.payload = payload and payload["journal"]
            found = [Trial(**row | {"expect": tuple(map(tuple, row["expect"])), "doubts": tuple(row["doubts"])})
                     for row in (payload["trials"] if payload else ())]
            _require(all(t.applied and t.until and t.outcome in (None, *OUTCOMES) for t in found), "invalid outcomes")
            self._trials = {t.id: t for t in found}
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError("invalid outcomes") from exc
        self._journal = Journal(self._inside, clock=self._clock, runs=MAX_TRIALS + 1, keep=KEEP + 86400)

    def _change(self, trial, **changes):
        self._trials[trial.id] = found = replace(trial, **changes)
        return found

    # Reading

    def all(self):
        """Return the trials, newest first."""
        with self._lock:
            return tuple(reversed(self._trials.values()))

    def find(self, key):
        return self._trials.get(key)

    # Changes

    def report(self, trial, by, at, receipt, environment):
        """Start the observation. by says who did it. Return the trial, or raise ValueError with a reason. The same report again changes nothing."""
        with self._transaction() as now:
            _require(by == "orchestrator" or by.startswith("operator:"), "invalid reporter")    # its own word is no reading
            known = self._trials.get(trial.id)
            applied = {"at": now if at is None else at, "by": by, "receipt": receipt}
            if known:
                _require(known.applied["receipt"] == receipt and at in (None, known.applied["at"]), "conflict")
                return known
            issued = trial.candidate["issued_at"]
            _require(issued <= applied["at"] <= now and applied["at"] < trial.candidate["valid_until"], "wrong-time")
            until = applied["at"] + self._window
            self._journal.open(Run(
                trial.id, trial.id, trial.goal, trial.candidate["revision"], *environment, trial.resource, "draft", None,
                tuple(trial.candidate["evidence"]), issued, until, tuple(Expect(*row) for row in trial.expect)))
            reference = "report:" + hashlib.sha256(json.dumps([trial.id, receipt]).encode()).hexdigest()
            self._journal.receive(trial.id, Receipt(reference, by, by.partition(":")[0], trial.id, applied["at"], True))
            return self._change(trial, applied=applied, until=until)

    def confirm(self, key, receipt):
        """Add the receipt that came with the answer. It says nothing about the outcome."""
        with self._transaction():
            trial = self._trials[key]
            return self._change(trial, applied=trial.applied | {"receipt": receipt})

    def observe(self, key, readings):
        """Give the journal new readings of one trial. It refuses what is late, stale, derived or about something else."""
        with self._transaction():
            return [self._journal.observe(key, reading, key) for reading in readings]

    def conclude(self, key, doubts):
        """End the observation and return the trial with what the readings show."""
        with self._transaction():
            trial = self._trials[key]
            entry = next(e for e in self._journal.entries() if e.run.run == key)
            after = {metric: seen.value for metric, seen in sorted(entry.decisive().items())}
            return self._change(trial, after=after, check=CHECKS[entry.state], doubts=tuple(doubts))

    def judge(self, key, outcome, by, opinion=None):
        with self._transaction():
            trial = self._trials[key]
            if trial.said or trial.ended:    # a person was faster
                return self._change(trial, opinion=opinion)
            return self._change(trial, outcome=outcome, by=by, opinion=opinion)

    def say(self, key, outcome, who, text):
        """Take the word of a person. It counts more than any other one, and what was measured stays beside it."""
        _require(outcome in OUTCOMES and (text is None or type(text) is str and 0 < len(text) <= MAX_TEXT), "invalid request")
        with self._transaction() as now:
            trial, by = self._trials[key], f"operator:{who}"
            if trial.said and (trial.said["outcome"], trial.said["by"], trial.said["text"]) == (outcome, by, text):
                return trial
            return self._change(trial, outcome=outcome, by=by, said={"outcome": outcome, "by": by, "text": text, "at": now})

    def cancel(self, key):
        with self._transaction():
            trial = self._trials[key]
            return trial if trial.ended or trial.outcome else self._change(trial, ended="cancelled")
