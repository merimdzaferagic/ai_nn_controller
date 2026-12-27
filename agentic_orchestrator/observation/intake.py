"""Bounded, process-local event intake. No commands or goal transactions."""

import asyncio
from collections import deque
from dataclasses import dataclass
import time

from ..goal_lifecycle.goals import _identifier
from .evidence import Evidence, LIMIT, MAX_AGE, _bounded, _number
from .metrics import MetricObservation


@dataclass(frozen=True, slots=True)
class Event:
    kind: str
    source: str
    environment: str
    identity: str
    observed_at: float
    gain: float | None = None
    evidence: Evidence | None = None
    sample: MetricObservation | None = None

    @property
    def scope(self):
        return self.source, self.environment, self.identity

    @property
    def series(self):
        """What newer telemetry replaces. Terminal events block the whole scope."""
        return self.scope if self.sample is None else (*self.scope, *self.sample.series)

    def fresh(self, now):
        if self.sample is not None:
            return self.observed_at <= now < self.sample.valid_until
        return (0 <= now - self.observed_at < MAX_AGE
                and (self.evidence is None or now < self.evidence.valid_until))

    def validate(self, now):
        for value in self.scope:
            _identifier(value)
        if not _number(self.observed_at) or not 0 <= self.observed_at <= now:
            raise ValueError("invalid event time")
        if self.sample is not None:
            sample = self.sample
            if (type(sample) is not MetricObservation or self.kind != "telemetry"
                    or self.gain is not None or self.evidence is not None
                    or self.scope != (sample.source_id, sample.environment_id, sample.resource)
                    or self.observed_at != sample.measured_at):
                raise ValueError("invalid sample event")
            return
        if self.kind == "telemetry" and _number(self.gain):
            return
        if self.kind in ("cancelled", "revoked", "expired") and self.gain is None:
            return
        raise ValueError("invalid event")


class Intake:
    """Single event loop. Reserve separate space for terminal notifications."""

    def __init__(self, clock=time.time, *, limit=LIMIT):
        self._limit = _bounded(limit)
        self.clock = clock
        self.ledger = None
        self._ready = asyncio.Event()
        self._queued = {}
        self._critical = deque()
        self._blocked = set()
        self._latest = {}
        self.degraded = False
        self.last = None
        self.status = "idle"

    @property
    def pending(self):
        return len(self._queued) + len(self._critical)

    def offer(self, event):
        if type(event) is not Event:
            raise ValueError("expected event")
        now = self.clock()
        event.validate(now)
        key = event.scope
        if event.kind != "telemetry":
            if event in self._critical:
                return "duplicate"
            if len(self._critical) == self._limit or (
                key not in self._blocked and len(self._blocked) == self._limit
            ):
                self.degraded = True
                self._queued.clear()
                return "degraded"
            self._blocked.add(key)
            self._queued = {k: e for k, e in self._queued.items() if e.scope != key}
            self._critical.append(event)
            self._ready.set()
            return "queued"

        if self.degraded or key in self._blocked:
            return "withheld"
        if not event.fresh(now):
            return "stale"
        key = event.series
        previous = self._queued.get(key) or self._latest.get(key)
        if previous and event.observed_at <= previous.observed_at:
            return "duplicate" if previous == event else "stale"
        if key not in self._queued and len(self._queued) == self._limit:
            return "full"
        result = "coalesced" if key in self._queued else "queued"
        self._queued[key] = event
        self._ready.set()
        return result

    async def receive(self):
        while True:
            event = self.take()
            if event is not None:
                return event
            self._ready.clear()
            await self._ready.wait()

    def take(self):
        if self._critical:
            self.last = self._critical.popleft()
            return self.last
        while self._queued:
            key = next(iter(self._queued))
            event = self._queued.pop(key)
            if not event.fresh(self.clock()):
                continue
            if key not in self._latest and len(self._latest) == self._limit:
                del self._latest[next(iter(self._latest))]
            self._latest[key] = self.last = event
            return event
        return None
