"""Process-local, single-writer evidence for one trusted environment."""

from dataclasses import dataclass
import math
import time

from ..goal_lifecycle.goals import _identifier

LIMIT = 32
MAX_AGE = 5


def _bounded(limit, maximum=1024):
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise ValueError("invalid limit")
    return limit


def _number(value):
    return type(value) in (float, int) and abs(value) < 1e15 and math.isfinite(value)


@dataclass(frozen=True, slots=True)
class Evidence:
    environment_type: str
    environment_id: str
    source_id: str
    source_ref: str
    identity: str
    kind: str
    observed_at: float
    valid_until: float
    provenance: str
    gain: float | None = None
    confidence: float | None = None
    fidelity: float | None = None
    model_version: str | None = None
    policy_version: str | None = None
    correlation_id: str | None = None
    transformation: str | None = None
    source_ids: tuple[str, ...] = ()

    def validate(self, now):
        for value in (self.environment_type, self.environment_id, self.source_id,
                      self.source_ref, self.identity, self.kind, self.provenance):
            _identifier(value)
        for value in (self.model_version, self.policy_version, self.correlation_id,
                      self.transformation):
            if value is not None:
                _identifier(value)
        for value in (self.confidence, self.fidelity):
            if value is not None and not (_number(value) and 0 <= value <= 1):
                raise ValueError("invalid quality")
        if not (all(_number(t) for t in (self.observed_at, now, self.valid_until))
                and 0 <= self.observed_at <= now < self.valid_until <= self.observed_at + MAX_AGE):
            raise ValueError("invalid validity interval")
        if self.kind == "ack":
            if self.gain is not None or self.transformation is not None:
                raise ValueError("receipt is not a measurement")
        elif self.kind != "measurement" or not _number(self.gain):
            raise ValueError("invalid measurement")
        ids = self.source_ids
        if type(ids) is not tuple or len(ids) > LIMIT or bool(ids) != bool(self.transformation):
            raise ValueError("invalid lineage")
        for ref in ids:
            _identifier(ref)
        if len(set(ids)) != len(ids) or self.source_ref in ids:
            raise ValueError("invalid source references")


@dataclass(frozen=True, slots=True)
class Record:
    evidence: Evidence
    ingested_at: float


@dataclass(frozen=True, slots=True)
class ObservedOutcome:
    receipt_ref: str
    observation_ref: str
    gain: float


class Ledger:
    """Trusted setup binds opaque local credentials. No secrets in records."""

    def __init__(self, environment_type, environment_id, clock=time.time, *, limit=LIMIT):
        self._limit = _bounded(limit)
        _identifier(environment_id)
        _identifier(environment_type)
        if environment_type not in ("physical", "simulated", "twin", "synthetic"):
            raise ValueError("unknown environment type")
        self._scope = environment_type, environment_id
        self._clock = clock
        self._sources = {}
        self._records = {}

    def bind(self, source_id, kind):
        _identifier(source_id)
        _identifier(kind)
        if kind not in ("ack", "measurement") or source_id in self._sources:
            raise ValueError("invalid source binding")
        credential = object()
        self._sources[source_id] = kind, credential
        return credential

    @property
    def records(self):
        return tuple(self._records.values())

    def append(self, credential, evidence):
        if type(evidence) is not Evidence:
            raise ValueError("expected attributed evidence")
        now = self._clock()
        evidence.validate(now)
        binding = self._sources.get(evidence.source_id)
        if ((evidence.environment_type, evidence.environment_id) != self._scope
                or not binding or binding[0] != evidence.kind or binding[1] is not credential):
            raise ValueError("source outside assigned scope")
        if evidence.source_ref in self._records:
            raise ValueError("replayed reference")
        if self._records and now < next(reversed(self._records.values())).ingested_at:
            raise ValueError("clock moved backwards")
        for ref in evidence.source_ids:
            record = self._records.get(ref)
            if not record:
                raise ValueError("unknown parent")
            parent = record.evidence
            if (parent.kind != "measurement" or parent.identity != evidence.identity
                    or parent.observed_at > evidence.observed_at
                    or parent.valid_until < evidence.valid_until
                    or parent.correlation_id != evidence.correlation_id):
                raise ValueError("incompatible parent")
        if len(self._records) == self._limit:
            oldest = next(iter(self._records))
            if self._records[oldest].evidence.observed_at + MAX_AGE > now:
                raise ValueError("ledger full")
            del self._records[oldest]
        record = Record(evidence, now)
        self._records[evidence.source_ref] = record
        return record

    def current(self, ref):
        return self._current(ref, self._clock())

    def _current(self, ref, now):
        record = self._records.get(ref)
        if record and _number(now) and record.ingested_at <= now < record.evidence.valid_until:
            return record
        return None

    def outcome(self, receipt_ref, observation_ref):
        """Return a separate raw readback, never a success verdict."""
        now = self._clock()
        ack = self._current(receipt_ref, now)
        observation = self._current(observation_ref, now)
        if not ack or not observation:
            return None
        receipt, sample = ack.evidence, observation.evidence
        if (receipt.kind == "ack" and sample.kind == "measurement"
                and sample.source_id != receipt.source_id and not sample.source_ids
                and sample.identity == receipt.identity and sample.observed_at > receipt.observed_at
                and receipt.correlation_id and receipt.correlation_id == sample.correlation_id):
            return ObservedOutcome(receipt_ref, observation_ref, sample.gain)
        return None
