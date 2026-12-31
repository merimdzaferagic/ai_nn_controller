"""Local read-only inspection of goals and observations."""

import asyncio
from dataclasses import asdict
import json
import os
import signal

from ..goal_lifecycle.goals import _identifier  # noqa: F401 - kept for earlier imports
from .evidence import Evidence, Ledger, LIMIT, MAX_AGE, _number  # noqa: F401 - as above
from .intake import Event, Intake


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


class InspectionServer:
    """One local listener. Each connection gets a snapshot and no input is read."""

    def __init__(self, book, synthetic, reviews=None, context=None, about=None):
        self._book = book
        self._synthetic = synthetic
        self._reviews = reviews
        self._context = context
        self._about = about
        self._intake = Intake()
        self._stopped = asyncio.Event()

    async def _reply(self, reader, writer):
        try:
            doc = snapshot(self._book, self._intake)
            if self._reviews:
                doc["reviews"] = self._reviews()
            if self._context:
                doc["context"] = self._context()
            if self._about:
                doc["service"] = self._about()
            writer.write(json.dumps(doc).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), 1)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()

    async def run(self):
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._stopped.set)
        address = f"\0agentic_orchestrator.inspection.{os.getpid()}"
        async with await asyncio.start_unix_server(self._reply, address, backlog=4):
            async with asyncio.TaskGroup() as group:
                workers = []
                if self._synthetic:
                    workers = [group.create_task(_poll(self._intake)),
                               group.create_task(_consume(self._intake))]
                print("Agentic Orchestrator running (observe-only)", flush=True)
                await self._stopped.wait()
                for worker in workers:
                    worker.cancel()


async def serve(book, synthetic, reviews=None, context=None, about=None):
    await InspectionServer(book, synthetic, reviews, context, about).run()
