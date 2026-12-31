"""Drafts a decision record for a finished review and has it judged by independent assurance.

A record names the goal, evidence and scope by content, so nobody can exchange them later.
The reviewer is another process with its own rules. Its verdict is shown and logged. It
authorizes nothing, and nothing here can act on it.
"""

from abc import ABC, abstractmethod
import asyncio
from dataclasses import asdict
import hashlib
import json
import os
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import _number
from ..observation.metrics import _require, encode, load
from .cycle import Outcome, Stage

REQUEST = "assurance-request/1"
VERDICT = "assurance-verdict/1"
CANDIDATE = "decision-candidate/1"
MAX_REPLY = 4096
VERDICTS = "admit", "deny", "abstain"


def _digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


class Assurance(ABC):
    """A way to reach an independent reviewer."""

    @abstractmethod
    async def ask(self, request):
        """Send one request and return the decoded reply. Raise OSError if there is none."""


class SocketAssurance(Assurance):
    """One connection per request, over a Unix socket. A restart needs no action."""

    def __init__(self, path):
        _require(type(path) is str and os.path.isabs(path) and len(os.fsencode(path)) <= 100,
                 "invalid socket path")
        self._path = path

    async def ask(self, request):
        reader, writer = await asyncio.open_unix_connection(self._path, limit=MAX_REPLY)
        try:
            writer.write(json.dumps(request).encode() + b"\n")
            await writer.drain()
            return load(await reader.readuntil(b"\n"), MAX_REPLY + 1)
        finally:
            writer.close()


class DecisionDesk:
    """Writes the records of one session. The facts come from the stores, not the planner.

    A newer sample voids a verdict about the earlier one. If tolerant, the earlier one counts while
    it is valid and its series still has evidence, so that a slow reviewer can finish.
    """

    def __init__(self, book, collector, assurance, *, clock=time.time, timeout=0.5, tolerant=False):
        _require(isinstance(assurance, Assurance), "expected assurance")
        _require(_number(timeout) and 0 < timeout <= 60, "invalid timeout")
        self._book, self._collector, self._assurance = book, collector, assurance
        self._clock, self._timeout = clock, timeout
        self._late, self._tolerant = None, tolerant

    def status(self):
        return {"busy": self._late is not None}

    async def record(self, review, decision, draft=None, assurance=None):
        """Return the record as a dictionary. Whatever goes wrong, it is not admitted.

        assurance takes the place of the usual reviewer for this one record.
        """
        entry = {"candidate": None, "policy": None, "rule": None, "rules": None,
                 "authorized": False}

        def ended(task):
            self._late = None
            if not task.cancelled():
                task.exception()

        def end(verdict, reason):
            return entry | {"verdict": verdict, "reason": reason}

        try:
            candidate, facts = self.draft(review, decision, draft)
            if candidate is None:
                return end("deny", "superseded")
            entry["candidate"] = candidate
        except Exception:  # noqa: BLE001 - fail closed when a store fails
            return end("abstain", "unavailable")
        if self._late:
            return end("abstain", "busy")
        request = {"schema": REQUEST, "candidate": candidate, "facts": facts}
        task = self._late = asyncio.ensure_future((assurance or self._assurance).ask(request))
        task.add_done_callback(ended)
        try:
            await asyncio.wait({task}, timeout=self._timeout)
        finally:
            task.cancel()
        if not task.done():
            return end("abstain", "timeout")
        error = None if task.cancelled() else task.exception()
        if isinstance(error, OSError):
            return end("abstain", "unavailable")
        if isinstance(error, (EOFError, ValueError, asyncio.LimitOverrunError)):
            return end("abstain", "malformed")
        if task.cancelled() or error:
            return end("abstain", "failed")
        reply = task.result()
        if not self._fits(reply, candidate):
            return end("abstain", "malformed")
        entry |= {k: reply[k] for k in ("policy", "rule", "rules")}
        try:
            if self._facts(review) != facts:  # this includes anything that has expired
                return end("deny", "superseded")
        except Exception:  # noqa: BLE001 - fail closed when a store fails
            return end("abstain", "unavailable")
        return end(reply["verdict"], reply["reason"])

    def draft(self, review, decision, draft=None):
        """Return a new candidate and current facts. It is None if the goal was replaced."""
        facts = self._facts(review)
        goal = facts["goal"]
        return goal and self._draft(review, decision, draft, goal), facts

    def _facts(self, review):
        """Read the goal and the cited samples again. goal is None if it was replaced."""
        view = self._book.inspect(review.goal)
        goal = view.goal
        found = None
        if view.revision == review.revision and not view.terminal_reason:
            found = {"goal": goal.record_id, "revision": view.revision, "source": goal.source,
                     "state": goal.state, "preferred": view.preferred_id == goal.record_id,
                     "environment": goal.environment, "resource": goal.resource_id,
                     "objective": goal.objective, "constraints": list(goal.constraints),
                     "priority": goal.priority, "freshness_seconds": goal.freshness_seconds,
                     "policy": goal.policy_version, "created_at": goal.created_at.timestamp(),
                     "expires_at": goal.expires_at.timestamp()}
        current = map(self._current, review.readings)
        return {"goal": found, "readings": [json.loads(encode(r)) for r in current if r]}

    def _current(self, reading):
        found = self._collector.current(reading.observation_id)
        if found is None and self._tolerant and self._clock() < reading.valid_until and any(
                getattr(newer, "series", None) == reading.series and self._collector.current(newer.observation_id)
                for newer in self._collector.shown):
            return reading
        return found

    def _draft(self, review, decision, draft, goal):
        found = {
            "schema": CANDIDATE, "goal": review.goal, "revision": review.revision,
            "goal_sha256": _digest(goal), "environment_type": review.environment_type,
            "environment_id": review.environment_id, "resource": goal["resource"],
            "policy": goal["policy"], "decision": decision,
            "draft_sha256": None if draft is None else _digest(asdict(draft)),
            "evidence": [[r.observation_id, hashlib.sha256(encode(r)).hexdigest()]
                         for r in review.readings],
            "created_at": self._clock(),
            "valid_until": min(goal["expires_at"], *(r.valid_until for r in review.readings))}
        return found | {"id": _digest(found)}

    @staticmethod
    def _fits(reply, candidate):
        """Accept only an exact verdict about this candidate that authorizes nothing."""
        if not (type(reply) is dict and reply.keys() == {
                    "schema", "verdict", "reason", "candidate", "policy", "rule", "rules",
                    "authorized"}
                and reply["schema"] == VERDICT and reply["authorized"] is False
                and reply["candidate"] == candidate["id"]
                and reply["policy"] == candidate["policy"]
                and reply["verdict"] in VERDICTS):
            return False
        try:
            for name in ("reason", "rules", *(("rule",) if reply["rule"] is not None else ())):
                _identifier(reply[name])
        except ValueError:
            return False
        return reply["rule"] is not None or reply["verdict"] != "admit"


class AssuranceStage(Stage):
    """Has the suggestion reviewed, or the judgement if nothing was suggested. Only "admit" lets one through.

    about(turn) returns the reviewer for this turn, if it needs to know more than the record.
    mark says that a suggestion goes on with the refusal written beside it.
    """

    name = "assurance"

    def __init__(self, desk, mode, *, seconds, mark=False, about=lambda turn: None, details=None):
        self._desk, self.mode, self.seconds, self._mark = desk, mode, seconds, mark
        self._about, self._details = about, details or {}

    def passes(self, outcome):
        return outcome.status == "admit" or self._mark and outcome.status != "waiting"

    async def run(self, turn):
        return await self._judged(turn, self._about(turn))

    async def _judged(self, turn, reviewer):
        one = turn.candidate
        turn.record = record = await self._desk.record(turn.review, turn.decision if one is None else "draft", one, reviewer)
        return Outcome(record["verdict"], record["reason"], self._details)


ASSURANCE = {"socket": SocketAssurance}


def assurance(document, kinds=None):
    """Build the connection from decoded trusted configuration."""
    kinds = {**ASSURANCE, **(kinds or {})}
    _require(type(document) is dict and {"type"} <= document.keys() <= {"type", "options"}
             and type(document["type"]) is str and document["type"] in kinds,
             "invalid assurance")
    return kinds[document["type"]](**document.get("options", {}))
