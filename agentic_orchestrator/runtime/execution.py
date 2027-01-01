"""Carries out a suggestion itself. This is the only place of the service that can change something.

It exists only with stages.execution.mode: direct in the operator's file. It calls a listed operation
of an app, for listed nodes, with values inside the limits of the file. The controller and the app
check the call like any other one. A direct command is only sent with execution.commands: true.

    note it down -> start the observation -> call once -> note the answer

A call is never repeated. If nobody can say whether it arrived, nothing more is sent until an operator
has looked. An accepted call is no success: later readings show what came of it.
"""

import asyncio
from contextlib import contextmanager
import json
import time

from ..context.contracts import canonical
from ..context.tools import NODE
from ..goal_lifecycle.conditions import conditions, met
from ..goal_lifecycle.operator_intake import Refused as NotAccepted
from ..observation.mcp_source import call, greet
from ..observation.metrics import _environment, _require, load
from ..observation.transport import MAX_BODY, Refused, Transport
from .cycle import Outcome, Stage

NAMESPACE = "agentic_orchestrator.executions"
SCHEMA = 1
HOUR = 3600
MAX_ENTRIES = 1024    # more than the most in one hour
SHOWN = 64
STATES = "sending", "accepted", "refused", "not-sent", "unknown"
UNCLEAR = "unknown-answer"
_ENTRY = {"id", "goal", "controller", "operation", "node", "values", "at", "state", "reason", "receipt", "cleared"}


class ExecutionBook:
    """What was sent, in one file that survives a restart. outcome(id) returns the Trial, or None."""

    def __init__(self, environment, store, outcome, *, per_hour, failures, clock=time.time):
        _environment(*environment)
        self._environment, self._store, self._outcome = list(environment), store, outcome
        self._per_hour, self._most, self._clock = per_hour, failures, clock
        self._stopped = None    # counts at once, also if it cannot be written down
        with self._transaction() as doc:
            self._unfinished(doc)

    @contextmanager
    def _transaction(self):
        with self._store.transaction():
            rows = self._store.read(NAMESPACE)
            doc = rows[0] if rows else {"schema": SCHEMA, "environment": self._environment, "stopped": None, "entries": []}
            self._check(doc)
            before = json.dumps(doc, sort_keys=True)
            yield doc
            doc["entries"] = doc["entries"][-MAX_ENTRIES:]
            if not rows or json.dumps(doc, sort_keys=True) != before:
                self._store.write(NAMESPACE, doc)

    def _check(self, doc):
        _require(type(doc) is dict and doc.keys() == {"schema", "environment", "stopped", "entries"} and doc["schema"] == SCHEMA, "invalid executions")
        _require(doc["environment"] == self._environment, "another environment")
        _require(type(doc["entries"]) is list and all(type(e) is dict and e.keys() == _ENTRY and e["state"] in STATES for e in doc["entries"]),
                 "invalid executions")

    @staticmethod
    def _unfinished(doc):
        """A call without an answer may have arrived. This is also what a killed service leaves."""
        for entry in doc["entries"]:
            if entry["state"] == "sending":
                entry |= {"state": "unknown", "reason": "interrupted"}
                doc["stopped"] = doc["stopped"] or UNCLEAR

    def _failures(self, doc):
        """Count the failures since the last success, or since an operator resumed."""
        count = 0
        for entry in reversed(doc["entries"]):
            if entry["cleared"]:
                break
            if entry["state"] == "refused":
                count += 1
            elif entry["state"] != "not-sent":
                trial = self._outcome(entry["id"])
                outcome = trial.outcome if trial else "unknown"
                if outcome == "success":
                    break
                count += outcome in ("failure", "unknown")
        return count

    def _left(self, doc):
        now = self._clock()
        return max(0, self._per_hour - sum(entry["at"] > now - HOUR for entry in doc["entries"]))

    def _reason(self, doc, key):
        stopped = self._stopped or doc["stopped"]
        if stopped:
            return UNCLEAR if stopped == UNCLEAR else "stopped"
        if any(entry["state"] == "sending" for entry in doc["entries"]):
            return UNCLEAR
        if any(entry["id"] == key for entry in doc["entries"]):
            return "repeated"
        if self._failures(doc) >= self._most:
            return "failures"
        return None if self._left(doc) else "too-often"

    def objection(self, key):
        """Say why this must not be sent, or return None."""
        with self._transaction() as doc:
            return self._reason(doc, key)

    def begin(self, one, at):
        """Note that it is being sent. Return a reason if it must not be, and then nothing is noted."""
        with self._transaction() as doc:
            reason = self._reason(doc, one.id)
            if reason is None:
                doc["entries"].append({
                    "id": one.id, "goal": one.goal, "controller": one.controller, "operation": one.operation, "node": one.node,
                    "values": one.values, "at": at, "state": "sending", "reason": None, "receipt": None, "cleared": False})
            return reason

    def end(self, key, state, reason, receipt):
        if state == "unknown":
            self._stopped = self._stopped or UNCLEAR
        with self._transaction() as doc:
            next(e for e in doc["entries"] if e["id"] == key).update(state=state, reason=reason, receipt=receipt)
            doc["stopped"] = self._stopped or doc["stopped"]

    def stop(self, who):
        self._stopped = who
        with self._transaction() as doc:
            doc["stopped"] = who

    def resume(self):
        """Go on. What was unclear stays unclear, and the limit per hour stays as it is."""
        with self._transaction() as doc:
            self._unfinished(doc)
            for entry in doc["entries"]:
                entry["cleared"] = True
            doc["stopped"] = None
        self._stopped = None

    def show(self):
        """Return (why it is stopped or None, the entries, newest first)."""
        with self._transaction() as doc:
            return self._standing(doc), doc["entries"][::-1]

    def _standing(self, doc):
        """Say why nothing more is sent before an operator acts, or return None."""
        return self._stopped or doc["stopped"] or ("failures" if self._failures(doc) >= self._most else None)

    def status(self):
        try:
            with self._transaction() as doc:
                return {"mode": "direct", "stopped": self._standing(doc), "left_this_hour": self._left(doc)}
        except (OSError, ValueError):
            return {"mode": "direct", "stopped": "unavailable", "left_this_hour": 0}


class DirectExecution(Stage):
    """Sends what all earlier stages let through. origins maps a controller to its address."""

    name, mode = "execution", "direct"

    def __init__(self, book, desk, evaluation, units, origins, *, timeout, commands=False, clock=time.time, log=lambda line: None, again=lambda: None):
        self._book, self._desk, self._evaluation, self._units = book, desk, evaluation, units
        self._origins, self._timeout, self._clock, self._log, self._again = origins, timeout, clock, log, again
        self.seconds = 2 * timeout + 5    # its own two limits end first
        self._kinds = ("operation", "command") if commands else ("operation",)
        self._busy = False

    async def run(self, turn):
        if turn.candidate is None:
            return Outcome("skipped")
        self._busy = True
        try:
            status, reason = await self._run(turn, turn.candidate)
        finally:
            self._busy = False
        turn.waits = reason in ("too-often", "observation-running", "unreachable", "goal-holds", "still-holds")
        return Outcome(status, reason and reason.partition(":")[0])

    async def _run(self, turn, one):
        # A person may weigh a refusal that is only written beside a suggestion. Here it always counts.
        if turn.said.get("assurance", "admit") != "admit":
            return "held-back", "not-admitted"
        limits = conditions(turn.goal.constraints, self._units)
        if limits and met(limits, turn.values) is True:
            return "held-back", "goal-holds"
        if turn.achieved(one):
            return "held-back", "still-holds"
        try:
            reason = self._objection(one)
            if reason is None:
                transport = Transport(self._origins[one.controller])
                async with asyncio.timeout(self._timeout):
                    node = await self._place(transport, one)
                # Time has passed, so everything is asked again. From here to the call nothing waits.
                reason = "changed-tool" if node is None else self._objection(one)
        except (Refused, TimeoutError):
            return "held-back", "unreachable"
        except (OSError, ValueError):
            return "held-back", "unrecorded"
        if reason is None:
            now = self._clock()
            reason = self._noted(turn, one, now)
        if reason:
            return "held-back", reason
        self._say(one, "sending", None, values=one.values)
        filled = {"action": one.id, "expires_at": min(one.valid_until, now + self._timeout)}
        arguments = {**one.values, NODE: node, **{name: filled[name] for name in one.open}}
        state, reason, receipt = "unknown", "interrupted", None
        try:
            state, reason, receipt = await self._send(transport, one, arguments)
        finally:    # also if the service is being stopped
            self._answered(turn, one, state, reason, receipt)
        return state, reason

    def _objection(self, one):
        if one.kind not in self._kinds:
            return "not-an-operation"    # a command passes by the app's own logic
        if one.kind == "command" and one.open:
            return "no-limit"    # only an operation gives these inputs their special meaning
        reason = self._desk.objection(one)
        if reason:
            return reason
        offer = self._offer(one)
        listed = offer.entry.values.value
        if any(offer.limits(name) is None and (name not in listed or canonical(listed[name]) != canonical(value)) for name, value in one.values.items()):
            return "no-limit"
        if self._evaluation.busy(f"node:{one.controller}:{one.node}"):
            return "observation-running"
        return self._book.objection(one.id)

    def _offer(self, one):
        return next(o for o in self._desk.offers(f"node:{one.controller}:{one.node}") if o.name == one.operation)

    async def _place(self, transport, one):
        """Return the node as the tool names it, or None if the tool is no longer the known one."""
        await greet(transport)
        rows = (await call(transport, 2, "tools/list", {}))["tools"]
        now = [row["inputSchema"] for row in rows if row["name"] == one.operation]
        if len(now) != 1 or canonical(now[0]) != self._offer(one).schema:
            return None
        return next((n for n in now[0]["properties"][NODE]["enum"] if str(n) == one.node), None)

    def _noted(self, turn, one, now):
        """Write down that it is being sent, and start the observation. Without both nothing is sent."""
        try:
            reason = self._book.begin(one, now)
            if reason:
                return reason
            try:
                self._evaluation.carried(turn, self._units, now)
            except (OSError, ValueError):
                self._book.end(one.id, "not-sent", "unrecorded", None)
                return "unrecorded"
        except (OSError, ValueError):
            return "unrecorded"
        return None

    async def _send(self, transport, one, arguments):
        """Call once. Return (state, reason, receipt). Whatever is not clear is unknown."""
        try:
            async with asyncio.timeout(self._timeout):
                reply = await call(transport, 3, "tools/call", {"name": one.operation, "arguments": arguments}, once=True)
            part, = reply["content"]
            answer = load(part["text"], MAX_BODY)
            if answer["success"] is not True or "error" in answer["result"]:
                return "unknown", "controller-error", None    # it may still be waiting in the app
            if one.kind == "command":
                return self._commanded(answer["result"])
            found, key = answer["result"]["result"], answer["result"]["request_id"]
        except Refused as no:
            return ("unknown", str(no), None) if no.sent else ("not-sent", "connection", None)
        except TimeoutError:
            return "unknown", "timeout", None
        except (AttributeError, KeyError, TypeError, ValueError):
            return "unknown", "invalid", None
        said = found if type(found) is dict else {}
        if said.get("status") == "refused" or said.get("success") is False or "error" in said:
            return "refused", "app", None
        receipt = next((r for r in (said.get("command"), said.get("receipt_id"), key) if type(r) is str and 0 < len(r) <= 128), None)
        return "accepted", None, receipt

    @staticmethod
    def _commanded(said):
        """Read the answer to a direct command. The controller says at once if one of its checks refused it."""
        if said["status"] == "rejected":
            why = said.get("reason")
            words = "".join(c if c.isprintable() else " " for c in why[:200]) if type(why) is str else ""
            return "refused", f"rejected: {words}" if words else "rejected", None
        key = said["receipt"]["receipt_id"]
        if said["status"] not in ("sent", "pending") or type(key) is not str or not 0 < len(key) <= 128:
            return "unknown", "invalid", None
        return "accepted", None, key

    def _answered(self, turn, one, state, reason, receipt):
        if state != "not-sent":
            turn.execution = state
        self._desk.withdraw(one)    # it is no open suggestion any more
        try:
            self._book.end(one.id, state, reason, receipt)
        except (OSError, ValueError):
            pass    # it stays noted as being sent, so nothing more is sent before an operator has looked
        try:
            self._evaluation.answered(one.id, receipt, over=state in ("refused", "not-sent"))
        except (OSError, ValueError):
            pass    # then the readings judge it all the same
        self._say(one, state, reason)

    def _say(self, one, state, reason, **more):
        self._log(json.dumps({"audit": "execution", "at": self._clock(), "candidate": one.id, "goal": one.goal, "controller": one.controller,
                              "operation": one.operation, "node": one.node, "state": state, "reason": reason, **more}, sort_keys=True))

    # For operators

    async def stop(self, operator, request, mine):
        """Send nothing more, also after a restart. With a suggestion it only ends its observation."""
        if request.keys() != {"action"}:
            return await self._evaluation.stop(operator, request, mine)
        self._book.stop(f"operator:{operator.name}")
        return {"stopped": f"operator:{operator.name}"}

    async def resume(self, operator, request, mine):
        _require(request.keys() == {"action"}, "invalid request")
        if self._busy:
            raise NotAccepted("busy")
        self._book.resume()
        self._again()    # goals that rest because nothing could change
        return {"stopped": None}

    async def executions(self, operator, request, mine):
        _require(request.keys() == {"action"}, "invalid request")
        stopped, entries = self._book.show()
        rows = []
        for entry in entries:
            try:
                mine(entry["goal"])
            except KeyError:
                continue
            rows.append({name: value for name, value in entry.items() if name != "cleared"})
        return {"stopped": stopped, "executions": rows[:SHOWN]}
