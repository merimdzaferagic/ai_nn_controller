"""Recommends configured actions as data. An operator and a separate guard decide.

A request is written only after an admitted decision record. It names one action that the
trusted configuration lists, with fixed values. Nothing here can approve or send it. The
guard may ask over a local socket whether a request still stands, and gets current facts.
"""

import asyncio
from contextlib import asynccontextmanager
import json
import os

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import LIMIT, _number
from ..observation.metrics import _require, load
from ..reasoning.planner import Review
from .decisions import _digest

REQUEST = "action-request/1"
CONFIRM = "action-confirm/1"
FACTS = "action-facts/1"
MAX_LINE = 1024
MAX_LIFETIME = 3600


class RequestDesk:
    """The requests of one session. A restart forgets them, so none can be confirmed."""

    def __init__(self, book, collector, desk, needs, *, path, clock):
        _require(path is None or type(path) is str and os.path.isabs(path)
                 and len(os.fsencode(path)) <= 100, "invalid socket path")
        self._book, self._collector, self._desk = book, collector, desk
        self._needs, self._path, self._clock = needs, path, clock
        self._requests = {}  # goal: its latest request

    def status(self):
        now = self._clock()
        return {"open": sum(now < r["expires_at"] for r in self._requests.values())}

    def _written(self, goal, revision, candidate, offer, ends):
        """Keep the request for one decision in place of the last one, and return it."""
        found = {"schema": REQUEST, "goal": goal, "revision": revision,
                 "decision": candidate["id"], "evidence": candidate["evidence"],
                 "environment_type": candidate["environment_type"],
                 "environment_id": candidate["environment_id"],
                 "resource": candidate["resource"], **offer, "created_at": self._clock(),
                 "expires_at": ends}
        self._requests.pop(goal, None)
        while len(self._requests) >= LIMIT:
            del self._requests[next(iter(self._requests))]
        self._requests[goal] = found = found | {"id": _digest(found)}
        return found

    def confirm(self, key):
        """Return a request with current facts for a new verdict, or None if it lapsed."""
        found = next((r for r in self._requests.values() if r["id"] == key), None)
        now = self._clock()
        if found is None or now >= found["expires_at"]:
            return None
        evidence = self._collector.evidence(self._book, found["goal"],
                                            self._needs[found["resource"]])
        readings = tuple(self._collector.current(ref) for ref in evidence.references)
        if evidence.revision != found["revision"] or evidence.missing or None in readings:
            return None
        review = Review(found["goal"], found["revision"], "action", found["environment_type"],
                        found["environment_id"], now, readings)
        candidate, facts = self._desk.draft(review, "review")
        return candidate and {"schema": FACTS, "request": found, "candidate": candidate,
                              "facts": facts}

    async def _serve(self, reader, writer):
        try:
            request = load((await asyncio.wait_for(reader.readuntil(b"\n"), 2))[:-1], MAX_LINE)
            _require(set(request) == {"schema", "id"} and request["schema"] == CONFIRM
                     and type(request["id"]) is str, "invalid question")
            writer.write(json.dumps(self.confirm(request["id"])).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), 2)
        except (OSError, EOFError, KeyError, ValueError, TypeError, TimeoutError,
                asyncio.LimitOverrunError):
            pass  # no reply, so the guard sends nothing
        finally:
            writer.close()

    @asynccontextmanager
    async def listen(self):
        if self._path is None:
            yield
            return
        if os.path.lexists(self._path):
            os.unlink(self._path)  # left behind by a crash
        async with await asyncio.start_unix_server(self._serve, self._path, limit=MAX_LINE,
                                                   backlog=4):
            os.chmod(self._path, 0o600)
            yield


class ActionDesk(RequestDesk):
    """Offers the one configured action of a resource after an admitted review."""

    def __init__(self, book, collector, desk, needs, offers, *, path=None, lifetime=300, clock):
        _require(_number(lifetime) and 0 < lifetime <= MAX_LIFETIME, "invalid lifetime")
        super().__init__(book, collector, desk, needs, path=path, clock=clock)
        _require(type(offers) is dict and 0 < len(offers) <= LIMIT
                 and offers.keys() <= needs.keys(), "invalid actions")
        for offer in offers.values():
            _require(type(offer) is dict and offer.keys() == {"action", "parameters", "expect"}
                     and type(offer["parameters"]) is dict and type(offer["expect"]) is list
                     and offer["expect"], "invalid action")
            _identifier(offer["action"])
            _digest(offer)  # only plain finite values
        self._offers, self._lifetime = offers, lifetime

    def offer(self, review, decision, record):
        """Return the request for an admitted review, or None. One per goal revision at a time."""
        if decision != "review" or not record or record["verdict"] != "admit":
            return None
        candidate, now = record["candidate"], self._clock()
        offer = self._offers.get(candidate["resource"])
        if offer is None:
            return None
        known = self._requests.get(review.goal)
        if known and known["revision"] == review.revision and now < known["expires_at"]:
            return known
        try:
            ends = self._book.inspect(review.goal).goal.expires_at.timestamp()
        except (OSError, ValueError):
            return None  # the next review tries again
        return self._written(review.goal, review.revision, candidate, offer, min(now + self._lifetime, ends))
