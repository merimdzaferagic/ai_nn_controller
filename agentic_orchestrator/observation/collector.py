"""Collects samples from configured sources and offers the qualified ones to goals.

Everything reported can be displayed. Only a current sample that its source, the
intake and the ledger all accepted can be evidence. Nothing here sends a command.
"""

import asyncio
from collections import Counter
from contextlib import aclosing
from dataclasses import dataclass
import time

from ..goal_lifecycle.goals import _identifier
from .evidence import LIMIT, _bounded, _number
from .intake import Event, Intake
from .metric_ledger import CAPACITY, MetricLedger
from .metrics import MetricObservation, NoSample, _require, _tuple
from .sources import ObservationSource, Selection, SubscribingSource

MAX_SERIES = 1024
MAX_TIMEOUT = 60


@dataclass(frozen=True, slots=True)
class Need:
    """A metric that a goal needs, from any bound source or from one named source."""

    metric: str
    source_id: str | None = None

    def __post_init__(self):
        for value in (self.metric, *(() if self.source_id is None else (self.source_id,))):
            _identifier(value)


@dataclass(frozen=True, slots=True)
class GoalEvidence:
    """Current references for one goal revision, and why any need has none.

    References name raw samples in one environment. They support reasoning only and
    must be checked again before use.
    """

    goal: str
    revision: int
    environment_type: str
    environment_id: str
    checked_at: float
    references: tuple[str, ...] = ()
    missing: tuple[tuple[str, str], ...] = ()

    @property
    def sufficient(self):
        return bool(self.references) and not self.missing


@dataclass(frozen=True, slots=True)
class SourceHealth:
    """How one source's latest reports look, and what became of them all since a resync."""

    state: str
    reason: str
    outcomes: tuple[tuple[str, int], ...] = ()


@dataclass(slots=True)
class _Series:
    shown: MetricObservation | NoSample
    evidence: str | None = None
    reason: str = "no-sample"
    newest: float = -1


class Collector:
    """One event loop and one environment. Trusted setup supplies the sources.

    A sample measured before this object existed, or before the last resync(), is
    never evidence. So a restart cannot bring back a sample that was revoked.
    """

    def __init__(self, environment_type, environment_id, sources, clock=time.time, *,
                 records=CAPACITY, pending=LIMIT, reads=4, timeout=10):
        self._ledger = MetricLedger(environment_type, environment_id, clock, capacity=records)
        self._scope = environment_type, environment_id
        self._clock = clock
        self._pending = _bounded(pending)
        self._reads = _bounded(reads, LIMIT)
        _require(_number(timeout) and 0 < timeout <= MAX_TIMEOUT, "invalid timeout")
        self._timeout = timeout
        sources = tuple(sources)
        _require(len(sources) <= LIMIT
                 and all(isinstance(s, ObservationSource) for s in sources), "invalid sources")
        self._sources, self._keys = {}, {}
        for item in sources:
            source = item.source
            _require((source.environment_type, source.environment_id) == self._scope
                     and source.source_id not in self._sources, "source outside this environment")
            self._sources[source.source_id] = item
            if source.trusted_time:
                self._keys[source.source_id] = self._ledger.bind(source)
        self.resync()

    def resync(self):
        """Forget every current sample and revocation. Only newer samples count again."""
        self.intake = Intake(self._clock, limit=self._pending)
        self._since = self._clock()
        self._series = {}
        self._revoked = set()
        self._outcomes = {key: Counter() for key in self._sources}

    # Reports

    def accept(self, source_id, record):
        """Take one report from a bound source and return what became of it."""
        _require(type(record) in (MetricObservation, NoSample), "expected a report")
        result = self._take(self._sources[source_id].source, record)
        self._outcomes[source_id][result] += 1
        return result

    def _take(self, source, record):
        sample = type(record) is MetricObservation
        try:
            if sample:
                record.validate()
            source.metric(record.metric)
            _require(record.source_id == source.source_id
                     and record.place in source.resources, "wrong source")
        except ValueError:
            return "refused"
        if not sample and record.reason == "busy":
            return "busy"
        # Derived samples are kept apart, so they never stand in for a raw one.
        key = ((*record.series, record.transformation) if sample
               else (record.source_id, record.metric, record.place, (), None))
        known = self._series.get(key)
        if known is None:
            if len(self._series) == MAX_SERIES:
                return "full"
            known = self._series[key] = _Series(record)
        if not sample:
            for other, state in self._series.items():  # every label of the metric there
                if other[:3] == key[:3]:
                    state.shown, state.evidence, state.reason = record, None, record.reason
            return "absent"
        try:
            record.conform(source, self._clock())
        except ValueError:
            known.evidence, known.reason = None, "refused"
            return "refused"
        if source.source_id not in self._keys:
            known.shown, known.reason = record, "untrusted-time"
            return "displayed"
        return self._qualify(record, known)

    def _qualify(self, record, known):
        stored = self._ledger.find(record.observation_id)
        same = stored and (stored.series, stored.value, stored.measured_at) == (
            record.series, record.value, record.measured_at)
        if stored and not same:
            for state in self._series.values():
                if state.evidence == record.observation_id:
                    self._conflict(stored, state)
            return self._conflict(record, known)
        if record.measured_at < known.newest:
            return "out-of-order"
        if record.measured_at < self._since:
            known.shown, known.evidence, known.reason = record, None, "superseded"
            return known.reason
        if not stored and record.measured_at == known.newest:
            return self._conflict(record, known)
        if stored and known.reason == "conflict":
            return "conflict"
        known.shown, known.evidence = record, None
        if self.intake.degraded or (record.source_id, record.resource) in self._revoked:
            known.reason = "withheld"
            return known.reason
        if not stored:
            try:
                self._ledger.append(self._keys[record.source_id], record)
            except ValueError as exc:
                known.reason = "ledger-full" if str(exc) == "ledger full" else "refused"
                return known.reason
        known.newest = record.measured_at
        if not record.raw:
            known.reason = "derived"
            return known.reason
        known.evidence, known.reason = record.observation_id, "current"
        queued = self.intake.offer(Event(
            "telemetry", record.source_id, record.environment_id, record.resource,
            record.measured_at, sample=record))
        if queued == "full":  # Still evidence, but nobody waiting is told.
            return "not-queued"
        return "duplicate" if stored else "accepted"

    @staticmethod
    def _conflict(record, known):
        """Different samples claim one identity or one moment. Trust only a newer one."""
        known.shown, known.evidence, known.reason = record, None, "conflict"
        known.newest = max(known.newest, record.measured_at)
        return "conflict"

    # Collection

    async def refresh(self, selection=Selection(), only=None):
        """Read every source once, or only the named ones, a few at a time.

        One failure stays its own.
        """
        limit = asyncio.Semaphore(self._reads)

        async def read(source_id, item):
            async with limit:
                try:
                    records = await asyncio.wait_for(item.read(selection), self._timeout)
                    _require(type(records) is tuple and len(records) <= MAX_SERIES, "unbounded")
                    for record in records:
                        self.accept(source_id, record)
                except TimeoutError:
                    self._lost(source_id, "timeout")
                except Exception:  # noqa: BLE001 - fail closed across a source boundary
                    self._lost(source_id, "failed")

        await asyncio.gather(*(read(*pair) for pair in self._chosen(only)))

    async def follow(self, selection=Selection(), only=None):
        """Follow every source that can be, or only the named ones.

        Returns when all of them have ended.
        """
        async def follow(source_id, item):
            reason = "ended"
            try:
                async with aclosing(item.subscribe(selection)) as stream:
                    async for record in stream:
                        self.accept(source_id, record)
            except Exception:  # noqa: BLE001 - fail closed across a source boundary
                reason = "failed"
            self._lost(source_id, reason)

        await asyncio.gather(*(follow(*pair) for pair in self._chosen(only)
                               if isinstance(pair[1], SubscribingSource)))

    @property
    def environment(self):
        return self._scope[1]

    @property
    def sources(self):
        return tuple(self._sources)

    @property
    def followed(self):
        """The sources that follow() can follow."""
        return tuple(k for k, item in self._sources.items() if isinstance(item, SubscribingSource))

    def accepted(self, source_id):
        """Count the new samples of a source that became evidence since the last resync."""
        return self._outcomes[source_id]["accepted"]

    def _chosen(self, only):
        return [(k, item) for k, item in self._sources.items() if only is None or k in only]

    def _lost(self, source_id, reason):
        now, source = self._clock(), self._sources[source_id].source
        for metric in source.metrics:
            for place in source.resources:
                self.accept(source_id, NoSample("unavailable", source_id, metric.key, place,
                                                reason, now))

    async def close(self):
        """Close every source, even if one fails."""
        await asyncio.gather(*(item.close() for item in self._sources.values()),
                             return_exceptions=True)

    # Withdrawal

    def revoke(self, source_id, resource, kind="revoked"):
        """Withdraw a source's evidence for one resource until resync()."""
        source = self._sources[source_id].source
        _require(resource in {place.resource for place in source.resources}
                 and kind in ("cancelled", "revoked", "expired"), "invalid revocation")
        self._revoked.add((source_id, resource))
        for (owner, _, place, *_), known in self._series.items():
            if (owner, place.resource) == (source_id, resource):
                known.evidence, known.reason = None, "withheld"
        return self.intake.offer(Event(kind, source_id, self._scope[1], resource, self._clock()))

    # Results

    @property
    def shown(self):
        """The latest report of every series, for display only."""
        return tuple(known.shown for known in self._series.values())

    def health(self, source_id):
        mine = [known.shown for key, known in self._series.items() if key[0] == source_id]
        down = [s.reason for s in mine if type(s) is NoSample and s.status == "unavailable"]
        state = ("unavailable", down[0]) if down else ("ready", "reporting") if mine else (
            "unknown", "not-read")
        return SourceHealth(*state, tuple(sorted(self._outcomes[source_id].items())))

    def current(self, observation_id):
        """Return a sample while it is evidence, else None."""
        record = self._ledger.current(observation_id)
        if record is None or self.intake.degraded or self._scope[0] == "twin":
            return None
        known = self._series.get((*record.series, None))
        return record if known and known.evidence == observation_id else None

    def evidence(self, book, goal_id, needs):
        """Return references for a goal's own resource, or why each need has none."""
        _tuple(needs, Need, LIMIT, 1)
        view, now = book.inspect(goal_id), self._clock()
        goal, references, missing = view.goal, {}, []
        valid = (view.preferred_id == goal_id  # so it is also active and not withdrawn
                 and goal.created_at.timestamp() <= now < goal.expires_at.timestamp())
        for need in needs:
            if not valid:
                found, reason = (), "goal"
            elif goal.environment != self._scope[1]:
                found, reason = (), "environment"
            elif self._scope[0] == "twin":
                found, reason = (), "twin"
            elif self.intake.degraded:
                found, reason = (), "degraded"
            else:
                found, reason = self._find(need, goal, now)
            references.update(dict.fromkeys(found))
            if not found:
                missing.append((need.metric, reason))
        return GoalEvidence(goal_id, view.revision, *self._scope, now, tuple(references),
                            tuple(missing))

    def _find(self, need, goal, now):
        newest, reason = {}, "undeclared"
        for (source_id, metric, place, labels, derived), known in self._series.items():
            if (metric != need.metric or place.resource != goal.resource_id or derived
                    or need.source_id not in (None, source_id)):
                continue
            record = known.evidence and self.current(known.evidence)
            if not record:
                reason = "expired" if known.evidence else known.reason
            elif now - record.measured_at >= goal.freshness_seconds:
                reason = "too-old"
            else:  # Two apps may show one node's metric at different moments.
                meter = labels, source_id, place.node
                if meter not in newest or record.measured_at > newest[meter].measured_at:
                    newest[meter] = record
        values = {}
        for (labels, *_), record in newest.items():
            values.setdefault(labels, []).append(record.value)
        if any(value != group[0] for group in values.values() for value in group):
            return (), "conflict"
        return tuple(record.observation_id for record in newest.values()), reason
