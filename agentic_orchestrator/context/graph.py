"""One snapshot as a graph with bounded questions.

Apps, nodes, measurements and operations are joined as their records say. Nodes are joined to
each other only by stated relations. Sharing an app, a controller, a name or a domain connects
nothing. A question that no statement answers has the answer unknown, which is not a no.
"""

from collections import deque
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping, Protocol, runtime_checkable

from ..observation.metrics import _require
from .contracts import (Application, Claim, Gap, Measurement, Node, Operation, Snapshot,
                        ref)

# Edges that follow from the records themselves. They say nothing about how nodes are connected.
AT = "reads", "controls", "names"
STRUCTURE = "registers", *AT, "measures", "measured-at", "exposes", "applies-to"
MAX_ANSWER = 256
MAX_DEPTH = 16
MAX_VISITED = 1024


@dataclass(frozen=True, slots=True)
class Edge:
    """One statement from source to target. ref names the record that makes it."""

    kind: str
    source: str
    target: str
    directed: bool
    claim: Claim
    ref: str


@dataclass(frozen=True, slots=True)
class Answer:
    """What was found. complete is False if a limit left some of it out."""

    items: tuple = ()
    complete: bool = True


@dataclass(frozen=True, slots=True)
class Path:
    """A chain of statements, which does not show that anything passes along it.

    stated: every step is stated. disputed: only with a step that sources contradict each
    other on. cut-off: a limit ended the search. unknown: nobody stated one.
    """

    status: str
    edges: tuple[Edge, ...] = ()


@dataclass(frozen=True, slots=True)
class NetworkGraph:
    """The graph at one moment. Build it with graph(). A question about something that is not
    current raises ValueError."""

    generation: int
    now: float
    left_out: Mapping[str, str]    # {relation: reason}
    _records: Mapping[str, object]
    _domains: Mapping[str, str]
    _edges: Mapping[str, tuple[Edge, ...]]
    _disputed: Mapping[str, tuple[Edge, ...]]

    def _known(self, wanted, *kinds):
        record = self._records.get(wanted)
        _require(record is not None, "unknown or not current")
        _require(not kinds or type(record) in kinds, "not a thing of this kind")
        return record

    @staticmethod
    def _bounded(items, limit):
        _require(type(limit) is int and 0 < limit <= MAX_ANSWER, "invalid limit")
        items = tuple(items)
        return Answer(items[:limit], len(items) <= limit)

    def find(self, wanted):
        """Return a current record, or None."""
        return self._records.get(wanted)

    def domain(self, wanted):
        """Return the domain that is stated without contradiction, or None."""
        self._known(wanted)
        return self._domains.get(wanted)

    def edges(self, wanted, *kinds, limit=MAX_ANSWER):
        """Return the edges at a thing, of these kinds or of all."""
        self._known(wanted)
        return self._bounded((e for e in self._edges.get(wanted, ()) if not kinds or e.kind in kinds),
                             limit)

    def links(self, node, *kinds, limit=MAX_ANSWER):
        """Return the stated relations of a node."""
        self._known(node, Node)
        return self._bounded((e for e in self._edges.get(node, ()) if e.kind not in STRUCTURE
                              and (not kinds or e.kind in kinds)), limit)

    def disputes(self, node, *kinds):
        """Return the relations of a node that are not used because sources contradict each other."""
        self._known(node, Node)
        return tuple(e for e in self._disputed.get(node, ()) if not kinds or e.kind in kinds)

    def _others(self, wanted, kinds, limit):
        found = {e.target if e.source == wanted else e.source
                 for e in self._edges.get(wanted, ()) if e.kind in kinds}
        return self._bounded((self._records[key] for key in sorted(found)), limit)

    def applications(self, node, kind=None, limit=MAX_ANSWER):
        """Return the apps that name a node, or only those that read or control it."""
        self._known(node, Node)
        _require(kind is None or kind in AT, "unknown kind")
        return self._others(node, AT if kind is None else (kind,), limit)

    def measurements(self, node, limit=MAX_ANSWER):
        """Return what is advertised for a node. Two apps may advertise the same metric."""
        self._known(node, Node)
        return self._others(node, ("measured-at",), limit)

    def operations(self, node, limit=MAX_ANSWER):
        """Return the operations that name this node. One that names no node is not among them."""
        self._known(node, Node)
        return self._others(node, ("applies-to",), limit)

    def nodes(self, wanted, limit=MAX_ANSWER):
        """Return the nodes that an app, measurement or operation names."""
        self._known(wanted, Application, Measurement, Operation)
        return self._others(wanted, (*AT, "measured-at", "applies-to"), limit)

    def crossings(self):
        """Return the relations between nodes of two different known domains."""
        found = {e.ref: e for edges in self._edges.values() for e in edges
                 if e.kind not in STRUCTURE and self._domains.get(e.source)
                 and self._domains.get(e.target)
                 and self._domains[e.source] != self._domains[e.target]}
        return tuple(found[key] for key in sorted(found))

    # Paths

    def path(self, source, target, *kinds, depth=8):
        """Return a shortest chain of stated relations of the named kinds.

        Whoever names several kinds decides that a chain of them means something.
        """
        self._known(source, Node)
        self._known(target, Node)
        _require(kinds and not set(kinds) & {*STRUCTURE}, "name the relationships to follow")
        _require(type(depth) is int and 0 < depth <= MAX_DEPTH, "invalid depth")
        found = self._search(source, target, kinds, depth, False)
        if found.status == "unknown" and self._search(source, target, kinds, depth, True).status == "stated":
            return Path("disputed")
        return found

    def _search(self, source, target, kinds, depth, disputed):
        ways, waiting, cut = {source: ()}, deque([source]), False
        while waiting:
            here = waiting.popleft()
            if here == target:
                return Path("stated", ways[here])
            for edge, there in self._steps(here, kinds, disputed):
                if there in ways:
                    continue
                if len(ways[here]) == depth or len(ways) == MAX_VISITED:
                    cut = True
                    continue
                ways[there] = (*ways[here], edge)
                waiting.append(there)
        return Path("cut-off" if cut else "unknown")

    def _steps(self, here, kinds, disputed):
        for edge in self._edges.get(here, ()):
            if edge.kind in kinds and (edge.source == here or not edge.directed):
                yield edge, edge.target if edge.source == here else edge.source
        if disputed:
            for edge in self._disputed.get(here, ()):
                if edge.kind in kinds:
                    yield edge, edge.target if edge.source == here else edge.source


# Building

def graph(found, now):
    """Return the graph of everything that is current in a snapshot."""
    _require(type(found) is Snapshot and found.current(now), "context is not current")
    records = {row.ref: row for row in found.records() if type(row) is not Gap and row.claim.current(now)}
    said = {}
    for meaning in found.meanings:
        if meaning.term == "domain" and meaning.claim.current(now):
            said.setdefault(meaning.subject, set()).add(meaning.value)
    domains = {subject: min(values) for subject, values in said.items() if len(values) == 1}
    left_out, stated = {}, []
    for relation in found.relations:
        reason = _objection(relation, records, domains, now)
        if reason:
            left_out[relation.ref] = reason
        else:
            stated.append(Edge(relation.kind, relation.source, relation.target, relation.directed,
                               relation.claim, relation.ref))
    disputed = _disputes(stated)
    left_out |= dict.fromkeys((e.ref for e in disputed), "disputed")
    kept = [e for e in (*_structure(found, now), *stated) if e.ref not in left_out
            and e.source in records and e.target in records]
    return NetworkGraph(found.generation, now, MappingProxyType(left_out), MappingProxyType(records),
                        MappingProxyType(domains), _index(kept), _index(disputed))


def _structure(found, now):
    def edge(kind, source, target, row):
        return Edge(kind, source, target, True, row.claim, row.ref)

    for row in found.applications:
        if row.claim.current(now):
            yield edge("registers", *row.needs, row.ref, row)
    for row in found.memberships:
        if row.claim.current(now):
            kinds = [k for k, on in (("reads", row.reads), ("controls", row.controls)) if on]
            for kind in kinds or ["names"]:
                yield edge(kind, *row.needs, row)
    for row in found.measurements:
        if row.claim.current(now):
            yield edge("measures", ref("application", row.controller, row.app), row.ref, row)
            yield edge("measured-at", row.ref, ref("node", row.controller, row.node), row)
    for row in found.operations:
        if row.claim.current(now):
            yield edge("exposes", ref("application", row.controller, row.app), row.ref, row)
            for node in row.nodes:
                yield edge("applies-to", row.ref, ref("node", row.controller, node), row)


def _objection(relation, records, domains, now):
    """Return why a relation is not an edge now, or None."""
    if not relation.claim.current(now):
        return "not-current"
    ends = [records.get(key) for key in (relation.source, relation.target)]
    if None in ends:
        return "end-not-current"
    if {type(end) for end in ends} != {Node}:
        return "not-between-nodes"
    if relation.kind in STRUCTURE:
        return "reserved-kind"
    owners = [records.get(ref("controller", end.controller)) for end in ends]
    if None in owners:
        return "end-not-current"
    if len({(o.environment_type, o.environment_id) for o in owners}) > 1:
        return "another-environment"
    # Only a reviewed statement may join two areas, or anything whose area is not known.
    areas = {domains.get(relation.source), domains.get(relation.target)}
    inside = owners[0] is owners[1] and len(areas) == 1 and None not in areas
    return None if inside or relation.claim.basis == "declared" else "not-declared"


def _disputes(stated):
    """Return the edges on which sources contradict each other. A silent source does not."""
    claims = {}
    for edge in stated:
        ways = {(edge.source, edge.target)} | (
            set() if edge.directed else {(edge.target, edge.source)})
        pair = claims.setdefault((edge.kind, *sorted((edge.source, edge.target))), {})
        pair.setdefault(edge.claim.source, set()).update(ways)
    split = {key for key, pair in claims.items() if len(set(map(frozenset, pair.values()))) > 1}
    return [e for e in stated if (e.kind, *sorted((e.source, e.target))) in split]


def _index(edges):
    found = {}
    for edge in sorted(edges, key=lambda e: (e.ref, e.kind, e.target)):
        for end in (edge.source, edge.target):
            found.setdefault(end, []).append(edge)
    return MappingProxyType({end: tuple(rows) for end, rows in found.items()})


# Storage

@runtime_checkable
class GraphStore(Protocol):
    """Keeps the newest context. Another implementation needs no change elsewhere."""

    def replace(self, found: Snapshot) -> None: ...
    def graph(self, now: float) -> NetworkGraph | None: ...
    def clear(self) -> None: ...


class MemoryGraphStore:
    """Holds one snapshot. A graph that was handed out never changes."""

    def __init__(self):
        self._found = None

    def replace(self, found):
        _require(type(found) is Snapshot, "expected snapshot")
        _require(self._found is None or found.generation > self._found.generation,
                 "a newer context is already here")
        self._found = found

    def graph(self, now):
        """Return the graph as of now, or None if there is no current context."""
        return graph(self._found, now) if self._found and self._found.current(now) else None

    def clear(self):
        self._found = None
