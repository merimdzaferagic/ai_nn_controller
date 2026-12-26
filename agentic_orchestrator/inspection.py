"""Bounded, process-local observations. No commands or goal transactions."""

import asyncio
from collections import deque
from dataclasses import asdict, dataclass
import json
import os
import signal
import time

from .evidence import Evidence, Ledger, LIMIT, MAX_AGE, _number
from .goals import _identifier


@dataclass(frozen=True, slots=True)
class Event:
    kind: str
    source: str
    environment: str
    identity: str
    observed_at: float
    gain: float | None = None
    evidence: Evidence | None = None

    @property
    def scope(self):
        return self.source, self.environment, self.identity

    def fresh(self, now):
        return (0 <= now - self.observed_at < MAX_AGE
                and (self.evidence is None or now < self.evidence.valid_until))

    def validate(self, now):
        for value in self.scope:
            _identifier(value)
        if not _number(self.observed_at) or not 0 <= self.observed_at <= now:
            raise ValueError("invalid event time")
        if self.kind == "telemetry" and _number(self.gain):
            return
        if self.kind in ("cancelled", "revoked", "expired") and self.gain is None:
            return
        raise ValueError("invalid event")


class Intake:
    """Single event loop. Reserve separate space for terminal notifications."""

    def __init__(self, clock=time.time):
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
            if len(self._critical) == LIMIT or (
                key not in self._blocked and len(self._blocked) == LIMIT
            ):
                self.degraded = True
                self._queued.clear()
                return "degraded"
            self._blocked.add(key)
            self._queued.pop(key, None)
            self._critical.append(event)
            self._ready.set()
            return "queued"

        if self.degraded or key in self._blocked:
            return "withheld"
        if not event.fresh(now):
            return "stale"
        previous = self._queued.get(key) or self._latest.get(key)
        if previous and event.observed_at <= previous.observed_at:
            return "duplicate" if previous == event else "stale"
        if key not in self._queued and len(self._queued) == LIMIT:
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
            if key not in self._latest and len(self._latest) == LIMIT:
                del self._latest[next(iter(self._latest))]
            self._latest[key] = self.last = event
            return event
        return None


def snapshot(book, intake):
    now = intake.clock()
    goals = []
    truncated = False
    # GoalBook.inspect() can persist expiry. Only project immutable local records.
    if book is not None:
        with book._lock:
            for record in book._records.values():
                if len(goals) == LIMIT:
                    truncated = True
                    break
                goal = record.goal
                reason = record.terminal_reason
                if not reason and now >= goal.expires_at.timestamp():
                    reason = "expired"
                goals.append(dict(
                    id=goal.record_id, revision=record.revision, source=goal.source,
                    environment=goal.environment, resource=goal.resource_id,
                    state="withdrawn" if reason else goal.state, reason=reason,
                    created_at=goal.created_at.isoformat(), expires_at=goal.expires_at.isoformat(),
                ))
    event = intake.last
    status = intake.status
    if intake.degraded:
        status = "resynchronization required"
    elif event and event.kind == "telemetry" and not event.fresh(now):
        status = "stale"
    last_event = asdict(event) if event else None
    if last_event:
        last_event.pop("evidence")
    record = None
    if (event and event.evidence and intake.ledger and not intake.degraded
            and event.scope not in intake._blocked and status == "observed"):
        record = intake.ledger.current(event.evidence.source_ref)
    return dict(mode="observe-only", goals=goals, decision_id=None, recommendation=None,
                goals_truncated=truncated, pending=intake.pending,
                degraded=intake.degraded, reason=status, last_event=last_event,
                evidence=asdict(record) if record else None)


async def _poll(intake):
    from .mcp import FIXTURE, SOURCE, read

    intake.ledger = Ledger("synthetic", FIXTURE, intake.clock)
    credential = intake.ledger.bind(SOURCE, "measurement")

    # One outstanding read, no accumulating timers or background retries.
    while True:
        event = await read()
        intake.status = "unavailable"
        if event is not None:
            try:
                intake.ledger.append(credential, event.evidence)
                intake.status = intake.offer(event)
            except ValueError:
                intake.status = "invalid"

        await asyncio.sleep(2)


async def _consume(intake):
    while True:
        event = await intake.receive()
        intake.status = "observed" if event.kind == "telemetry" else event.kind


async def serve(book, synthetic):
    intake = Intake()
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)

    async def inspect(reader, writer):
        try:
            writer.write(json.dumps(snapshot(book, intake)).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), 1)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()

    address = f"\0agentic_orchestrator.inspection.{os.getpid()}"
    async with await asyncio.start_unix_server(inspect, address, backlog=4):
        async with asyncio.TaskGroup() as group:
            workers = []
            if synthetic:
                workers = [group.create_task(_poll(intake)), group.create_task(_consume(intake))]
            print("Agentic Orchestrator running (observe-only)", flush=True)
            await stopped.wait()
            for worker in workers:
                worker.cancel()
