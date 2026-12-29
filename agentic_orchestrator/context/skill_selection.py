"""Finds which reviewed skills fit a node now, from what is verified about it.

A declaration says what one exact skill package needs. It is reviewed data beside the package,
and the text of the package is never read here. Matching is by exact names. A match says that
the needs are met. It does not run, approve or permit anything.
"""

from dataclasses import dataclass, field
import re

from ..goal_lifecycle.goals import _identifier
from ..observation.metrics import MetricObservation, _pairs, _require, _tuple, load
from .contracts import TERMS, Node, Snapshot, _name, ref
from .graph import graph

VERSION = 1
MAX_SKILLS = 16
MAX_NEEDS = 8
MAX_READINGS = 1024
MAX_CONFIG = 1 << 18
KINDS = {"measurement": "measurements", "operation": "operations"}
# The same forms as in the package format
_SKILL = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_VERSION = re.compile(r"(0|[1-9]\d{0,5})(\.(0|[1-9]\d{0,5})){2}", re.ASCII)
_SCOPE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}/[a-z0-9][a-z0-9:-]{0,63}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _match(pattern, value):
    _require(type(value) is str and pattern.fullmatch(value), "invalid declaration")


@dataclass(frozen=True, slots=True)
class Capability:
    """Something that an app must offer for the node, with the reviewed meaning it must have."""

    kind: str
    name: str
    app: str | None = None
    means: tuple[tuple[str, str], ...] = ()    # (term, value)

    def __post_init__(self):
        _require(type(self.kind) is str and self.kind in KINDS, "unknown kind of capability")
        _name(self.name)
        if self.app is not None:
            _name(self.app)
        for term, value in _pairs(self.means).items():
            _require(term in TERMS and term != "domain", "unknown term")
            _identifier(value)


@dataclass(frozen=True, slots=True)
class Sample:
    """A metric of which the skill needs a current observation."""

    metric: str
    unit: str

    def __post_init__(self):
        _identifier(self.metric)
        _identifier(self.unit)


@dataclass(frozen=True, slots=True)
class Skill:
    """What one exact package needs. scope is <environment>/<node reference>."""

    skill: str
    version: str
    scope: str
    sha256: str
    handler: str
    domains: tuple[str, ...]
    capabilities: tuple[Capability, ...]
    evidence: tuple[Sample, ...]
    outputs: tuple[str, ...]

    def __post_init__(self):
        for pattern, value in ((_SKILL, self.skill), (_VERSION, self.version), (_SCOPE, self.scope),
                               (_DIGEST, self.sha256)):
            _match(pattern, value)
        _require(type(self.handler) is str, "invalid handler")
        name, _, version = self.handler.partition("@")
        _match(_SKILL, name)
        _match(_VERSION, version)
        for names in (self.domains, self.outputs):
            for value in _tuple(names, str, MAX_NEEDS, 1):
                _identifier(value)
        _tuple(self.capabilities, Capability, MAX_NEEDS, 1)
        _tuple(self.evidence, Sample, MAX_NEEDS, 1)
        for rows in (self.domains, self.outputs, self.evidence,
                     [(c.kind, c.name, c.app) for c in self.capabilities]):
            _require(len(set(rows)) == len(rows), "repeated need")


@dataclass(frozen=True, slots=True)
class Match:
    """One skill at one moment. reason is None if everything it needs is there.

    capabilities and evidence name the records and observations that this rests on. It holds
    until valid_until at most.
    """

    skill: str
    version: str
    scope: str
    digest: str
    handler: str
    outputs: tuple[str, ...]
    reason: str | None
    node: str
    domain: str | None = None
    capabilities: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    valid_until: float | None = None
    authorized: bool = field(default=False, init=False)


class _No(Exception):
    """Ends the matching of one skill, for a short fixed reason."""


def _need(condition, reason):
    if not condition:
        raise _No(reason)


class SkillSelector:
    """Matches declared skills with a context and observations. It keeps nothing in between."""

    def __init__(self, skills):
        self.skills = tuple(sorted(_tuple(tuple(skills), Skill, MAX_SKILLS, 1), key=lambda s: s.skill))
        _require(len({s.skill for s in self.skills}) == len(self.skills), "repeated skill")

    @classmethod
    def read(cls, raw):
        """Build from a trusted JSON document."""
        doc = load(raw, MAX_CONFIG)
        _require(doc.keys() == {"version", "skills"} and type(doc["version"]) is int
                 and doc["version"] == VERSION and type(doc["skills"]) is list, "invalid declarations")
        try:
            return cls(Skill(**item | {
                "domains": _listed(item["domains"]), "outputs": _listed(item["outputs"]),
                "capabilities": tuple(Capability(**need | {"means": tuple(need.get("means", {}).items())})
                                      for need in item["capabilities"]),
                "evidence": tuple(Sample(**need) for need in item["evidence"])}) for item in doc["skills"])
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError("invalid declarations") from exc

    def select(self, readings, found, now):
        """Return one Match for each declared skill, in the order of their names.

        found is the current context or None. Its gaps need no attention here, because only what
        is there can match.
        """
        _tuple(readings, MetricObservation, MAX_READINGS)
        _require(found is None or type(found) is Snapshot, "expected snapshot")
        net = graph(found, now) if found and found.current(now) else None
        matches = []
        for skill in self.skills:
            place, _, node = skill.scope.partition("/")
            try:
                _need(net, "no-context")
                rest = self._fit(skill, place, node, readings, found, net)
            except _No as no:
                rest = {"reason": str(no)}
            matches.append(Match(skill.skill, skill.version, skill.scope, skill.sha256, skill.handler,
                                 skill.outputs, node=node, **rest))
        return tuple(matches)

    def _fit(self, skill, place, node, readings, found, net):
        row = net.find(node)
        _need(type(row) is Node, "unknown-node")
        owner = net.find(ref("controller", row.controller))
        _need(owner, "unknown-node")
        _need(owner.environment_id == place, "another-environment")
        domain = net.domain(node)
        _need(domain, "unknown-domain")
        _need(domain in skill.domains, "another-domain")
        claims, offered = [found, row.claim, owner.claim], []
        for need in skill.capabilities:
            record, ends = _offer(need, row, found, net)
            offered.append(record.ref)
            claims += ends
        claims += [m.claim for m in found.meanings if (m.subject, m.term) == (node, "domain")
                   and m.claim.current(net.now)]
        samples = {}
        for need in skill.evidence:
            samples |= _samples(need, node, owner, readings, net.now)
        ends = [c.valid_until if c is found else c.until for c in claims]
        return {"reason": None, "domain": domain, "capabilities": tuple(sorted(offered)),
                "evidence": tuple(sorted(samples)),
                "valid_until": min(ends + [r.valid_until for r in samples.values()])}


def _listed(value):
    _require(type(value) is list, "expected list")
    return tuple(value)


def _offer(need, node, found, net):
    """Return the only current record that offers a capability, and the claims it rests on."""
    rows = [r for r in getattr(found, KINDS[need.kind])
            if (r.controller, r.name) == (node.controller, need.name) and need.app in (None, r.app)
            and node.node in (r.nodes if need.kind == "operation" else (r.node,))]
    _need(rows, "missing-capability")
    current = [r for r in rows if net.find(r.ref) and all(map(net.find, _below(r)))]
    _need(current, "stale-capability")
    _need(len(current) == 1, "ambiguous-capability")
    row, = current
    claims = [row.claim, *(net.find(key).claim for key in _below(row))]
    for term, wanted in need.means:
        said = [m for m in found.meanings if (m.subject, m.term) == (row.ref, term)
                and m.claim.current(net.now)]
        _need(said, "unknown-meaning")
        _need(len({m.value for m in said}) == 1, "disputed-meaning")
        _need(said[0].value == wanted, "another-meaning")
        claims += [m.claim for m in said]
    return row, claims


def _below(row):
    """Return the records without which a capability does not exist."""
    return ref("application", row.controller, row.app), *row.needs


def _samples(need, node, owner, readings, now):
    """Return the current observations of one metric of a node, by their IDs."""
    rows = [r for r in readings if (r.resource, r.metric) == (node, need.metric)]
    _need(rows, "missing-evidence")
    _need(all((r.environment_type, r.environment_id) == (owner.environment_type, owner.environment_id)
              for r in rows), "another-environment")
    _need(all(r.unit == need.unit for r in rows), "another-unit")
    _need(all(r.measured_at <= now < r.valid_until for r in rows), "stale-evidence")
    return {r.observation_id: r for r in rows}
