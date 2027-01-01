"""Suggested operations: what may be suggested, whether a choice fits, and whether it still stands.

The list comes from the trusted configuration. A choice is compared with it and with what the
controller offers now, whoever made it: a rule, a model, an operator or a file. A candidate is
for a person to look at. It permits nothing, and nothing in here can carry it out.
"""

from dataclasses import asdict, dataclass, field
import hashlib
import json

from ..context.normalization import Input, inputs
from ..observation.evidence import _number
from ..observation.metrics import _require

KINDS = "operation", "command"
RESERVED = "action", "expires_at"    # only the guard or the execution stage may fill these
NODE = "node_id"
MAX_OPEN = 64
MAX_WORDS = 512


class Refused(Exception):
    """A choice does not fit, for a short fixed reason."""


@dataclass(frozen=True, slots=True)
class Offer:
    """One listed operation that the controller offers for one node now. entry is the configured one."""

    entry: object
    controller: str
    node: str
    name: str
    kind: str
    digest: str
    fields: tuple[Input, ...]
    open: tuple[str, ...]
    until: float
    schema: str = ""    # canonical JSON

    def limits(self, name):
        return next((limit for limit in self.entry.limits if limit.name == name), None)

    def what(self, values):
        """Identify this operation with these values, like Candidate.what."""
        return self.controller, self.name, self.node, json.dumps(values, sort_keys=True)

    def describe(self):
        """Return what a model may choose from. A configured limit is part of the range."""
        rows = []
        for item in self.fields:
            limit = self.limits(item.name)
            low = [v for v in (item.minimum, limit and limit.low) if v is not None]
            high = [v for v in (item.maximum, limit and limit.high) if v is not None]
            row = {"name": item.name, "type": item.type, "minimum": max(low, default=None), "maximum": min(high, default=None),
                   "choices": list(limit.choices) if limit and limit.choices else item.choices and list(item.choices),
                   "optional": None if item.required else True}
            rows.append({key: value for key, value in row.items() if value is not None})
        return {"app": self.entry.app, "operation": self.entry.operation, "purpose": self.entry.purpose,
                "inputs": rows, "expect": [[e.metric, e.low, e.high] for e in self.entry.expect]}

    def check(self, values):
        """Return the values if the operation takes exactly these and the list allows them."""
        known = {f.name: f for f in self.fields}
        if type(values) is not dict or not {f.name for f in self.fields if f.required} <= values.keys() <= known.keys():
            raise Refused("other-inputs")
        for name, value in values.items():
            limit = self.limits(name)
            if not known[name].accepts(value) or limit and not limit.allows(value):
                raise Refused("outside-limits")
        return {name: values[name] for name in sorted(values)}


@dataclass(frozen=True, slots=True)
class Candidate:
    """One suggestion about one node. id identifies the facts. The words are not among them."""

    goal: str
    revision: int
    source: str
    controller: str
    app: str
    operation: str
    node: str
    kind: str
    schema: str
    inputs: str    # canonical JSON
    open: tuple[str, ...]
    expect: tuple[tuple[str, float, float], ...]
    evidence: tuple[str, ...]
    uncertainty: float | None
    issued_at: float
    valid_until: float
    purpose: str = ""
    authorized: bool = field(default=False, init=False)

    @property
    def values(self):
        return json.loads(self.inputs)

    @property
    def what(self):
        """Identify what would be done, whenever and by whomever it was suggested."""
        return self.controller, self.operation, self.node, self.inputs

    def _facts(self):
        doc = asdict(self)
        del doc["purpose"], doc["inputs"]
        return doc | {"values": self.values}

    @property
    def id(self):
        return hashlib.sha256(json.dumps(self._facts(), sort_keys=True).encode()).hexdigest()

    def document(self):
        return json.loads(json.dumps(self._facts() | {"id": self.id, "purpose": self.purpose}))


class CandidateDesk:
    """Knows the list and the suggestions that a person may still be looking at.

    entries are the configured operations. places maps a resource to its controller and node.
    """

    def __init__(self, book, context, entries, places, *, clock):
        self._book, self._context, self._entries = book, context, tuple(entries)
        self._places, self._clock = places, clock
        self._open, self._waiting, self._held = {}, {}, {}

    def offers(self, resource):
        """Return the listed operations that fit this node now, in the order of the list."""
        controller, node = self._places[resource]
        found = []
        for entry in self._entries:
            if entry.controller in (None, controller) and (not entry.nodes or node in entry.nodes):
                offer = self._offer(entry, controller, node)
                if offer:
                    found.append(offer)
        return tuple(found)

    def _offer(self, entry, controller, node):
        found = self._context.snapshot(partial=True)
        name = f"{entry.app}_{entry.operation}"
        row = next((r for r in found.operations if (r.controller, r.app, r.name) == (controller, entry.app, name)), None) if found else None
        if row is None or row.kind not in KINDS or node not in row.nodes or row.claim.availability != "available":
            return None
        app = next(a for a in found.applications if (a.controller, a.name) == (controller, entry.app))
        wanted = inputs(row)
        if app.state != "running" or wanted.unsupported:
            return None
        return Offer(entry, controller, node, name, row.kind, row.digest,
                     tuple(f for f in wanted.fields if f.name not in (NODE, *RESERVED)),
                     tuple(f.name for f in wanted.fields if f.name in RESERVED), row.claim.until, row.schema)

    def find(self, resource, app, operation):
        """Return the offer that a person or a file names."""
        controller, node = self._places[resource]
        if not any((e.app, e.operation) == (app, operation) and e.controller in (None, controller)
                   and (not e.nodes or node in e.nodes) for e in self._entries):
            raise Refused("unlisted")
        offer = next((o for o in self.offers(resource) if (o.entry.app, o.entry.operation) == (app, operation)), None)
        if offer is None:
            raise Refused("not-offered")
        return offer

    def make(self, view, offer, values, *, source, purpose="", uncertainty=None, evidence=()):
        """Return the candidate for one goal, or raise Refused."""
        _require(type(purpose) is str and len(purpose) <= MAX_WORDS, "invalid purpose")
        _require(uncertainty is None or _number(uncertainty) and 0 <= uncertainty <= 1, "invalid uncertainty")
        now, chosen = self._clock(), offer.check(values)
        return Candidate(
            view.goal.record_id, view.revision, source, offer.controller, offer.entry.app, offer.name, offer.node, offer.kind,
            offer.digest, json.dumps(chosen, sort_keys=True), offer.open, tuple((e.metric, e.low, e.high) for e in offer.entry.expect),
            tuple(evidence), uncertainty, now, min(now + offer.entry.lifetime, view.goal.expires_at.timestamp()), purpose)

    def keep(self, candidate):
        """Remember it as open. A newer one about the same operation takes its place."""
        key = candidate.goal, candidate.operation
        self._open.pop(key, None)
        while len(self._open) >= MAX_OPEN:
            del self._open[next(iter(self._open))]
        self._open[key] = candidate

    def withdraw(self, candidate):
        """Forget a suggestion that a later stage did not let through."""
        self._held = {goal: c for goal, c in self._held.items() if c.id != candidate.id}
        self._open = {key: c for key, c in self._open.items() if c.id != candidate.id}

    def open(self):
        """Return (candidate, why it no longer stands or None) for those that are not over."""
        now = self._clock()
        self._open = {key: c for key, c in self._open.items() if now < c.valid_until}
        return [(c, self.objection(c)) for c in self._open.values()]

    def objection(self, candidate):
        """Say why a candidate must not be used any more, or return None. None permits nothing."""
        view = self._book.inspect(candidate.goal)
        if view.revision != candidate.revision or view.terminal_reason:
            return "goal"
        if self._clock() >= candidate.valid_until:
            return "expired"
        offer = next((o for o in self.offers(view.goal.resource_id) if o.name == candidate.operation), None)
        if offer is None:
            return "not-offered"
        if offer.digest != candidate.schema:
            return "changed-schema"
        try:
            offer.check(candidate.values)
        except Refused as no:
            return str(no)
        return None

    def hold(self, candidate):
        """Suggest exactly this again until a person has answered, or until it no longer stands."""
        self._held.pop(candidate.goal, None)
        while len(self._held) >= MAX_OPEN:
            del self._held[next(iter(self._held))]
        self._held[candidate.goal] = candidate

    def held(self, goal):
        """Return the suggestion that waits for a person, if it still stands."""
        found = self._held.get(goal)
        if found is not None and self.objection(found):
            del self._held[goal]
            return None
        return found

    # What an operator or a file brings waits for the next review of its goal

    def hand_in(self, candidate):
        while len(self._waiting) >= MAX_OPEN:
            del self._waiting[next(iter(self._waiting))]
        self._waiting[candidate.goal] = candidate

    def waiting(self, goal):
        return goal in self._waiting

    def take(self, goal):
        """Return what was handed in. It goes before one that waits."""
        if goal in self._waiting:
            self._held.pop(goal, None)
        return self._waiting.pop(goal, None)
