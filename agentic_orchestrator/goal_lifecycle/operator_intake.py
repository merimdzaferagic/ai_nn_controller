"""Optional local socket through which authenticated operators manage their goals.

The operator comes only from the token. Goals live in the existing goal book. A goal
starts as a draft, needs a separate activation and grants no permission to act.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import re

from ..observation.metrics import _require, load, load_file
from .goals import Proposal, _identifier

MAX_FILE = 65536
MAX_REQUEST = 16384
MAX_OPERATORS = 32
MAX_SCOPES = 64
MAX_LIVE = 32
MAX_CHANGES = 1000
CONNECTIONS = 4
TIMEOUT = 5
REFUSAL_DELAY = 1

_HASH = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[!-~]{32,256}")
_DETAILS = {"text", "constraints", "priority", "budget", "freshness_seconds", "expires_at"}
_TRACE = {"policy_version", "correlation_id", "lineage_id"}
_PLACE = {"environment", "resource"}
_FIELDS = {
    "draft": _DETAILS | _PLACE, "propose": _DETAILS | _PLACE | _TRACE,
    "revise": _DETAILS | {"revision"}, "activate": {"revision"}, "cancel": {"revision"},
    "revoke": {"revision"}}
_REASONS = {
    "retry ID conflict": "request-conflict", "revision conflict": "revision-conflict",
    "duplicate goal": "goal-exists", "terminal goal": "withdrawn",
    "outside validity interval": "expired", "invalid goal store": "unavailable"}


class Refused(Exception):
    """A request refused for a reason that is safe to return and log."""


@dataclass(frozen=True, slots=True)
class Operator:
    name: str
    token_sha256: str
    scopes: frozenset

    def __post_init__(self):
        _identifier(self.name)
        _require(len(self.name) <= 32 and ":" not in self.name, "invalid operator name")
        _require(type(self.token_sha256) is str and _HASH.fullmatch(self.token_sha256),
                 "invalid token hash")


def operators(path):
    """Read the operator file. It must be a regular file that others cannot write."""
    doc = load_file(path, MAX_FILE)
    _require(set(doc) == {"version", "operators"} and type(doc["version"]) is int
             and doc["version"] == 1 and type(doc["operators"]) is list
             and 0 < len(doc["operators"]) <= MAX_OPERATORS, "invalid operator file")
    found = []
    for item in doc["operators"]:
        _require(type(item) is dict and set(item) == {"name", "token_sha256", "scopes"}
                 and type(item["scopes"]) is list and 0 < len(item["scopes"]) <= MAX_SCOPES
                 and all(type(s) is dict and set(s) == _PLACE for s in item["scopes"]),
                 "invalid operator")
        scopes = [(s["environment"], s["resource"]) for s in item["scopes"]]
        for value in (value for scope in scopes for value in scope):
            _identifier(value)
        found.append(Operator(item["name"], item["token_sha256"], frozenset(scopes)))
    _require(len({o.name for o in found}) == len(found)
             and len({o.token_sha256 for o in found}) == len(found), "duplicate operator")
    return tuple(found)


def assignments(found):
    return {o.name: ("operator", set(o.scopes)) for o in found}


def _text(value, limit):
    _require(type(value) is str and len(value) <= limit, "invalid text")
    value.encode()  # refuses lone surrogates
    return value


def _time(value):
    moment = datetime.fromisoformat(value)
    # Without an offset this raises TypeError, which is refused as invalid.
    _require(not moment.utcoffset() % timedelta(seconds=1), "invalid offset")
    return moment.astimezone(timezone.utc)


class OperatorIntake:
    """Trusted setup supplies a goal book built with the assignments of these operators."""

    def __init__(self, book, found, clock, *, log=print, delay=REFUSAL_DELAY, timeout=TIMEOUT,
                 intent=None, tools=None):
        self._book, self._operators, self._clock = book, tuple(found), clock
        self._log, self._delay, self._timeout = log, delay, timeout
        self._open, self._intent = 0, intent    # an IntentDesk, or None to refuse plain words
        self._offers = {}
        self._tools = tools    # a McpToolExecutor, or None if operators choose no tools
        scopes = {o.name: o.scopes for o in self._operators}
        _require(all(view.goal.scope in scopes.get(view.goal.owner, ())
                     for view in book.snapshots() if not view.terminal_reason),
                 "a stored goal has no assigned operator")

    # Requests

    def _operator(self, token):
        digest = ""
        if type(token) is str and _TOKEN.fullmatch(token):
            digest = hashlib.sha256(token.encode()).hexdigest()
        found = None
        for operator in self._operators:  # compare with every entry
            if hmac.compare_digest(operator.token_sha256, digest):
                found = operator
        if found is None:
            raise Refused("unauthorized")
        return found

    def handle(self, raw):
        """Answer one request. Returns the reply and whether the token was accepted."""
        entry = dict.fromkeys(("operator", "action", "goal", "revision"))
        try:
            operator, request = self._opened(raw, entry)
            reply = dict(self._act(operator, request, entry), ok=True)
        except Exception as exc:  # noqa: BLE001 - an unexpected one is raised again
            reply = self._refusal(exc)
        return self._closed(entry, reply)

    async def answer(self, raw):
        """Answer like handle(), and also a request in plain words if there is a desk for them."""
        entry = dict.fromkeys(("operator", "action", "goal", "revision"))
        try:
            operator, request = self._opened(raw, entry)
            action = request.get("action")
            if self._intent is not None and action == "intent":
                entry["action"] = action
                reply = await self._understand(operator, request, entry)
            elif self._tools is not None and action in ("tools", "tool"):
                entry["action"] = action
                reply = await self._look(operator, request)
            elif action in self._offers:
                entry["action"] = action
                reply = dict(await self._offers[action](operator, request, lambda key: self._mine(operator, key)), ok=True)
            else:
                reply = dict(self._act(operator, request, entry), ok=True)
        except Exception as exc:  # noqa: BLE001 - as above
            reply = self._refusal(exc)
        return self._closed(entry, reply)

    def _opened(self, raw, entry):
        doc = load(raw, MAX_REQUEST)
        operator = self._operator(doc.get("token"))
        entry["operator"] = operator.name
        _require(set(doc) == {"version", "token", "request"} and type(doc["version"]) is int
                 and doc["version"] == 1 and type(doc["request"]) is dict, "invalid request")
        return operator, doc["request"]

    @staticmethod
    def _refusal(exc):
        if isinstance(exc, Refused):
            result = str(exc)
        elif isinstance(exc, KeyError):
            result = "not-found"
        elif isinstance(exc, PermissionError):
            result = "forbidden"
        elif isinstance(exc, OSError):
            result = "unavailable"
        elif isinstance(exc, (ValueError, TypeError, OverflowError)):
            result = _REASONS.get(str(exc), "invalid")
        else:
            raise exc
        return {"ok": False, "error": result}

    def _closed(self, entry, reply):
        result = "ok" if reply["ok"] else reply["error"]
        self._log(json.dumps(dict(entry, audit="goal-intake", result=result), sort_keys=True))
        return reply, result != "unauthorized" and entry["operator"] is not None

    def offer(self, action, handler):
        """Answer one more action. handler(operator, request, mine) gets a checked operator.

        mine(goal) returns a goal of this operator, and raises KeyError for any other one.
        """
        _require(action not in self._offers and action not in _FIELDS, "a known action")
        self._offers[action] = handler

    async def _look(self, operator, request):
        """List the tools that only look, or use one. The checks are those for a model."""
        scope = {resource for _, resource in operator.scopes}

        def inside(tool, node):
            return f"node:{tool.controller}:{node}" in scope

        if request["action"] == "tools":
            _require(set(request) == {"action"}, "invalid request")
            return {"ok": True, "tools": [
                {"id": t.id, "about": t.about, "nodes": [n for n in t.nodes if inside(t, n)],
                 "arguments": t.definition()["function"]["parameters"]} for t in self._tools.catalogue.tools()]}
        _require(set(request) == {"action", "tool", "arguments"} and type(request["arguments"]) is dict, "invalid request")
        found = await self._tools.run(request["tool"], request["arguments"], allowed=lambda tool, arguments: (
            not tool.nodes or inside(tool, arguments["node_id"])))
        if found.status != "ok":
            raise Refused(found.reason)
        return found.document() | {"ok": True}

    async def _understand(self, operator, request, entry):
        """Make a goal from plain words. A repeated request finds the same goal and asks no model."""
        from .intent import NoTranslation, Unclear
        desk = self._intent
        words, number, place = desk.read(request)
        places = {p.resource: p for p in desk.places(operator)}
        if place is not None and place not in places:
            raise PermissionError(place)
        key = entry["goal"] = desk.key(operator.name, words, number, place)
        first, second = (f"{operator.name}:intent-{step}:{number}" for step in ("draft", "start"))
        if not self._known(first, key):
            if self._book.changes() >= MAX_CHANGES:
                raise Refused("full")
            self._room(operator)
            try:
                found, way = await desk.draft(operator, words, place)
            except Unclear as exc:
                return {"ok": False, "error": "unclear", "question": str(exc), "choices": sorted(places)[:32]}
            except NoTranslation as exc:
                return {"ok": False, "error": "no-translation", "reason": str(exc)}
            if not self._known(first, key):    # the same request can have come twice meanwhile
                self._room(operator)
                environment, = {e for e, resource in operator.scopes if resource == found.resource}
                self._book.create(operator.name, desk.goal(
                    operator.name, key, number, found, way, environment, self._clock()), first)
        view = self._mine(operator, key)
        entry["revision"], note = view.revision, None
        if desk.automatic and view.revision == 1 and not view.terminal_reason:
            others = any(v.goal.scope == view.goal.scope and v.goal.state == "active" for v in self._book.snapshots())
            note = "another-goal" if others else desk.doubt(operator, words, place, view.goal.resource_id)
            if note is None:
                view = self._book.update(operator.name, replace(view.goal, state="active"), 1, second)
                entry["revision"] = view.revision
        return dict(self._full(view), ok=True, **({"note": note} if note else {}))

    def _known(self, request, key):
        """Say whether this request made this goal already. The same ID with other words is refused."""
        prior = self._book.accepted([request]).get(request)
        if prior is not None and prior.record_id != key:
            raise Refused("request-conflict")
        return prior is not None

    def _act(self, operator, request, entry):
        action = request.get("action")
        if action == "list":
            _require(set(request) == {"action"}, "invalid request")
            entry["action"] = action
            return {"goals": [self._brief(view) for view in self._owned(operator)]}
        _require(action == "show" or action in _FIELDS, "unknown action")
        entry["action"] = action
        key = request.get("goal")
        _identifier(key)
        entry["goal"] = key
        if action == "show":
            _require(set(request) == {"action", "goal"}, "invalid request")
            return self._full(self._mine(operator, key))
        _require(set(request) == _FIELDS[action] | {"action", "goal", "request_id"},
                 "invalid request")
        view = self._write(operator, action, key, request)
        entry["revision"] = view.revision
        return self._full(view)

    def _write(self, operator, action, key, request):
        _identifier(request["request_id"])
        # A request ID belongs to one operator and one action.
        names = {name: f"{operator.name}:{name}:{request['request_id']}" for name in _FIELDS}
        accepted = self._book.accepted(names.values())
        retry = names[action]
        if accepted.keys() - {retry}:
            raise Refused("request-conflict")
        prior = accepted.get(retry)
        # Every change is kept, so history is limited. Withdrawing is always possible.
        if not accepted and action not in ("cancel", "revoke"):
            if self._book.changes() >= MAX_CHANGES:
                raise Refused("full")
        if action in ("draft", "propose"):
            created = prior.created_at if prior else self._clock()
            goal = self._proposal(operator, action, key, request, created)
            if not prior:
                self._room(operator)
            return self._book.create(operator.name, goal, retry)
        current = self._mine(operator, key)
        revision = request["revision"]
        if action in ("cancel", "revoke"):
            return self._book.cancel(operator.name, key, revision, retry,
                                     revoke=action == "revoke")
        base = prior or current.goal
        if not prior:
            if current.terminal_reason:
                raise Refused("withdrawn")
            if action == "activate" and base.state == "active":
                raise Refused("already-active")
        goal = (replace(base, state="active") if action == "activate"
                else replace(base, **self._details(request)))
        return self._book.update(operator.name, goal, revision, retry)

    @staticmethod
    def _details(request):
        limits = request["constraints"]
        _require(type(limits) is list and len(limits) <= 16, "invalid constraints")
        return {"objective": _text(request["text"], 4096),
                "constraints": tuple(_text(item, 512) for item in limits),
                "expires_at": _time(request["expires_at"]),
                **{name: request[name] for name in ("priority", "budget", "freshness_seconds")}}

    def _proposal(self, operator, action, key, request, created):
        trace = ({name: request[name] for name in _TRACE} if action == "propose" else
                 {"policy_version": "operator-draft-1", "correlation_id": request["request_id"],
                  "lineage_id": key})
        return Proposal(record_id=key, owner=operator.name, source="operator",
                        environment=request["environment"], resource_id=request["resource"],
                        created_at=created, state="draft", **trace, **self._details(request))

    def _owned(self, operator):
        return [v for v in self._book.snapshots() if v.goal.owner == operator.name]

    def _mine(self, operator, key):
        view = self._book.inspect(key)
        if view.goal.owner != operator.name:
            raise KeyError(key)  # the same answer as for a goal that does not exist
        return view

    def _room(self, operator):
        if sum(not v.terminal_reason for v in self._owned(operator)) >= MAX_LIVE:
            raise Refused("full")

    # Replies

    @staticmethod
    def _brief(view):
        goal = view.goal
        return {"goal": goal.record_id, "revision": view.revision, "state": goal.state,
                "reason": view.terminal_reason, "environment": goal.environment,
                "resource": goal.resource_id, "priority": goal.priority,
                "expires_at": goal.expires_at.isoformat()}

    @classmethod
    def _full(cls, view):
        goal = view.goal
        return dict(cls._brief(view), text=goal.objective, constraints=list(goal.constraints),
                    budget=goal.budget, freshness_seconds=goal.freshness_seconds,
                    created_at=goal.created_at.isoformat(), conflicts=len(view.conflicts),
                    preferred=view.preferred_id == goal.record_id,
                    **{name: getattr(goal, name) for name in sorted(_TRACE)})

    # Socket

    async def _serve(self, reader, writer):
        if self._open >= CONNECTIONS:
            writer.close()
            return
        self._open += 1
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\n"), self._timeout)
            reply, known = await self.answer(raw[:-1])
            if not known:  # holds the connection, so guessing stays slow
                await asyncio.sleep(self._delay)
            writer.write(json.dumps(reply).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), self._timeout)
        except (OSError, TimeoutError, EOFError, asyncio.LimitOverrunError):
            pass
        finally:
            self._open -= 1
            writer.close()

    @asynccontextmanager
    async def listen(self):
        address = f"\0agentic_orchestrator.goals.{os.getpid()}"
        async with await asyncio.start_unix_server(self._serve, address, limit=MAX_REQUEST,
                                                   backlog=CONNECTIONS):
            yield self
