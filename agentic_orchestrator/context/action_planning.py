"""Turns a provider's plan into recommendations that a person can review.

A step is linked to a configured action only if a reviewed entry names exactly this operation, in
this version, for this node, and every value fits what the separate guard allows. The entry holds
the target that the guard shows for the action, and it is only compared here. Anything less certain
stays advice, and anything that contradicts the entry is refused. Nothing here can approve or send
an action, and the guard and the app check everything again on their own.
"""

from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
import json
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import LIMIT, _number
from ..observation.metrics import _environment, _require, _tuple, load
from ..reasoning.context import TurnContext
from ..reasoning.context_reasoner import ContextAdvice
from .builder import Refused
from .contracts import _name, canonical, ref
from .correlation import evidence
from .normalization import inputs
from .semantics import _DIGEST

SCHEMA = "action-recommendation/1"
TARGET = "guard-target/1"
VERSION = 1
MAX_CONFIG = 1 << 18
MAX_LIFETIME = 3600    # as for an action request
MAX_ISSUED = 256
OWNED = {"action", "expires_at"}    # inputs that only the guard may set
STATUS = "linked", "advisory", "abstained"
KINDS = {"command": "direct-command", "read": "not-an-action", "inspection": "not-an-action"}


# Trusted entries

@dataclass(frozen=True, slots=True)
class Expected:
    """What should be observed afterwards: a fixed range, or one around a proposed parameter."""

    metric: str
    unit: str
    low: float | None = None
    high: float | None = None
    parameter: str | None = None
    within: float | None = None

    def __post_init__(self):
        _identifier(self.metric)
        _require(type(self.unit) is str and self.unit, "invalid unit")
        if self.parameter is None:
            _require(_number(self.low) and _number(self.high) and self.low <= self.high
                     and self.within is None, "invalid range")
        else:
            _require(_number(self.within) and self.within >= 0 and self.low is self.high is None,
                     "invalid range")

    def range(self, values):
        if self.parameter is None:
            return self.metric, self.unit, self.low, self.high
        value = values[self.parameter]
        return self.metric, self.unit, value - self.within, value + self.within


@dataclass(frozen=True, slots=True)
class Action:
    """One reviewed entry. target is what the guard shows, as canonical JSON."""

    target: str
    controller: str
    sha256: str
    effect: str
    requires: tuple[str, ...]
    expect: tuple[Expected, ...]
    lifetime: float

    def __post_init__(self):
        _identifier(self.controller)
        _identifier(self.effect)
        _require(type(self.sha256) is str and _DIGEST.fullmatch(self.sha256), "invalid digest")
        _require(_number(self.lifetime) and 0 < self.lifetime <= MAX_LIFETIME, "invalid lifetime")
        for name in _tuple(self.requires, str, LIMIT):
            _identifier(name)
        limits, readings = _target(load(self.target, MAX_CONFIG))
        _tuple(self.expect, Expected, LIMIT, 1)
        _require(len({e.metric for e in self.expect}) == len(self.expect), "repeated metric")
        for item in self.expect:
            _require(item.metric in readings and readings[item.metric]["unit"] == item.unit,
                     "the guard does not read this metric in this unit")
            _require(item.parameter is None or "low" in limits.get(item.parameter, ()),
                     "expected a numeric parameter")

    @property
    def doc(self):
        return json.loads(self.target)

    @property
    def name(self):
        return self.doc["action"]["name"]

    @property
    def link(self):
        """Identify exactly the target that was reviewed."""
        return sha256(self.target.encode()).hexdigest()

    @property
    def key(self):
        """Return the operation and the node that this is about."""
        row = self.doc["action"]
        return ref("operation", self.controller, row["app"], f"{row['app']}_{row['operation']}"), str(row["node"])


def _target(doc):
    """Check the form of a guard's target. Return its parameters and readings."""
    _require(type(doc) is dict and doc.keys() == {
        "schema", "approver", "environment", "controller", "orchestrator", "assurance", "window", "action"}
        and doc["schema"] == TARGET, "unsupported target")
    _require(doc["environment"].keys() == {"type", "id"} and doc["environment"]["type"] != "twin",
             "invalid environment")
    _environment(doc["environment"]["type"], doc["environment"]["id"])
    _require(doc["controller"].keys() == {"host", "port"} and type(doc["controller"]["port"]) is int,
             "invalid controller")
    _name(doc["controller"]["host"])
    row = doc["action"]
    _require(row.keys() == {"name", "app", "operation", "node", "resource", "parameters", "readings"}
             and type(row["node"]) is int, "invalid action")
    _identifier(row["name"])
    _identifier(row["resource"])
    _name(row["app"])
    _name(row["operation"])
    limits, readings = row["parameters"], row["readings"]
    _require(len(limits) <= LIMIT and not limits.keys() & {*OWNED, "node_id"}, "invalid parameters")
    for allowed in limits.values():
        if allowed.keys() == {"choices"}:
            _require(type(allowed["choices"]) is list and allowed["choices"]
                     and all(type(c) is str for c in allowed["choices"]), "invalid choices")
        else:
            _require(allowed.keys() == {"low", "high"} and all(map(_number, allowed.values()))
                     and allowed["low"] <= allowed["high"], "invalid limits")
    _require(readings and all(where.keys() == {"field", "unit"} for where in readings.values()),
             "invalid readings")
    return limits, readings


def read_actions(raw):
    """Decode trusted entries. An operation has at most one entry for a node."""
    doc = load(raw, MAX_CONFIG)
    _require(type(doc) is dict and doc.keys() == {"version", "actions"} and type(doc["version"]) is int
             and doc["version"] == VERSION and type(doc["actions"]) is list
             and 0 < len(doc["actions"]) <= LIMIT, "invalid actions")
    try:
        found = tuple(Action(**item | {
            "target": canonical(item["target"]),
            "requires": tuple(item["requires"]) if type(item["requires"]) is list else None,
            "expect": tuple(Expected(**e) for e in item["expect"])}) for item in doc["actions"])
        _require(len({a.name for a in found}) == len({a.key for a in found}) == len(found), "repeated action")
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid action") from exc
    return found


# Recommendations

@dataclass(frozen=True, slots=True)
class Recommendation:
    """What one step of a plan amounts to. It is for a person and permits nothing.

    status is linked if a configured action fits, advisory if something about it is not certain, and
    abstained if it must not be considered. action and link name the configured action and the
    guard's target only if it is linked. words are the provider's own and prove nothing.
    """

    goal: str
    revision: int
    generation: int
    environment: tuple[str, str]
    step: int
    status: str
    reason: str | None
    operation: str
    resource: str
    uncertainty: float
    evidence: tuple[str, ...]
    issued_at: float
    valid_until: float
    sha256: str | None = None
    controller: str | None = None
    app: str | None = None
    node: str | None = None
    effect: str | None = None
    parameters: tuple[tuple[str, float | int | bool | str | None], ...] = ()
    prerequisites: tuple[tuple[str, bool], ...] = ()
    expect: tuple[tuple[str, str, float, float], ...] = ()
    action: str | None = None
    link: str | None = None
    words: tuple[str, ...] = ()
    authorized: bool = field(default=False, init=False)

    def _doc(self):
        doc = asdict(self) | {"schema": SCHEMA}
        doc["provider_words"] = doc.pop("words")
        return doc

    @property
    def id(self):
        """Identify the facts. The provider's words are not among them."""
        doc = self._doc()
        del doc["provider_words"]
        return sha256(canonical(doc).encode()).hexdigest()

    def encode(self):
        return canonical(self._doc() | {"id": self.id})

    def explain(self):
        """Describe the facts for a person, without any words of the provider."""
        lines = [f"Goal {self.goal}, revision {self.revision}, step {self.step}: {self.status}"
                 + (f" ({self.reason})" if self.reason else ""),
                 f"Operation: {self.operation}" + (f", version {self.sha256[:12]}" if self.sha256 else ""),
                 f"Resource: {self.resource}" + (f", node {self.node}" if self.node else "")]
        lines += [f"Value: {name} = {'open' if value is None else value}" for name, value in self.parameters]
        lines += [f"Effect: {self.effect}"] if self.effect else []
        lines += [f"Needed: {name}: {'yes' if met else 'no'}" for name, met in self.prerequisites]
        lines += [f"Expected afterwards: {metric} from {low} to {high} {unit}"
                  for metric, unit, low, high in self.expect]
        lines += [f"Evidence: {', '.join(self.evidence)}", f"Uncertainty: {self.uncertainty}"]
        if self.action:
            lines.append(f"Configured action: {self.action}")
        return "\n".join([*lines, "Nothing has been sent or approved."])


class _Stop(Exception):
    def __init__(self, status, reason):
        self.status, self.reason = status, reason


def _advise(condition, reason):
    if not condition:
        raise _Stop("advisory", reason)


def _refuse(condition, reason):
    if not condition:
        raise _Stop("abstained", reason)


class ActionPlanner:
    """Compares plans with reviewed entries. It remembers what it linked until that ends.

    A restart forgets all of it, so nothing from an earlier session stands.
    """

    def __init__(self, turns, actions, *, clock=time.time):
        _require(type(turns) is TurnContext, "expected turns")
        self._turns, self._clock = turns, clock
        self._actions = {a.key: a for a in _tuple(actions, Action, LIMIT, 1)}
        self._issued = {}

    def recommend(self, advice, others=()):
        """Return one recommendation for each step of a plan, or none if there is no plan.

        others are recommendations that a person may still be looking at, also of other goals.
        """
        _require(type(advice) is ContextAdvice, "expected advice")
        _tuple(others, Recommendation, MAX_ISSUED)
        if advice.response is None or not advice.response.plan:
            return ()
        prepared, now = advice.prepared, self._clock()
        stale = self._turns.objection(prepared)
        rows = [self._one(advice, n, step, now, stale) for n, step in enumerate(advice.response.plan, 1)]
        rows = self._compared(rows, [o for o in others if o.status == "linked" and now < o.valid_until])
        for row in rows:
            if row.status == "linked":
                self._remember(row, prepared.review, now)
        return tuple(rows)

    def objection(self, found):
        """Say why a recommendation must not be used any more, or return None. None permits nothing."""
        _require(type(found) is Recommendation, "expected recommendation")
        if found.status != "linked":
            return "not-linked"
        known = self._issued.get(found.id)
        if known is None:
            return "unknown"
        _, review, basis = known
        now = self._clock()
        if not found.issued_at <= now < found.valid_until:
            return "expired"
        if self._turns.moved(basis):
            return "context-changed"
        needed = {name.partition(":")[2] for name, _ in found.prerequisites if name.startswith("evidence:")}
        try:
            there = {r.metric for r in evidence(self._turns.collector)
                     if r.raw and r.place in {x.place for x in review.readings} and self._turns.usable(review, r)}
            self._turns.expires(review)
        except Refused as no:
            return no.reason
        return None if needed <= there else "missing-evidence"

    def _remember(self, row, review, now):
        self._issued = {k: v for k, v in self._issued.items() if now < v[0].valid_until}
        while len(self._issued) >= MAX_ISSUED:
            del self._issued[next(iter(self._issued))]
        self._issued[row.id] = row, review, self._turns.basis(row.operation, ref(
            "membership", row.controller, row.app, row.node))

    # One step

    def _one(self, advice, number, step, now, stale):
        response, prepared = advice.response, advice.prepared
        review, items = prepared.review, {item.id: item for item in prepared.view.items}
        facts = {"operation": items[step.operation].ref}
        try:
            _refuse(stale is None, stale)
            self._check(review, step, facts, now)
            status, reason = "linked", None
        except _Stop as stop:
            status, reason = stop.status, stop.reason
            if status == "abstained":    # keep only what it was about
                facts = {"operation": facts["operation"]}
            for name in ("action", "link", "expect"):
                facts.pop(name, None)
        until = facts.pop("until", now if status == "abstained" else prepared.view.valid_until)
        return Recommendation(
            goal=response.goal, revision=response.revision, generation=response.generation,
            environment=(review.environment_type, review.environment_id), step=number, status=status,
            reason=reason, resource=review.readings[0].resource, uncertainty=response.uncertainty,
            evidence=tuple(items[key].ref for key in response.cites if items[key].kind == "evidence"),
            issued_at=now, valid_until=until, words=(response.rationale, step.purpose), **facts)

    def _check(self, review, step, facts, now):
        """Add the facts of one step. Stop where it is not certain or not allowed."""
        found, node = self._turns.snapshot(), self._turns.node(review)
        operation, place = found.find(facts["operation"]), found.find(node)
        _refuse(operation.kind not in KINDS, KINDS.get(operation.kind))
        _refuse(place.controller == operation.controller and place.node in operation.nodes, "another-node")
        facts |= {"sha256": operation.digest, "controller": operation.controller, "app": operation.app,
                  "node": place.node}
        wanted = inputs(operation)
        _advise(operation.kind == "operation" and not wanted.unsupported
                and len(wanted.fields) == len(step.inputs), "unsupported-operation")
        values = dict(zip((f.name for f in wanted.fields), step.inputs))
        _refuse(all(values.get(name) is None for name in OWNED), "reserved-input")
        wanted_node = values.pop("node_id", None)    # an open one means the node of the goal, but 0 is a node
        _refuse(wanted_node is None or str(wanted_node) == place.node, "another-node")
        facts["parameters"] = tuple((name, value) for name, value in values.items() if name not in OWNED)
        self._mapped(review, found, operation, place, wanted, facts, now)

    def _mapped(self, review, found, operation, place, wanted, facts, now):
        """Compare with the entry for this operation and node."""
        action = self._actions.get((operation.ref, place.node))
        _advise(action, "unlisted")
        target, values = action.doc, dict(facts["parameters"])
        owner = found.find(ref("controller", operation.controller))
        origin = "http://{host}:{port}".format(**target["controller"])
        _refuse((target["environment"]["type"], target["environment"]["id"])
                == (review.environment_type, review.environment_id)
                and origin in (owner.origin, owner.origin + ":80")
                and target["action"]["resource"] == review.readings[0].resource, "another-target")
        _advise(operation.digest == action.sha256, "changed-schema")
        limits = target["action"]["parameters"]
        names = {f.name for f in wanted.fields}
        # The guard accepts only an operation with exactly these inputs, all of them required.
        _refuse(names == {*OWNED, "node_id", *limits} and all(f.required for f in wanted.fields), "another-target")
        effect, basis = found.meaning(operation.ref, "effect")
        _advise(effect is not None, "uncertain-effect")
        facts["effect"] = effect
        _advise(effect == action.effect, "another-effect")
        fields = {f.name: f for f in wanted.fields}
        _refuse(all(value is None or fields[name].accepts(value) and _allowed(limits[name], value)
                    for name, value in values.items()), "outside-limits")
        there = {r.metric for r in review.readings}
        app = found.find(ref("application", operation.controller, operation.app))
        facts["prerequisites"] = (("application-running", app.state == "running"),
                                  *((f"evidence:{name}", name in there) for name in action.requires))
        _advise(app.state == "running", "not-running")
        _advise(set(action.requires) <= there, "missing-evidence")
        _advise(None not in values.values(), "open-parameter")
        facts |= {"action": action.name, "link": action.link,
                  "expect": tuple(item.range(values) for item in action.expect),
                  "until": min(now + action.lifetime, self._turns.expires(review))}

    @staticmethod
    def _compared(rows, others):
        """Refuse steps that contradict each other or something that is still open."""
        result = list(rows)
        for n, row in enumerate(rows):
            if row.status != "linked":
                continue
            reasons = {_clash(row, o) for o in others} - {"repeated"}    # it may be recommended again
            reasons |= {_clash(row, o) for k, o in enumerate(rows) if o.status == "linked" and k != n
                        and (k < n or _clash(row, o) != "repeated")}
            reason = min(reasons - {None}, default=None)    # "conflicting" comes first
            if reason:
                result[n] = replace(row, status="abstained", reason=reason, action=None, link=None, expect=())
        return result


def _allowed(limit, value):
    if "choices" in limit:
        return type(value) is str and value in limit["choices"]
    return _number(value) and limit["low"] <= value <= limit["high"]


def _clash(one, other):
    """Say whether two linked recommendations are the same, contradict each other or neither."""
    if one.environment != other.environment:
        return None
    if (one.operation, one.node) == (other.operation, other.node):
        return "repeated" if one.parameters == other.parameters else "conflicting"
    if one.resource == other.resource:
        mine, theirs = ({row[0]: row for row in r.expect} for r in (one, other))
        if any(mine[metric] != theirs[metric] for metric in mine.keys() & theirs.keys()):
            return "conflicting"
    return None
