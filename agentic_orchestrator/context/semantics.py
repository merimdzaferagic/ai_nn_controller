"""What discovered things mean, according to profiles that a person reviewed.

A Domain is a vocabulary: the roles, relationships, quantities and units that its profiles may
use. A Profile applies those words to exact apps, nodes, metrics and operations of one
controller. Both are data. A profile is used only if its exact content is on the allowlist,
and what it says stays marked as declared, next to but never instead of what was discovered.
"""

from dataclasses import dataclass, fields
import hashlib
import re

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import _number
from ..observation.metrics import _environment, _require, _tuple, load
from .contracts import Claim, Gap, MAX_TEXT, MAX_VALIDITY, Meaning, Relation, _name, ref

SCHEMA = "network-profile/1"
MAX_PROFILE = 1 << 18
MAX_WORDS = 64
MAX_ENTRIES = 512
MAX_PROFILES = 16
_REVISION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _words(values):
    for value in _tuple(values, str, MAX_WORDS):
        _identifier(value)
    _require(len(set(values)) == len(values), "repeated word")


@dataclass(frozen=True, slots=True)
class Domain:
    """The words that profiles of one area may use. Each quantity lists its valid units."""

    name: str
    roles: tuple[str, ...] = ()
    relations: tuple[str, ...] = ()
    quantities: tuple[tuple[str, tuple[str, ...]], ...] = ()
    directions: tuple[str, ...] = ()

    def __post_init__(self):
        _identifier(self.name)
        for values in (self.roles, self.relations, self.directions):
            _words(values)
        _tuple(self.quantities, tuple, MAX_WORDS)
        _words(tuple(name for name, _ in self.quantities))
        for _, units in self.quantities:
            _words(units)

    @classmethod
    def build(cls, doc):
        _require(type(doc) is dict and {"name"} <= doc.keys() <= {f.name for f in fields(cls)}
                 and type(doc.get("quantities", {})) is dict, "invalid domain")
        return cls(doc["name"], *(_list(doc.get(key, [])) for key in ("roles", "relations")),
                   tuple((name, _list(units)) for name, units in doc.get("quantities", {}).items()),
                   _list(doc.get("directions", [])))


def _list(value):
    _require(type(value) is list, "expected list")
    return tuple(value)


class DomainRegistry:
    """The known domains. Configuration or reviewed code adds more without a change here."""

    def __init__(self, domains=()):
        self._domains = {}
        for domain in domains:
            self.register(domain)

    def register(self, domain):
        _require(type(domain) is Domain and domain.name not in self._domains, "repeated domain")
        self._domains[domain.name] = domain

    def __getitem__(self, name):
        _require(type(name) is str and name in self._domains, "unknown domain")
        return self._domains[name]


# The entries of a profile: {collection: (names that identify, words that describe)}
_ENTRIES = {
    "nodes": (("node",), ("domain", "role")),
    "applications": (("app",), ("domain", "purpose", "constraint")),
    "metrics": (("app", "node", "name"),
                ("domain", "quantity", "unit", "direction", "time", "purpose")),
    "operations": (("app", "name", "digest"), ("domain", "effect", "purpose", "constraint")),
    "relations": (("domain", "kind", "source", "target", "directed"), ()),
}
TIMES = "acquired", "received"    # what the time of a value refers to


@dataclass(frozen=True, slots=True)
class Profile:
    """One reviewed descriptor, already checked against its domains."""

    name: str
    revision: str
    controller: str
    environment_type: str
    environment_id: str
    valid_from: float
    valid_until: float
    entries: tuple[tuple[str, tuple[tuple[str, str | bool], ...]], ...]
    digest: str

    @property
    def claim(self):
        return Claim(f"{self.name}-{self.revision}", "declared", self.valid_from, self.valid_until)

    @classmethod
    def read(cls, raw, sha256, domains):
        """Decode the exact content that was reviewed, using only words of known domains."""
        raw = raw.encode() if type(raw) is str else raw
        _require(type(raw) is bytes and len(raw) <= MAX_PROFILE, "oversized profile")
        _require(type(sha256) is str and _DIGEST.fullmatch(sha256)
                 and hashlib.sha256(raw).hexdigest() == sha256, "profile is not the reviewed one")
        try:
            return cls._build(load(raw, MAX_PROFILE), sha256, domains)
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError("invalid profile") from exc

    @classmethod
    def _build(cls, doc, sha256, domains):
        head = {"schema", "profile", "revision", "controller", "environment_type",
                "environment_id", "valid_from", "valid_until"}
        _require(head <= doc.keys() <= head | _ENTRIES.keys(), "unexpected profile fields")
        _require(doc["schema"] == SCHEMA, "unsupported profile version")
        _identifier(doc["profile"])
        _identifier(doc["controller"])
        _require(type(doc["revision"]) is str and _REVISION.fullmatch(doc["revision"]),
                 "invalid revision")
        _environment(doc["environment_type"], doc["environment_id"])
        start, end = doc["valid_from"], doc["valid_until"]
        _require(_number(start) and _number(end) and 0 <= start < end <= start + MAX_VALIDITY,
                 "invalid validity")
        entries, seen = [], set()
        for kind in _ENTRIES:
            for item in _list(doc.get(kind, [])):
                entry = cls._entry(kind, item, domains)
                key = kind, *(item[k] for k in _ENTRIES[kind][0] if k != "digest")
                _require(key not in seen, "repeated description")
                seen.add(key)
                entries.append((kind, entry))
        _require(len(entries) <= MAX_ENTRIES, "too many descriptions")
        return cls(doc["profile"], doc["revision"], doc["controller"], doc["environment_type"],
                   doc["environment_id"], start, end, tuple(entries), sha256)

    @staticmethod
    def _entry(kind, item, domains):
        needed, words = _ENTRIES[kind]
        _require(type(item) is dict and {*needed} <= item.keys() <= {*needed, *words},
                 "unexpected description fields")
        _require(kind == "relations" or item.keys() & {*words}, "empty description")
        _require(None not in item.values(), "empty description")
        for key in needed:
            if key != "directed":
                _name(item[key])
        # Domain words need a domain. Otherwise nobody could say what they refer to.
        special = {"role", "quantity", "unit", "direction", "kind"} & item.keys()
        _require("domain" in item or not special, "a domain is missing")
        if "domain" in item:
            domain = domains[item["domain"]]
            _require(item.get("role") in (None, *domain.roles), "unknown role")
            _require(item.get("direction") in (None, *domain.directions), "unknown direction")
            _require(item.get("kind") in (None, *domain.relations), "unknown relationship")
            units = dict(domain.quantities).get(item.get("quantity"))
            _require("quantity" not in item or units is not None, "unknown quantity")
            _require("unit" not in item or units and item["unit"] in units, "unknown unit")
        _require(item.get("time") in (None, *TIMES), "unknown meaning of time")
        if "effect" in item:
            _identifier(item["effect"])
        for key in ("purpose", "constraint"):
            if key in item:
                _name(item[key], MAX_TEXT)
        if kind == "operations":
            _require(_DIGEST.fullmatch(item["digest"]), "invalid digest")
        if kind == "relations":
            _require(type(item["directed"]) is bool and item["source"] != item["target"],
                     "invalid relationship")
        return tuple(sorted(item.items()))


class SemanticCatalogue:
    """Applies reviewed profiles to discovered records. It never changes those records."""

    def __init__(self, profiles=()):
        self.profiles = tuple(profiles)
        _require(len(self.profiles) <= MAX_PROFILES and all(type(p) is Profile for p in self.profiles),
                 "invalid profiles")
        _require(len({p.name for p in self.profiles}) == len(self.profiles), "repeated profile")

    @classmethod
    def build(cls, domains, documents):
        """Build from domain descriptions and (content, reviewed SHA-256) pairs."""
        registry = DomainRegistry(map(Domain.build, _list(domains)))
        return cls(Profile.read(raw, sha256, registry) for raw, sha256 in documents)

    def apply(self, records, now, revoked=()):
        """Return the records with relations and meanings, and with a gap for whatever did not fit.

        revoked holds the digests of profiles that must not be used any more.
        """
        known = {row.ref: row for rows in records.values() for row in rows if type(row) is not Gap}
        controllers = {c.name: c for c in records["controllers"]}
        relations, meanings, gaps = [], [], {(g.subject, g.reason) for g in records.get("gaps", ())}
        for profile in self.profiles:
            controller = controllers.get(profile.controller)
            if controller is None:
                continue
            if ((controller.environment_type, controller.environment_id)
                    != (profile.environment_type, profile.environment_id)):
                gaps.add((controller.ref, "profile-for-another-environment"))
            elif profile.digest in revoked:
                gaps.add((controller.ref, "profile-revoked"))
            elif not profile.claim.current(now):
                gaps.add((controller.ref, "profile-not-valid-now"))
            else:
                for kind, entry in profile.entries:
                    self._describe(profile, kind, dict(entry), known, relations, meanings, gaps)
        return {**records, "relations": tuple(relations), "meanings": tuple(meanings),
                "gaps": tuple(Gap(*gap) for gap in sorted(gaps))}

    @staticmethod
    def _describe(profile, kind, entry, known, relations, meanings, gaps):
        me, claim = profile.controller, profile.claim
        if kind == "relations":
            ends = [ref("node", me, entry[key]) for key in ("source", "target")]
            if known.keys() >= set(ends):
                relations.append(Relation(entry["kind"], *ends, claim, entry["directed"]))
            else:
                gaps.add((ref("controller", me), "described-but-not-found"))
            return
        subject = {"nodes": lambda: ref("node", me, entry["node"]),
                   "applications": lambda: ref("application", me, entry["app"]),
                   "metrics": lambda: ref("measurement", me, entry["app"], entry["node"], entry["name"]),
                   "operations": lambda: ref("operation", me, entry["app"], entry["name"])}[kind]()
        if subject not in known:
            gaps.add((ref("controller", me), "described-but-not-found"))
        elif kind == "operations" and known[subject].digest != entry["digest"]:
            gaps.add((subject, "description-of-another-version"))
        else:
            meanings += [Meaning(subject, word, entry[word], claim)
                         for word in _ENTRIES[kind][1] if word in entry]
