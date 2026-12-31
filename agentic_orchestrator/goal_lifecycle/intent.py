"""Turns an operator's plain words into the details of a goal.

A translator only proposes: what to watch, where, and for how long. Everything that gives a goal
its weight (its ID, owner, times and limits) comes from trusted code, and the goal book checks the
result like any other. The words of a goal never give a permission.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import re

from ..observation.metrics import _require
from .goals import Proposal, _identifier

MAX_WORDS = 4096
MAX_ID = 64
MAX_QUESTION = 300
MAX_CHOICES = 32
_NAMED = re.compile(r"(?i)\b(?:node|cell)s?\s+#?((?:[\w.-]*\d[\w.-]*)(?:(?:\s*,\s*(?:and\s+)?|\s+(?:and|or)\s+)[\w.-]*\d[\w.-]*)*)")
_FULL = re.compile(r"\bnode:[A-Za-z0-9._-]+:[A-Za-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class Place:
    """One node that this operator may name, and what is known there now."""

    resource: str
    controller: str
    node: str
    apps: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True, slots=True)
class Draft:
    """What a translator proposes. seconds is None for the usual lifetime."""

    resource: str
    objective: str
    constraints: tuple[str, ...] = ()
    seconds: float | None = None


class Unclear(Exception):
    """The words do not name one place or one meaning. The text is a question to the operator."""


class NoTranslation(Exception):
    """There is no usable answer, for a short fixed reason."""


def mentions(words, places):
    """Return the resources that the words name, or None if they name one that is not there."""
    known, found, strange = {p.resource for p in places}, set(), False
    for name in _FULL.findall(words):
        name = name.rstrip(".-")
        found.add(name) if name in known else None
        strange |= name not in known
    names = [n.strip(".-") for group in _NAMED.findall(words) for n in re.split(r"\s*,\s*(?:and\s+)?|\s+(?:and|or)\s+", group)]
    names += [p.node for p in places if not re.search(r"\d", p.node)
              and re.search(rf"(?i)\b(?:node|cell)s?\s+{re.escape(p.node)}\b", words)]
    for name in names:
        rows = [p for p in places if p.node == name]
        if len(rows) > 1:    # two controllers can use the same number
            rows = [p for p in rows if re.search(rf"(?<![\w.-]){re.escape(p.controller)}(?![\w-])", words)] or rows
        found.update(p.resource for p in rows)
        strange |= not rows
    return None if strange else found


class IntentTranslator(ABC):
    """One way to read an operator's words. It sees only the places of this operator."""

    name: str

    @abstractmethod
    async def translate(self, words: str, places: tuple[Place, ...]) -> Draft: ...


class ManualIntent(IntentTranslator):
    """The operator always names the place. Nothing is read from the words."""

    name = "manual"

    async def translate(self, words, places):
        raise Unclear("Name one of these places as the resource of your request.")


class DeterministicIntent(IntentTranslator):
    """Looks for one named node. The words become the goal as they are."""

    name = "deterministic"

    async def translate(self, words, places):
        found = mentions(words, places)
        if found is None:
            raise Unclear("Your request names a node that is not in your scope. Which one do you mean?")
        if not found and len(places) == 1:
            found = {places[0].resource}
        if len(found) != 1:
            raise Unclear("Which one of these nodes do you mean?")
        return Draft(*found, words)


@dataclass(frozen=True, slots=True)
class Defaults:
    """What a goal gets when nobody says it. A translator can only shorten the lifetime."""

    priority: int
    budget: int
    freshness: int
    lifetime: float


class IntentDesk:
    """Assembles the goal. automatic lets a goal start at once if its target is beyond doubt.

    places returns what an operator may name now, from the scopes of that operator.
    """

    def __init__(self, translator, places, defaults, *, automatic=False):
        _require(isinstance(translator, IntentTranslator) and type(defaults) is Defaults, "expected a translator")
        self._translator, self._places = translator, places
        self._defaults, self.automatic = defaults, automatic

    @staticmethod
    def read(request):
        """Return (words, request ID, place or None) of a request."""
        _require({"action", "text", "request_id"} <= request.keys() <= {"action", "text", "request_id", "resource"}, "invalid request")
        words, number, place = request["text"], request["request_id"], request.get("resource")
        _require(type(words) is str and words.strip() and len(words) <= MAX_WORDS, "invalid text")
        words.encode()    # refuses lone surrogates
        _identifier(number)
        _require(len(number) <= MAX_ID, "invalid request ID")
        if "resource" in request:
            _identifier(place)
        return words.strip(), number, place

    @staticmethod
    def key(operator, words, number, place):
        """Return the ID of the goal. The same request always gives the same one."""
        raw = "\n".join((operator, number, place or "", words)).encode()
        return f"intent-{hashlib.sha256(raw).hexdigest()[:24]}"

    def places(self, operator):
        return tuple(self._places(operator))

    async def draft(self, operator, words, place):
        """Return what to watch, and the name of the way in which that was found."""
        if place is not None:
            return Draft(place, words), ManualIntent.name
        places = self.places(operator)
        found = await self._translator.translate(words, places)
        _require(found.resource in {p.resource for p in places}, "a place outside the scope")
        return found, self._translator.name

    def goal(self, operator, key, number, found, way, environment, now: datetime):
        limits = self._defaults
        seconds = limits.lifetime if found.seconds is None else min(found.seconds, limits.lifetime)
        return Proposal(
            record_id=key, owner=operator, source="operator", environment=environment, resource_id=found.resource,
            objective=found.objective, constraints=found.constraints, priority=limits.priority, budget=limits.budget,
            freshness_seconds=limits.freshness, created_at=now, expires_at=now + timedelta(seconds=seconds),
            policy_version=f"intent-{way}-1", correlation_id=number, lineage_id=key, state="draft")

    def doubt(self, operator, words, place, resource):
        """Return why a goal must not start by itself, or None. A model alone never settles the target."""
        places = self.places(operator)
        if place is None and len(places) != 1 and mentions(words, places) != {resource}:
            return "check-target"
        return None
