"""Asks optional consultants for notes beside a review. A note is advice for a person.

A note never becomes evidence, never changes the review and grants nothing.
"""

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import _number
from ..observation.metrics import _require

MAX_CONSULTANTS = 8


class Abstain(Exception):
    """There is no note, for a short fixed reason."""

    def __init__(self, reason):
        super().__init__(reason)
        _identifier(reason)


@dataclass(frozen=True, slots=True)
class Note:
    """details is None unless reason is "noted"."""

    name: str
    kind: str
    reason: str
    details: dict | None = None
    authorized: bool = False


class Consultant(ABC):
    """Sees one review and returns plain details, or raises Abstain."""

    kind = "consultant"

    @abstractmethod
    async def consult(self, review, now, deadline):
        """Return a dictionary that JSON can express. deadline uses the same clock as now."""

    def describe(self):
        return {"kind": self.kind}


class Panel:
    """Consultants by name. One that fails or is late affects no other and no review."""

    def __init__(self, consultants, *, clock=time.time, timeout=0.5):
        _require(type(consultants) is dict and len(consultants) <= MAX_CONSULTANTS
                 and all(isinstance(c, Consultant) for c in consultants.values()),
                 "invalid consultants")
        for name in consultants:
            _identifier(name)
        _require(_number(timeout) and timeout > 0, "invalid timeout")
        self._consultants, self._clock, self._timeout = dict(consultants), clock, timeout
        self._late = {}

    def __len__(self):
        return len(self._consultants)

    def status(self):
        return {name: dict(item.describe(), busy=name in self._late)
                for name, item in sorted(self._consultants.items())}

    async def ask(self, review):
        """Return one note for each consultant."""
        if not review.readings:
            return tuple(Note(name, item.kind, "no-evidence")
                         for name, item in self._consultants.items())
        return tuple(await asyncio.gather(*(
            self._ask(name, item, review) for name, item in self._consultants.items())))

    async def _ask(self, name, item, review):
        def note(reason, details=None):
            return Note(name, item.kind, reason, details)

        def ended(task):
            self._late.pop(name, None)
            if not task.cancelled():
                task.exception()

        if name in self._late:
            return note("busy")
        now = self._clock()
        deadline = min(now + self._timeout, *(r.valid_until for r in review.readings))
        if not now < deadline:
            return note("stale")
        task = asyncio.ensure_future(item.consult(review, now, deadline))
        self._late[name] = task
        task.add_done_callback(ended)
        try:
            await asyncio.wait({task}, timeout=deadline - now)
        finally:
            task.cancel()
        if not task.done():
            return note("timeout")
        if task.cancelled():
            return note("failed")
        error = task.exception()
        if error:
            return note(str(error) if type(error) is Abstain else "failed")
        if type(task.result()) is not dict:
            return note("failed")
        return note("noted", task.result())
