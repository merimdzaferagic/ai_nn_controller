"""Process-local, single-writer record of metric observations for one environment."""

import time

from .evidence import LIMIT, _number
from .metrics import MetricObservation, Source, _environment, _require

CAPACITY = 256
MAX_CAPACITY = 1024


class MetricLedger:
    """Trusted setup binds declared sources to opaque local credentials.

    An observation ID is unique in its ledger. A source must never reuse one,
    because an ID is forgotten once its expired record makes room for another.
    """

    def __init__(self, environment_type, environment_id, clock=time.time, *, capacity=CAPACITY):
        _environment(environment_type, environment_id)
        _require(type(capacity) is int and 1 <= capacity <= MAX_CAPACITY, "invalid capacity")
        self._scope = environment_type, environment_id
        self._clock = clock
        self._capacity = capacity
        self._sources = {}
        self._records = {}
        self._last = 0

    def bind(self, source):
        _require(type(source) is Source and source.trusted_time
                 and (source.environment_type, source.environment_id) == self._scope
                 and len(self._sources) < LIMIT
                 and source.source_id not in {s.source_id for s in self._sources.values()},
                 "invalid source binding")
        credential = object()
        self._sources[credential] = source
        return credential

    @property
    def records(self):
        return tuple(self._records.values())

    def find(self, observation_id):
        """Return a stored record even if it has expired. Use current() for evidence."""
        return self._records.get(observation_id)

    def append(self, credential, record):
        _require(type(record) is MetricObservation, "expected metric observation")
        source = self._sources.get(credential)
        _require(source, "unknown credential")
        now = self._clock()
        record.conform(source, now)
        _require(now >= self._last, "clock moved backwards")
        _require(record.observation_id not in self._records, "replayed observation")
        for ref in record.source_ids:
            parent = self._records.get(ref)
            _require(parent and parent.source_id == record.source_id
                     and parent.place == record.place
                     and parent.measured_at <= record.measured_at
                     and parent.valid_until >= record.valid_until, "incompatible parent")
        if len(self._records) == self._capacity:
            expired = next((key for key, r in self._records.items() if r.valid_until <= now), None)
            _require(expired, "ledger full")
            del self._records[expired]
        self._last = now
        self._records[record.observation_id] = record
        return record

    def current(self, observation_id):
        now = self._clock()
        record = self._records.get(observation_id)
        if record and _number(now) and self._last <= now < record.valid_until:
            return record
        return None
