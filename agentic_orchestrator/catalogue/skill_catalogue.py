"""Local Markdown skill packages. Advisory text and synthetic checks only, no dispatch."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
import re
import stat
import time
from types import MappingProxyType
from typing import Callable, Mapping

from ..observation.evidence import Evidence
from ..workflows.skills import _enabled

SCHEMA = "ai-nnc-skill/1"
MAX_BYTES = 16384
MAX_HEADER = 4096
MAX_VALUE = 256
MAX_PACKAGES = 16
MAX_CASES = 32
MAX_SAMPLES = 32
MAX_FIELDS = 8
MAX_READ_SECONDS = 2
MAX_APPROVAL_SECONDS = 3600

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_VERSION = re.compile(r"(0|[1-9]\d{0,5})(\.(0|[1-9]\d{0,5})){2}", re.ASCII)
_SCOPE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}/[a-z0-9][a-z0-9:-]{0,63}")
_LINE = re.compile(r"([a-z-]+): ([!-~](?:[ -~]*[!-~])?)")
_FIELD = re.compile(r"([a-z][a-z0-9_]{0,31}):(?:(boolean)|(integer):(-?\d{1,9})\.\.(-?\d{1,9}))", re.ASCII)
_COUNT = re.compile(r"[1-9]\d?", re.ASCII)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_REQUIRED = frozenset({"schema", "id", "version", "owner", "scope", "environment", "provenance",
                       "capabilities", "input", "output", "max-samples", "evaluator"})


def _match(pattern, value, what):
    if type(value) is not str or not pattern.fullmatch(value):
        raise ValueError(f"invalid {what}")
    return value


def _entries(items, kind, limit, what):
    if type(items) is not tuple or len(items) > limit or any(type(i) is not kind for i in items):
        raise ValueError(f"invalid {what}")
    return items


@dataclass(frozen=True, slots=True)
class Allowed:
    """One package the operator has reviewed, pinned to the SHA-256 of its file."""

    id: str
    version: str
    scope: str
    digest: str


@dataclass(frozen=True, slots=True)
class Evaluator:
    """Reference cases as (gain, expected output). None means a manual review only."""

    id: str
    version: str
    cases: tuple[tuple[int, Mapping], ...] = ()


@dataclass(frozen=True, slots=True)
class Handler:
    """Trusted deterministic local code. Change the version whenever the code changes."""

    id: str
    version: str
    scope: str
    compute: Callable[[Mapping], Mapping]


@dataclass(frozen=True, slots=True)
class Field:
    name: str
    kind: str
    low: int | None = None
    high: int | None = None

    def accepts(self, value):
        if self.kind == "boolean":
            return type(value) is bool
        return type(value) is int and self.low <= value <= self.high


@dataclass(frozen=True, slots=True)
class Metadata:
    id: str
    version: str
    owner: str
    scope: str
    environment: str
    provenance: str
    capabilities: tuple[str, ...]
    input: tuple[Field, ...]
    output: tuple[Field, ...]
    max_samples: int
    evaluator: str
    handler: str | None = None


@dataclass(frozen=True, slots=True)
class Identity:
    """Local comparison label for exact content and checks, not a signature."""

    id: str
    version: str
    scope: str
    content: str
    evaluator: str
    handler: str | None


@dataclass(frozen=True, slots=True)
class Package:
    metadata: Metadata
    text: str
    identity: Identity


@dataclass(frozen=True, slots=True)
class Approval:
    identity: Identity
    reviewer: str
    at: int
    expires_at: int


@dataclass(frozen=True, slots=True)
class Report:
    identity: Identity
    sources: tuple[str, ...]
    outputs: tuple[tuple[tuple[str, int | bool], ...], ...]
    checks: tuple[int, int]
    status: str
    approval: str
    guidance: tuple | None
    authorized: bool = False


def _reference(value, what):
    name, at, version = value.partition("@")
    if not at:
        raise ValueError(f"invalid {what}")
    return f"{_match(_NAME, name, what)}@{_match(_VERSION, version, what)}"


def _shape(value):
    fields = []
    for part in value.split(", "):
        match = _FIELD.fullmatch(part)
        if not match:
            raise ValueError("invalid shape")
        name, boolean, _, low, high = match.groups()
        field = Field(name, "boolean") if boolean else Field(name, "integer", int(low), int(high))
        if not boolean and field.low > field.high:
            raise ValueError("invalid shape")
        fields.append(field)
    if len(fields) > MAX_FIELDS or len({field.name for field in fields}) != len(fields):
        raise ValueError("invalid shape")
    return tuple(fields)


def _conform(fields, values):
    if not isinstance(values, Mapping) or set(values) != {field.name for field in fields}:
        raise ValueError("value does not match declared shape")
    if not all(field.accepts(values[field.name]) for field in fields):
        raise ValueError("value does not match declared shape")
    return tuple((field.name, values[field.name]) for field in fields)


def parse(data):
    """Split bytes into validated metadata and inert text. Never evaluates either."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("expected UTF-8 text") from None
    if "\0" in text or "\r" in text or not text.startswith("---\n"):
        raise ValueError("invalid package text")
    end = text.find("\n---\n", 3, MAX_HEADER)
    body = text[end + 5:]
    if end < 0 or not body.strip():
        raise ValueError("missing metadata or text")

    values = {}
    for line in text[4:end].split("\n"):
        match = _LINE.fullmatch(line)
        if not match or len(match[2]) > MAX_VALUE or match[1] in values:
            raise ValueError("invalid or duplicate metadata line")
        values[match[1]] = match[2]
    if values.keys() - {"handler"} != _REQUIRED:
        raise ValueError("missing or unknown metadata")
    if values["schema"] != SCHEMA or values["environment"] != "synthetic":
        raise ValueError("unsupported schema or environment")
    handler = values.get("handler")
    capabilities = ("advise",) if handler is None else ("advise", "compute")
    if values["capabilities"] != ", ".join(capabilities):
        raise ValueError("unsupported capabilities")
    samples = int(_match(_COUNT, values["max-samples"], "sample limit"))
    if samples > MAX_SAMPLES:
        raise ValueError("invalid sample limit")
    return Metadata(
        _match(_NAME, values["id"], "id"), _match(_VERSION, values["version"], "version"),
        _match(_NAME, values["owner"], "owner"), _match(_SCOPE, values["scope"], "scope"),
        values["environment"], _match(_NAME, values["provenance"], "provenance"), capabilities,
        _shape(values["input"]), _shape(values["output"]), samples,
        _reference(values["evaluator"], "evaluator"),
        None if handler is None else _reference(handler, "handler"),
    ), body


def _read(root, name):
    """Open each component without following links, then read a bounded regular file."""
    deadline = time.monotonic() + MAX_READ_SECONDS
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    opened = []
    try:
        opened.append(os.open(root, flags | os.O_DIRECTORY))
        opened.append(os.open(name, flags | os.O_DIRECTORY, dir_fd=opened[-1]))
        # Nonblocking, so a FIFO cannot hang the caller before the type check.
        opened.append(os.open("SKILL.md", flags | os.O_NONBLOCK, dir_fd=opened[-1]))
        if not stat.S_ISREG(os.fstat(opened[-1]).st_mode):
            raise ValueError("expected a regular file")
        data = b""
        while len(data) <= MAX_BYTES:
            if time.monotonic() > deadline:
                raise ValueError("package read exceeded its time limit")
            chunk = os.read(opened[-1], MAX_BYTES + 1 - len(data))
            if not chunk:
                return data
            data += chunk
        raise ValueError("package too large")
    except OSError as error:
        raise ValueError("package unavailable") from error
    finally:
        for descriptor in opened:
            os.close(descriptor)


def configure(mode="off", **options):
    """Return None when off, without checking options or touching files."""
    return Catalogue(**options) if _enabled(mode) else None


class Catalogue:
    """Single caller. Holds approvals in memory for an explicit list of packages."""

    def __init__(self, *, root=None, allowed=(), evaluators=(), handlers=(), reviewer=None):
        if type(root) is not str or not os.path.isabs(root):
            raise ValueError("expected absolute package root")
        self._root = root
        self._reviewer = _match(_NAME, reviewer, "reviewer")
        self._allowed = {}
        for item in _entries(allowed, Allowed, MAX_PACKAGES, "allowlist"):
            _match(_NAME, item.id, "id")
            _match(_VERSION, item.version, "version")
            _match(_SCOPE, item.scope, "scope")
            _match(_DIGEST, item.digest, "digest")
            if item.id in self._allowed:
                raise ValueError("duplicate package id")
            self._allowed[item.id] = item
        if not self._allowed:
            raise ValueError("expected at least one allowed package")
        self._evaluators = {}
        for item in _entries(evaluators, Evaluator, MAX_PACKAGES, "evaluators"):
            self._register(self._evaluators, item, self._copy(item.cases))
        self._handlers = {}
        for item in _entries(handlers, Handler, MAX_PACKAGES, "handlers"):
            _match(_SCOPE, item.scope, "scope")
            if not callable(item.compute):
                raise ValueError("expected registered callable")
            self._register(self._handlers, item, item)
        self._now = 0
        self._enabled = True
        self._floor = {}
        self._approved = {}

    @staticmethod
    def _register(registry, item, value):
        key = f"{_match(_NAME, item.id, 'id')}@{_match(_VERSION, item.version, 'version')}"
        if key in registry:
            raise ValueError("duplicate registration")
        registry[key] = value

    @staticmethod
    def _copy(cases):
        _entries(cases, tuple, MAX_CASES, "reference cases")
        if any(len(case) != 2 or not isinstance(case[1], Mapping) for case in cases):
            raise ValueError("invalid reference cases")
        return tuple((gain, MappingProxyType(dict(expected))) for gain, expected in cases)

    def _advance(self, now):
        if not self._enabled:
            raise ValueError("catalogue disabled")
        if type(now) is not int or not self._now <= now < 2**63:
            raise ValueError("expected nondecreasing UTC seconds")
        self._now = now
        for key, record in tuple(self._approved.items()):
            if now >= record.expires_at:
                del self._approved[key]

    def _listed(self, id, version, scope):
        item = self._allowed.get(id) if type(id) is str else None
        if item is None or (item.version, item.scope) != (version, scope):
            raise ValueError("unknown package, version or scope")
        return item

    def _withdraw(self, id):
        """Drop an approval. Any later one must be dated after this moment."""
        self._approved.pop(id, None)
        self._floor[id] = self._now + 1

    def _load(self, item):
        try:
            package = self._verify(item)
        except ValueError:
            self._withdraw(item.id)
            raise
        self._floor.setdefault(item.id, self._now)
        return package

    def _verify(self, item):
        data = _read(self._root, item.id)
        content = sha256(data).hexdigest()
        if content != item.digest:
            raise ValueError("package content differs from the allowlist")
        metadata, text = parse(data)
        if (metadata.id, metadata.version, metadata.scope) != (item.id, item.version, item.scope):
            raise ValueError("package metadata differs from the allowlist")
        if metadata.owner == self._reviewer:
            raise ValueError("owner cannot review the package")
        cases = self._evaluators.get(metadata.evaluator)
        if cases is None or bool(cases) != (metadata.handler is not None):
            raise ValueError("evaluator unavailable or unsuitable")
        if metadata.handler is not None:
            handler = self._handlers.get(metadata.handler)
            if handler is None or handler.scope != metadata.scope:
                raise ValueError("handler unavailable for this version or scope")
            # Evidence carries one measurement, named gain.
            if tuple(field.name for field in metadata.input) != ("gain",):
                raise ValueError("handler input must be a single gain field")
        expected = [(_conform(metadata.input, {"gain": gain}), _conform(metadata.output, output))
                    for gain, output in cases]
        evaluator = sha256(json.dumps([metadata.evaluator, expected]).encode("ascii")).hexdigest()
        return Package(metadata, text, Identity(item.id, item.version, item.scope, content,
                                                evaluator, metadata.handler))

    def _compute(self, metadata, gain):
        handler = self._handlers[metadata.handler]
        sample = MappingProxyType(dict(_conform(metadata.input, {"gain": gain})))
        try:
            first, second = handler.compute(sample), handler.compute(sample)
        except Exception as error:
            raise ValueError("handler failed") from error
        output = _conform(metadata.output, first)
        if output != _conform(metadata.output, second):
            raise ValueError("handler is not deterministic")
        return output

    def _check(self, metadata):
        cases = self._evaluators[metadata.evaluator]
        correct = sum(self._compute(metadata, gain) == _conform(metadata.output, expected)
                      for gain, expected in cases)
        return correct, len(cases)

    def discover(self, *, now):
        """Validate every listed package. Unlisted directories are never opened."""
        self._advance(now)
        return tuple(self._load(item).metadata for item in self._allowed.values())

    def select(self, id, version, scope, *, now):
        self._advance(now)
        return self._load(self._listed(id, version, scope))

    def approve(self, record, *, now):
        self._advance(now)
        if type(record) is not Approval or type(record.identity) is not Identity:
            raise ValueError("expected approval")
        identity = record.identity
        package = self._load(self._listed(identity.id, identity.version, identity.scope))
        if (identity != package.identity or record.reviewer != self._reviewer
                or type(record.at) is not int or type(record.expires_at) is not int
                or not self._floor[identity.id] <= record.at <= now < record.expires_at
                or record.expires_at - record.at > MAX_APPROVAL_SECONDS):
            raise ValueError("approval does not match the current package")
        if package.metadata.handler is not None:
            correct, total = self._check(package.metadata)
            if correct != total:
                raise ValueError("handler failed its reference cases")
        self._approved[identity.id] = record

    def revoke(self, id, version, scope, *, now):
        self._advance(now)
        self._withdraw(self._listed(id, version, scope).id)

    def guidance(self, id, version, scope, *, now):
        """Return approved text to a reader. It carries no permission to act."""
        package = self.select(id, version, scope, now=now)
        return package if id in self._approved else None

    def run(self, id, version, scope, evidence, *, now):
        """Run the registered handler on current synthetic evidence for this exact scope."""
        package = self.select(id, version, scope, now=now)
        metadata = package.metadata
        if metadata.handler is None:
            raise ValueError("package has no handler")
        _entries(evidence, Evidence, metadata.max_samples, "evidence")
        for item in evidence:
            item.validate(now)
            if (item.environment_type != metadata.environment
                    or f"{item.environment_id}/{item.identity}" != metadata.scope
                    or item.provenance != metadata.provenance or item.source_ids):
                raise ValueError("evidence outside package scope")
        sources = tuple(item.source_ref for item in evidence)
        if not sources or len(set(sources)) != len(sources):
            raise ValueError("expected distinct evidence")
        outputs = tuple(self._compute(metadata, item.gain) for item in evidence)
        checks = self._check(metadata)
        verified = checks[0] == checks[1]
        approved = id in self._approved
        return Report(package.identity, sources, outputs if verified else (), checks,
                      "verified" if verified else "failed", "approved" if approved else "pending",
                      outputs if verified and approved else None)

    def disable(self):
        """End this session. Create a new catalogue and review again to resume."""
        self._enabled = False
        self._approved.clear()
