"""Builds the small packet that one turn may know about the network.

It holds what belongs to the node of the goal, and only what is current and verified. Records get
short IDs, and what they stand for stays here. Names that apps chose and words that people wrote
are left out unless the policy allows them. What is missing is said. Nothing in it is a permission.
"""

from dataclasses import dataclass, field
import json

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import LIMIT, _number
from ..observation.metrics import MetricObservation, _environment, _pairs, _require, _tuple, load
from ..reasoning.contract import Past
from .contracts import _SIMPLE, MAX_SCHEMA, Gap, Node, Snapshot, canonical, ref
from .correlation import Correlation
from .graph import STRUCTURE, graph
from .skill_selection import Match

SCHEMA = "network-view/1"
VERSION = 1
# In this order of importance
KINDS = ("node", "evidence", "application", "measurement", "operation", "relation", "correlation",
         "skill", "guidance", "history")
NEEDED = {"node", "evidence"}
TYPES = "number", "integer", "boolean", "string"
MAX_VIEW = 65536
MIN_VIEW = 512
MAX_KIND = 64
MAX_UNKNOWN = 32
MAX_INPUTS = 16
MAX_CONFIG = 1 << 16
MEANT = {"node": ("domain", "role"), "application": ("domain", "role"),
         "measurement": ("quantity", "unit", "direction", "time"), "operation": ("effect",)}
EXPECTED = {"node": ("domain",), "measurement": ("quantity", "unit"), "operation": ("effect",)}


class Refused(ValueError):
    """There is no view, for a short fixed reason."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _need(condition, reason):
    if not condition:
        raise Refused(reason)


@dataclass(frozen=True, slots=True)
class ViewPolicy:
    """What a view may contain, and how much.

    relations: kinds of stated relations to follow, for one step. names: names that apps chose.
    texts: purposes and constraints from reviewed profiles. domains: the only domains it may tell
    anything about, or None for all. A token has at least one byte, so max_bytes limits both.
    """

    kinds: tuple[str, ...] = KINDS
    max_bytes: int = 8192
    per_kind: int = 16
    relations: tuple[str, ...] = ()
    names: bool = False
    texts: bool = False
    domains: tuple[str, ...] | None = None

    def __post_init__(self):
        _tuple(self.kinds, str, len(KINDS))
        _require(NEEDED <= set(self.kinds) <= set(KINDS), "invalid kinds")
        for names in (self.kinds, self.relations, self.domains or ()):
            for name in _tuple(names, str, LIMIT):
                _identifier(name)
            _require(len(set(names)) == len(names), "repeated name")
        _require(self.domains is None or self.domains, "name a domain")
        _require(not set(self.relations) & {*STRUCTURE}, "not a stated relation")
        for value, least, most in ((self.max_bytes, MIN_VIEW, MAX_VIEW), (self.per_kind, 1, MAX_KIND)):
            _require(type(value) is int and least <= value <= most, "invalid size")
        _require(type(self.names) is bool and type(self.texts) is bool, "expected boolean")


@dataclass(frozen=True, slots=True)
class Guidance:
    """What a reviewed skill returned for some samples of a node. outputs hold plain values only."""

    skill: str
    version: str
    digest: str
    node: str
    outputs: tuple[tuple[tuple[str, float | int | bool | str], ...], ...]
    capabilities: tuple[str, ...]
    evidence: tuple[str, ...]
    valid_until: float

    def __post_init__(self):
        for value in (self.skill, self.version, self.digest, self.node,
                      *_tuple(self.capabilities, str, LIMIT), *_tuple(self.evidence, str, LIMIT, 1)):
            _identifier(value)
        for output in _tuple(self.outputs, tuple, LIMIT, 1):
            _require(0 < len(output) <= MAX_INPUTS, "invalid output")
            for value in _pairs(output).values():
                _require(type(value) is bool or _number(value)
                         or type(value) is str and _SIMPLE.fullmatch(value), "invalid output")
        _require(_number(self.valid_until), "invalid validity")

    @property
    def ref(self):
        """The reference that the skill itself has in a view."""
        return f"{self.skill}@{self.version}:{self.digest}"


@dataclass(frozen=True, slots=True)
class Turn:
    """What one turn is about. node is the reference of the goal's resource in the context.

    correlations, skills and history are results of the other parts for this turn, and guidance is
    what skills returned earlier. absent says why something that was asked for is not there, as
    (reference or metric, reason).
    """

    goal: str
    revision: int
    node: str
    environment: tuple[str, str]
    readings: tuple[MetricObservation, ...]
    missing: tuple[tuple[str, str], ...] = ()
    correlations: tuple[Correlation, ...] = ()
    skills: tuple[Match, ...] = ()
    history: tuple[Past, ...] = ()
    guidance: tuple[Guidance, ...] = ()
    absent: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        _identifier(self.goal)
        _identifier(self.node)
        _require(type(self.revision) is int and self.revision > 0, "invalid revision")
        _require(type(self.environment) is tuple and len(self.environment) == 2, "invalid environment")
        _environment(*self.environment)
        for reason in _pairs(self.missing).values():
            _identifier(reason)
        for pair in _tuple(self.absent, tuple, LIMIT):    # only known references are used
            _require(len(pair) == 2 and type(pair[0]) is str, "invalid reason")
            _identifier(pair[1])
        for rows, kind in ((self.readings, MetricObservation), (self.correlations, Correlation),
                           (self.skills, Match), (self.history, Past), (self.guidance, Guidance)):
            _tuple(rows, kind, LIMIT)


@dataclass(frozen=True, slots=True)
class Item:
    """One entry. facts is canonical JSON. ref says what the ID stands for and is not encoded."""

    id: str
    kind: str
    ref: str
    facts: str
    until: float
    rests: tuple[str, ...] = ()    # records of the context
    needs: tuple[str, ...] = ()    # IDs that must be there too


@dataclass(frozen=True, slots=True)
class ContextView:
    """The packet. encode() gives the only text that a provider may see."""

    goal: str
    revision: int
    generation: int
    issued_at: float
    valid_until: float
    items: tuple[Item, ...]
    open: tuple[tuple[str, str], ...]       # (ID, what is not known about it)
    unknown: tuple[tuple[str, str], ...]    # the same for anything without an ID
    left_out: tuple[tuple[str, int], ...]
    withheld: tuple[str, ...]
    external: bool
    authorized: bool = field(default=False, init=False)

    @property
    def refs(self):
        """Return (ID, reference) pairs, for local use only."""
        return tuple((item.id, item.ref) for item in self.items)

    @property
    def basis(self):
        """Return the records of the context that the view rests on."""
        return tuple(sorted({key for item in self.items for key in item.rests}))

    def encode(self):
        about = {}
        for name, what in self.open:
            about.setdefault(name, []).append(what)
        doc = {"schema": SCHEMA, "goal": self.goal, "revision": self.revision,
               "generation": self.generation, "issued_at": self.issued_at,
               "valid_until": self.valid_until, "unknown": self.unknown,
               "left_out": dict(self.left_out),
               "items": [{"id": i.id, "kind": i.kind, **json.loads(i.facts),
                          **({"unknown": about[i.id]} if i.id in about else {})} for i in self.items]}
        if self.withheld:
            doc["withheld"] = self.withheld
        return canonical(doc)


class ContextBuilder:
    """Selects by fixed rules. Without an external policy, no view for outside can be built."""

    def __init__(self, local=ViewPolicy(), external=None):
        _require(type(local) is ViewPolicy, "expected policy")
        _require(external is None or type(external) is ViewPolicy and external.domains is not None,
                 "an external policy must name its domains")
        self._local, self._external = local, external

    @classmethod
    def read(cls, raw):
        """Build from a trusted JSON document."""
        doc = load(raw, MAX_CONFIG)
        _require({"version", "local"} <= doc.keys() <= {"version", "local", "external"}
                 and type(doc["version"]) is int and doc["version"] == VERSION, "invalid view policies")
        try:
            return cls(*(ViewPolicy(**{name: tuple(value) if type(value) is list else value
                                       for name, value in doc[part].items()})
                         for part in ("local", "external") if part in doc))
        except (AttributeError, TypeError) as exc:
            raise ValueError("invalid view policies") from exc

    def build(self, turn, found, now, *, external=False):
        """Return the view of one turn, or raise Refused."""
        _require(type(turn) is Turn and (found is None or type(found) is Snapshot), "expected a turn")
        policy = self._external if external else self._local
        _need(policy, "not-shared")
        _need(found and found.current(now), "no-context")
        return _Selection(policy, turn, found, now).view(external)


class _Selection:
    """The work for one view."""

    def __init__(self, policy, turn, found, now):
        self.policy, self.turn, self.found, self.now = policy, turn, found, now
        self.net = graph(found, now)
        self.items, self.open, self.ids, self.counts, self.said = [], set(), {}, {}, {}
        self.unknown = sorted(turn.missing)    # first, because the goal needs these
        for row in found.meanings:
            if row.claim.current(now):
                self.said.setdefault((row.subject, row.term), []).append(row)

    def view(self, external):
        self._check()
        for collect in (self._node, self._evidence, self._apps, self._relations, self._gaps,
                        self._correlations, self._skills, self._guidance, self._history, self._absent):
            collect()
        rank = {kind: n for n, kind in enumerate(KINDS)}
        wanted = sorted(self.items, key=lambda item: rank[item.kind])    # keeps the order within a kind
        chosen, full = [item for item in wanted if item.kind in NEEDED], set(NEEDED)
        view = self._made(chosen, wanted, external)
        _need(self._fits(view), "oversized")
        for item in wanted:
            if item.kind in full or not {i.id for i in chosen}.issuperset(item.needs):
                continue
            larger = self._made([*chosen, item], wanted, external)
            if (self._fits(larger)
                    and sum(i.kind == item.kind for i in chosen) < self.policy.per_kind):
                chosen.append(item)
                view = larger
            else:
                full.add(item.kind)    # the first that does not fit ends its kind
        return view

    def _fits(self, view):
        return len(view.encode()) <= self.policy.max_bytes    # the text is ASCII

    def _made(self, chosen, wanted, external):
        ids, left = {item.id for item in chosen}, {}
        for item in wanted:
            if item.id not in ids:
                left[item.kind] = left.get(item.kind, 0) + 1
        withheld = set(KINDS) - set(self.policy.kinds)
        if not self.turn.guidance:
            withheld -= {"guidance"}
        unknown = tuple(dict.fromkeys(self.unknown))
        if len(unknown) > MAX_UNKNOWN:
            unknown = (*unknown[:MAX_UNKNOWN - 1], ("network", "more-is-unknown"))
        return ContextView(
            self.turn.goal, self.turn.revision, self.found.generation, self.now,
            min([self.found.valid_until, *(item.until for item in chosen)]), tuple(chosen),
            tuple(sorted(pair for pair in self.open if pair[0] in ids)), unknown,
            tuple(sorted(left.items())), tuple(sorted(withheld)), external)

    def _check(self):
        turn, node = self.turn, self.net.find(self.turn.node)
        _need(type(node) is Node, "unknown-node")
        owner = self.net.find(ref("controller", node.controller))
        _need(owner, "unknown-node")
        _need((owner.environment_type, owner.environment_id) == turn.environment, "another-environment")
        _need(turn.readings, "no-evidence")
        _need(all((r.environment_type, r.environment_id) == turn.environment and r.resource == turn.readings[0].resource
                  and (r.resource == turn.node or ref("node", node.controller, r.node) == turn.node)
                  for r in turn.readings), "foreign-evidence")
        _need(all(r.measured_at <= self.now < r.valid_until for r in turn.readings), "stale-evidence")
        _need(all(row.subject == turn.node for row in turn.correlations)
              and all(row.node == turn.node for row in (*turn.skills, *turn.guidance)), "another-node")
        _need(self._open(self.net.domain(turn.node)), "not-shared")
        self.owner = node.controller

    def _open(self, domain):
        """Say whether the policy lets anything about a domain be told. An unknown one may be anything."""
        return self.policy.domains is None or domain in self.policy.domains

    def _closed(self, key):
        """Say whether a record is stated to belong to a domain that must not be told."""
        return not all(self._open(m.value) for m in self.said.get((key, "domain"), ()))

    # Entries

    def _add(self, kind, key, facts, until, rests=(), needs=()):
        """Give an entry the next ID of its kind, and return the ID. None if the kind is not allowed."""
        if kind not in self.policy.kinds:
            return None
        self.counts[kind] = self.counts.get(kind, 0) + 1
        name = f"{kind[0]}{self.counts[kind]}"
        self.ids[key] = name
        self.items.append(Item(name, kind, key, canonical(facts), until, tuple(rests), tuple(needs)))
        return name

    def _record(self, kind, row, facts, needs=()):
        """Add a record of the context with what is said about it, if its domain may be told."""
        if self._closed(row.ref):
            if kind in self.policy.kinds:
                self.open.add((self.ids[self.turn.node], f"withheld-{kind}"))
            return None
        said, until, missing = {}, row.claim.until, []
        texts = {"node": ("constraint",), "application": ("purpose", "constraint"),
                 "operation": ("constraint",)}.get(kind, ()) if self.policy.texts else ()
        for term in (*MEANT[kind], *texts):
            rows = self.said.get((row.ref, term), ())
            if len({m.value for m in rows}) == 1:
                said[term] = rows[0].value
                until = min([until, *(m.claim.until for m in rows)])
            elif rows:
                missing.append(f"disputed-{term}")
            elif term in EXPECTED.get(kind, ()):
                missing.append(term)
        name = self._add(kind, row.ref, {**facts, **said}, until, (row.ref,), needs)
        if name:
            self.open |= {(name, term) for term in missing}
        return name

    def _named(self, name):
        """Return a name that an app chose, if that is allowed and it cannot hold a sentence."""
        return {"name": name} if self.policy.names and _SIMPLE.fullmatch(name) else {}

    def _node(self):
        row = self.net.find(self.turn.node)
        self._record("node", row, self._named(row.node))

    def _evidence(self):
        for r in sorted(self.turn.readings, key=lambda r: (r.metric, -r.measured_at, r.observation_id)):
            facts = {"metric": r.metric, "unit": r.unit, "value": r.value, "measured_at": r.measured_at,
                     "valid_until": r.valid_until}
            if r.labels:
                facts["labels"] = dict(r.labels)
            if r.quality is not None:
                facts["quality"] = r.quality
            self._add("evidence", r.observation_id, facts, r.valid_until)

    def _apps(self):
        """Add the apps of this node, with what they offer for exactly this node."""
        node = self.net.find(self.turn.node)
        members = {m.app: m for m in self.found.memberships
                   if (m.controller, m.node) == (node.controller, node.node) and self.net.find(m.ref)}
        # The network model limits these numbers. What does not fit in a view is counted.
        apps = [a for a in self.found.applications if a.controller == node.controller
                and a.name in members and self.net.find(a.ref)]
        for app in apps:
            member = members[app.name]
            facts = {"reads": member.reads, "controls": member.controls, **self._named(app.name)}
            if app.state is not None and self.policy.names:
                facts["state"] = app.state
            self._record("application", app, facts)
        # What a withheld app offers is withheld with it.
        offered = {app.name: self.ids.get(app.ref) for app in apps if not self._closed(app.ref)}
        self._offers(node, offered, "measurement", self.found.measurements)
        self._offers(node, offered, "operation", self.found.operations)

    def _offers(self, node, offered, kind, rows):
        """Keep the order of the snapshot and the link to the app, if shown."""
        for row in rows:
            if row.controller != node.controller or row.app not in offered or not self.net.find(row.ref):
                continue
            owner = offered[row.app]
            nodes = row.nodes if kind == "operation" else (row.node,)
            if node.node not in nodes:
                if not nodes and owner and kind in self.policy.kinds:
                    self.open.add((owner, "operation-without-node"))
                continue
            facts = {**({"application": owner} if owner else {}), **self._named(row.name)}
            needs = (owner,) if owner else ()
            if kind == "operation":
                self._operation(row, facts, needs)
            else:
                self._record(kind, row, facts, needs)

    def _operation(self, row, facts, needs):
        facts["access"] = row.kind
        inputs = self._inputs(row.schema)
        if inputs is not None:
            facts["inputs"] = inputs
        name = self._record("operation", row, facts, needs)
        if name and inputs is None:
            self.open.add((name, "inputs"))

    def _inputs(self, raw):
        """Describe simple inputs without any words of the schema, or return None."""
        doc = json.loads(raw)
        rows, required = doc.get("properties", {}), doc.get("required", [])
        if (not doc.keys() <= {"type", "properties", "required", "title", "description", "additionalProperties"}
                or type(rows) is not dict or len(rows) > MAX_INPUTS or type(required) is not list
                or type(doc.get("additionalProperties", False)) is not bool):
            return None
        found = []
        for name, row in sorted(rows.items()):
            if (type(row) is not dict or row.get("type") not in TYPES or not row.keys() <= {
                    "type", "minimum", "maximum", "enum", "title", "description", "default"}):
                return None
            facts = {**self._named(name), "type": row["type"], "required": name in required}
            for limit in ("minimum", "maximum"):
                if limit in row:
                    if not _number(row[limit]):
                        return None
                    facts[limit] = row[limit]
            if "enum" in row:
                if type(row["enum"]) is not list:
                    return None
                plain = all(_number(v) or type(v) is str and _SIMPLE.fullmatch(v) for v in row["enum"])
                shown = self.policy.names and plain and len(row["enum"]) <= MAX_INPUTS
                facts["choices"] = row["enum"] if shown else len(row["enum"])
            found.append(facts)
        return found

    def _relations(self):
        me, kinds = self.turn.node, self.policy.relations
        if not kinds or "relation" not in self.policy.kinds:
            return
        name = self.ids[me]
        if self.net.disputes(me, *kinds):
            self.open.add((name, "disputed-relation"))
        found = self.net.links(me, *kinds)
        if not found.complete:
            self.open.add((name, "more-relations"))
        for edge in found.items:
            other = self.net.find(edge.target if edge.source == me else edge.source)
            domain = self.net.domain(other.ref)
            if not self._open(domain):
                self.open.add((name, "withheld-relation"))
                continue
            facts = {"relation": edge.kind, "direction": "both" if not edge.directed
                     else "out" if edge.source == me else "in"}
            if domain:
                facts["other_domain"] = domain
            if self.policy.names and _SIMPLE.fullmatch(other.node):
                facts["other"] = other.node
            if edge.claim.confidence is not None:
                facts["confidence"] = edge.claim.confidence
            self._add("relation", edge.ref, facts, min(edge.claim.until, other.claim.until), (edge.ref,))

    def _correlations(self):
        for row in sorted(self.turn.correlations, key=lambda c: c.policy):
            if "correlation" not in self.policy.kinds:
                return
            if row.status == "unknown":
                self.unknown.append((row.policy, row.reason or "unknown"))
                continue
            until = self.found.valid_until if row.valid_until is None else row.valid_until
            if not row.at <= self.now < until or not all(map(self._stated, row.links)):
                self.unknown.append((row.policy, "stale"))
                continue
            support = [self.ids[key] for key in row.support if key in self.ids]
            facts = {"policy": row.policy, "status": row.status, "means": row.means, "valid_until": until,
                     "support": sorted(support), "other_support": len(row.support) - len(support)}
            if row.outcome is not None:
                facts["outcome"] = row.outcome
            self._add("correlation", f"{row.policy}@{row.at}", facts, until, row.links, sorted(support))

    def _stated(self, key):
        """Say whether a relation is used in the current graph."""
        row = self.found.find(key)
        return row is not None and row.claim.current(self.now) and key not in self.net.left_out

    def _skills(self):
        for row in sorted(self.turn.skills, key=lambda m: m.skill):
            if "skill" not in self.policy.kinds or row.reason is not None:
                continue
            uses = [self.ids.get(key) for key in (*row.capabilities, *row.evidence)]
            if not self.now < row.valid_until or None in uses:
                self.unknown.append((row.skill, "stale"))
                continue
            self._add("skill", f"{row.skill}@{row.version}:{row.digest}", {
                "skill": row.skill, "version": row.version, "outputs": row.outputs, "uses": sorted(uses),
                "valid_until": row.valid_until}, row.valid_until, row.capabilities, sorted(uses))

    def _guidance(self):
        for row in sorted(self.turn.guidance, key=lambda g: g.skill):
            if self.now < row.valid_until and all(key in self.ids for key in row.capabilities):
                uses = [self.ids[key] for key in (*row.capabilities, *row.evidence) if key in self.ids]
                self._add("guidance", f"guidance:{row.ref}", {
                    "skill": row.skill, "version": row.version, "outputs": [dict(o) for o in row.outputs],
                    "uses": sorted(uses), "older_evidence": sum(key not in self.ids for key in row.evidence),
                    "valid_until": row.valid_until}, row.valid_until, row.capabilities, sorted(uses))

    def _absent(self):
        metrics = dict(self.turn.missing)
        for key, reason in self.turn.absent:
            if key in self.ids:
                self.open.add((self.ids[key], reason))
            elif key in metrics:
                self.unknown.append((key, reason))

    def _history(self):
        for row in sorted(self.turn.history, key=lambda p: (-p.observed_at, p.ref)):
            if self.now < row.valid_until:
                self._add("history", f"history:{row.ref}", {
                    "past": True, "decision": row.decision, "category": row.category,
                    "observed_at": row.observed_at, "confidence": row.confidence}, row.valid_until)

    def _gaps(self):
        """Say what could not be read, if it concerns this node or the whole controller."""
        for gap in self.found.gaps:
            _require(type(gap) is Gap, "expected gap")
            if gap.subject == ref("controller", self.owner):
                self.unknown.append(("network", gap.reason))
            elif self.ids.get(gap.subject):
                self.open.add((self.ids[gap.subject], gap.reason))
