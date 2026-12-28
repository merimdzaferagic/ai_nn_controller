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
import stat

from ..observation.metrics import _require, load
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
    _require(os.path.isabs(path), "expected an absolute path")
    handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(handle, "rb") as stream:
        mode = os.fstat(handle).st_mode
        _require(stat.S_ISREG(mode) and not mode & 0o022, "unsafe operator file")
        doc = load(stream.read(MAX_FILE + 1), MAX_FILE)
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

    def __init__(self, book, found, clock, *, log=print, delay=REFUSAL_DELAY, timeout=TIMEOUT):
        self._book, self._operators, self._clock = book, tuple(found), clock
        self._log, self._delay, self._timeout = log, delay, timeout
        self._open = 0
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
            doc = load(raw, MAX_REQUEST)
            operator = self._operator(doc.get("token"))
            entry["operator"] = operator.name
            _require(set(doc) == {"version", "token", "request"} and type(doc["version"]) is int
                     and doc["version"] == 1 and type(doc["request"]) is dict, "invalid request")
            reply = dict(self._act(operator, doc["request"], entry), ok=True)
            result = "ok"
        except Refused as exc:
            result = str(exc)
        except KeyError:
            result = "not-found"
        except PermissionError:
            result = "forbidden"
        except OSError:
            result = "unavailable"
        except (ValueError, TypeError, OverflowError) as exc:
            result = _REASONS.get(str(exc), "invalid")
        if result != "ok":
            reply = {"ok": False, "error": result}
        self._log(json.dumps(dict(entry, audit="goal-intake", result=result), sort_keys=True))
        return reply, result != "unauthorized" and entry["operator"] is not None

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
            reply, known = self.handle(raw[:-1])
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
