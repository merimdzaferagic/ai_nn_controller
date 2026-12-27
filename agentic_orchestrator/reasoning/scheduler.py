"""Schedule advisory reasoning steps for the orchestrator.

Only local review requests are queued. This loop has no radio or MAC
scheduling role and cannot allocate network resources or dispatch commands.
"""

import asyncio
import time
from dataclasses import dataclass
from typing import Protocol

from ..observation.evidence import LIMIT, MAX_AGE, Evidence, _number
from ..goal_lifecycle.goals import _identifier
from ..retrieval.memory import Namespace, Query, Reference


@dataclass(frozen=True, slots=True)
class Request:
    goal: str
    revision: int
    trigger: str
    measurement: Evidence
    references: tuple[Reference, ...]
    max_tokens: int = 1


class Adapter(Protocol):
    async def __call__(self, request: Request) -> str: ...


async def mock(request: Request) -> str:
    await asyncio.sleep(0)
    return "review"


@dataclass(frozen=True, slots=True)
class Decision:
    reason: str
    goal: str | None = None
    trigger: str | None = None
    intent: str | None = None


@dataclass
class _Slot:
    revision: int
    sample: Evidence
    anchor: float
    deadline: float | None = None
    last: float | None = None
    armed: bool = True
    spent: int = 0
    cancelled: bool = False


class Scheduler:
    """One bounded session. Retain accounting even on cancellation or revision."""

    def __init__(
        self,
        book,
        ledger,
        space,
        clock=time.time,
        memory=None,
        *,
        adapter: Adapter | None = None,
        capacity=LIMIT,
        tokens=32,
        timeout=1,
        debounce=0.25,
        low=0.5,
        high=1,
    ):
        if not (
            type(capacity) is int
            and 1 <= capacity <= LIMIT
            and type(tokens) is int
            and 0 <= tokens <= 1024
            and all(_number(v) for v in (timeout, debounce, low, high))
            and 0 < timeout <= MAX_AGE
            and 0 < debounce <= MAX_AGE
            and 0 <= low < high
        ):
            raise ValueError("invalid scheduler bounds")
        self._book, self._clock, self._memory = book, clock, memory
        self._adapter, self._capacity, self._tokens = adapter, capacity, tokens
        self._timeout, self._debounce = timeout, debounce
        self._low, self._high = low, high
        self._slots: dict[str, _Slot] = {}
        self._running = None
        self._last_time = 0
        self._space = None
        if ledger is not None or space is not None:
            self.bind(ledger, space)

    def bind(self, ledger, space):
        if (
            self._space is not None
            or ledger is None
            or type(space) is not Namespace
            or space.environment_type != "synthetic"
        ):
            raise ValueError("expected one synthetic binding")
        self._space, self._ledger = space, ledger

    def _now(self):
        now = self._clock()
        if not _number(now) or now < self._last_time:
            raise ValueError("invalid clock")
        self._last_time = now
        return now

    def _current(self, key, ref):
        view = self._book.inspect(key)
        goal = view.goal
        record = self._ledger.current(ref)
        now = self._now()
        if (
            not record
            or view.preferred_id != key
            or goal.state != "active"
            or not goal.created_at.timestamp() <= now < goal.expires_at.timestamp()
        ):
            return None
        e = record.evidence
        e.validate(now)
        if (
            e.kind != "measurement"
            or e.source_ref != ref
            or e.environment_type != "synthetic"
            or e.environment_id != self._space.environment_id
            or goal.scope != (e.environment_id, e.identity)
            or now - e.observed_at >= goal.freshness_seconds
        ):
            return None
        return view, e

    def offer(self, key, ref, *, observe_at=None):
        """One latest measurement and at most one observation deadline per goal."""
        if self._space is None:
            return "unbound"
        _identifier(key)
        _identifier(ref)
        if observe_at is not None and (not _number(observe_at) or observe_at < 0):
            raise ValueError("invalid deadline")
        try:
            current = self._current(key, ref)
        except Exception:  # noqa: BLE001 - fail closed across injected adapter boundaries
            return "unavailable"
        if current is None:
            return "stale"
        view, sample = current
        old = self._slots.get(key)
        if old is None:
            if len(self._slots) >= self._capacity:
                return "full"
            self._slots[key] = _Slot(view.revision, sample, sample.gain, observe_at)
            return "queued"
        if old.cancelled:
            return "cancelled"
        if old.revision != view.revision:
            self._slots[key] = _Slot(
                view.revision, sample, sample.gain, observe_at, spent=old.spent
            )
        else:
            if sample != old.sample and sample.observed_at <= old.sample.observed_at:
                return "stale"
            if observe_at is not None and (old.deadline is None or observe_at < old.deadline):
                old.deadline = observe_at
            elif sample == old.sample:
                return "duplicate"
            old.sample = sample
        return "coalesced"

    def cancel(self, key):
        slot = self._slots.get(key)
        if slot:
            slot.cancelled = True
            if self._running and self._running[0] == key:
                self._running[1].cancel()

    def _trigger(self, slot, now):
        if slot.last is None:
            return "goal"
        if slot.deadline is not None and now >= slot.deadline:
            return "deadline"
        delta = abs(slot.sample.gain - slot.anchor)
        if delta <= self._low:
            slot.armed = True
        if slot.armed and delta >= self._high:
            return "delta"
        return None

    def _references(self, goal):
        if self._memory is None:
            return ()
        space = self._space
        return self._memory.retrieve(
            Query(
                space.orchestrator,
                space.environment_type,
                space.environment_id,
                goal.record_id,
                goal.resource_id,
                min(MAX_AGE, goal.freshness_seconds),
                0,
                LIMIT,
            )
        )

    async def step(self):
        """Select one due goal. No timers, retries or background polling."""
        if self._running:
            return Decision("busy")
        choices = []
        fallback = Decision("idle")
        try:
            now = self._now()
            for key, slot in self._slots.items():
                if slot.cancelled:
                    continue
                trigger = self._trigger(slot, now)
                if not trigger:
                    continue
                current = self._current(key, slot.sample.source_ref)
                if not current or current[0].revision != slot.revision or current[1] != slot.sample:
                    fallback = Decision("stale", key)
                    continue
                if slot.last is not None and now - slot.last < self._debounce:
                    fallback = Decision("debounce", key)
                    continue
                goal = current[0].goal
                choices.append((-goal.priority, key, trigger, goal))
        except Exception:  # noqa: BLE001 - fail closed across injected adapter boundaries
            return Decision("unavailable")
        if not choices:
            return fallback
        _, key, trigger, goal = min(choices)
        slot = self._slots[key]
        slot.last = now
        # Coalesced samples and simultaneous triggers cost one decision.
        if trigger == "goal":
            slot.anchor = slot.sample.gain
        if slot.deadline is not None and slot.deadline <= now:
            slot.deadline = None
        if abs(slot.sample.gain - slot.anchor) >= self._high:
            slot.armed = False
        if slot.spent >= goal.budget:
            return Decision("budget", key, trigger)
        slot.spent += 1
        if self._adapter is None:
            return Decision("no_backend", key, trigger)
        if self._tokens < 2:
            return Decision("budget", key, trigger)
        try:
            refs = self._references(goal)
            request = Request(key, slot.revision, trigger, slot.sample, refs)
            # One symbolic token per measurement, reference and reply.
            cost = 2 + len(refs)
            if cost > self._tokens:
                return Decision("budget", key, trigger)
            if not self._valid(request):
                return Decision("stale", key, trigger)
            self._tokens -= cost
            reply = await self._ask(request)
            if slot.cancelled:
                return Decision("cancelled", key, trigger)
            if self._slots[key] is not slot or slot.sample != request.measurement:
                return Decision("superseded", key, trigger)
            if type(reply) is not str or reply not in ("review", "observe"):
                return Decision("malformed", key, trigger)
            if refs != self._references(goal):
                return Decision("stale", key, trigger)
            if not self._valid(request):
                return Decision("stale", key, trigger)
            return Decision("proposed", key, trigger, reply)
        except TimeoutError:
            return Decision("timeout", key, trigger)
        except Exception:  # noqa: BLE001 - fail closed across injected adapter boundaries
            return Decision("unavailable", key, trigger)

    def _valid(self, request):
        current = self._current(request.goal, request.measurement.source_ref)
        if (
            not current
            or current[0].revision != request.revision
            or current[1] != request.measurement
        ):
            return False
        now = self._now()
        return all(
            now < row.valid_until and 0 <= now - row.observed_at < current[0].goal.freshness_seconds
            for row in request.references
        )

    async def _ask(self, request):
        loop = asyncio.get_running_loop()
        end = loop.time() + self._timeout
        task = asyncio.create_task(self._adapter(request))
        self._running = request.goal, task

        def release(finished):
            if not finished.cancelled():
                finished.exception()
            self._running = None

        try:
            done, _ = await asyncio.wait({task}, timeout=self._timeout)
            if not done or loop.time() >= end:
                raise TimeoutError
            return None if task.cancelled() else task.result()
        finally:
            if task.done():
                release(task)
            else:
                task.add_done_callback(release)
                task.cancel()


def configure(env, book, memory, clock=time.time):
    mode = env.get("AGENTIC_SHADOW", "off")
    if mode == "off":
        return None
    if mode not in ("deterministic", "mock"):
        raise ValueError("invalid shadow mode")
    return Scheduler(book, None, None, clock, memory, adapter=mock if mode == "mock" else None)
