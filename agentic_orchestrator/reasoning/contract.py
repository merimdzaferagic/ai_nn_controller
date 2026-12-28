"""Versioned request and response for one reasoning step, for any provider.

A request states facts and limits. A response is untrusted text until it has been decoded
and checked against its request. Neither has a field for a command, tool or permission.
"""

from dataclasses import asdict, dataclass, fields
import json

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import LIMIT, _number
from ..observation.metrics import _environment, _pairs, _require, _tuple, load

REQUEST = "reasoning-request/1"
RESPONSE = "reasoning-response/1"
DECISIONS = "review", "observe", "draft", "abstain"
EFFORTS = "low", "medium", "high"
MAX_REQUEST = 65536
MAX_RESPONSE = 16384
# The operator intake has the same limits, so every goal it accepts fits.
MAX_OBJECTIVE = 4096
MAX_CONSTRAINT = 512
MAX_CONSTRAINTS = 16
MAX_RATIONALE = 2000
MAX_AMOUNT = 10**9    # tokens, or millionths of the provider's currency


def _amount(value, minimum=0):
    _require(type(value) is int and minimum <= value <= MAX_AMOUNT, "invalid amount")


def _text(value, limit):
    _require(type(value) is str and value.strip() and len(value) <= limit, "invalid text")


def _goal_text(objective, constraints):
    _text(objective, MAX_OBJECTIVE)
    for value in _tuple(constraints, str, MAX_CONSTRAINTS):
        _text(value, MAX_CONSTRAINT)


def _plain(*values):
    """Refuse control and other invisible characters in a provider's words."""
    _require(all(c.isprintable() or c in "\n\t" for value in values for c in value),
             "invalid characters")


@dataclass(frozen=True, slots=True)
class Allowance:
    """The most that one request may use. Real tokens and money, not symbolic units."""

    input_tokens: int = 4096
    output_tokens: int = 1024
    cost_micros: int = 10000
    effort: str = "low"

    def __post_init__(self):
        for value in (self.input_tokens, self.output_tokens):
            _amount(value, 1)
        _amount(self.cost_micros)
        _require(self.effort in EFFORTS, "unknown effort")


@dataclass(frozen=True, slots=True)
class Reading:
    """A current observation, by reference. It cannot be used from valid_until on."""

    ref: str
    source: str
    node: str
    metric: str
    unit: str
    value: float | int | bool | str
    measured_at: float
    valid_until: float
    labels: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        for value in (self.ref, self.source, self.node, self.metric, self.unit):
            _identifier(value)
        if type(self.value) is str:
            _identifier(self.value)
        _require(type(self.value) in (bool, str) or _number(self.value), "invalid value")
        _require(_number(self.measured_at) and _number(self.valid_until)
                 and 0 <= self.measured_at < self.valid_until, "invalid interval")
        for value in _pairs(self.labels).values():
            _identifier(value)


@dataclass(frozen=True, slots=True)
class Past:
    """An approved historical reference. It is never evidence of the current state."""

    ref: str
    decision: str
    category: str
    observed_at: float
    valid_until: float
    confidence: float
    provenance: str

    def __post_init__(self):
        for value in (self.ref, self.decision, self.category, self.provenance):
            _identifier(value)
        _require(all(map(_number, (self.observed_at, self.valid_until, self.confidence)))
                 and self.observed_at < self.valid_until and 0 <= self.confidence <= 1,
                 "invalid historical reference")


@dataclass(frozen=True, slots=True)
class ReasoningRequest:
    request_id: str
    goal: str
    revision: int
    environment_type: str
    environment_id: str
    resource: str
    trigger: str
    objective: str
    constraints: tuple[str, ...]
    evidence: tuple[Reading, ...]
    missing: tuple[tuple[str, str], ...]
    history: tuple[Past, ...]
    issued_at: float
    deadline: float
    allowance: Allowance
    schema: str = REQUEST

    def __post_init__(self):
        _require(self.schema == REQUEST, "unsupported request version")
        for value in (self.request_id, self.goal, self.resource, self.trigger):
            _identifier(value)
        _amount(self.revision, 1)
        _environment(self.environment_type, self.environment_id)
        _goal_text(self.objective, self.constraints)
        _tuple(self.evidence, Reading, LIMIT, 1)
        _tuple(self.history, Past, LIMIT)
        for value in _pairs(self.missing).values():
            _identifier(value)
        for items in (self.evidence, self.history):
            _require(len({item.ref for item in items}) == len(items), "repeated reference")
        _require(type(self.allowance) is Allowance, "expected allowance")
        _require(_number(self.issued_at) and _number(self.deadline)
                 and self.issued_at < self.deadline
                 and all(item.measured_at <= self.issued_at for item in self.evidence)
                 and all(self.deadline <= item.valid_until
                         for item in (*self.evidence, *self.history)), "invalid times")

    @property
    def metrics(self):
        """What an observation may be asked for: only metrics that the goal needs."""
        return {item.metric for item in self.evidence} | {name for name, _ in self.missing}


@dataclass(frozen=True, slots=True)
class Draft:
    """Words for a possible goal on the same resource. An operator must enter it."""

    objective: str
    constraints: tuple[str, ...] = ()

    def __post_init__(self):
        _goal_text(self.objective, self.constraints)
        _plain(self.objective, *self.constraints)


@dataclass(frozen=True, slots=True)
class ReasoningResponse:
    """Advice. uncertainty is the provider's own claim, from 0 to 1."""

    request_id: str
    goal: str
    revision: int
    decision: str
    evidence: tuple[str, ...]
    rationale: str
    uncertainty: float
    observations: tuple[str, ...] = ()
    draft: Draft | None = None
    schema: str = RESPONSE

    def __post_init__(self):
        _require(self.schema == RESPONSE, "unsupported response version")
        for value in (self.request_id, self.goal):
            _identifier(value)
        _amount(self.revision, 1)
        _require(type(self.decision) is str and self.decision in DECISIONS, "unknown decision")
        for values in (self.evidence, self.observations):
            for value in _tuple(values, str, LIMIT):
                _identifier(value)
            _require(len(set(values)) == len(values), "repeated reference")
        _text(self.rationale, MAX_RATIONALE)
        _plain(self.rationale)
        _require(_number(self.uncertainty) and 0 <= self.uncertainty <= 1, "invalid uncertainty")
        _require(self.draft is None or type(self.draft) is Draft, "expected draft")
        _require((self.decision == "draft") == (self.draft is not None), "misplaced draft")
        _require(self.evidence or self.decision not in ("review", "draft"), "no evidence cited")


def _encode(record, limit):
    raw = json.dumps(asdict(record), sort_keys=True, separators=(",", ":"), allow_nan=False)
    _require(len(raw) <= limit, "oversized document")
    return raw


def encode_request(request):
    """Return the exact text a provider may see."""
    _require(type(request) is ReasoningRequest, "expected request")
    return _encode(request, MAX_REQUEST)


def encode_response(response):
    _require(type(response) is ReasoningResponse, "expected response")
    return _encode(response, MAX_RESPONSE)


def _names(value):
    _require(type(value) is list, "expected list")
    return tuple(value)


def decode_response(text):
    """Decode exactly one response. Unknown, repeated or missing fields are refused."""
    _require(type(text) is str, "expected text")
    doc = load(text, MAX_RESPONSE)
    names = {field.name for field in fields(ReasoningResponse)}
    _require(names - {"observations", "draft"} <= doc.keys() <= names, "unexpected fields")
    for name in ("evidence", "observations"):
        doc[name] = _names(doc.get(name, []))
    if doc.get("draft") is not None:
        draft = doc["draft"]
        _require(type(draft) is dict and {"objective"} <= draft.keys()
                 <= {"objective", "constraints"}, "unexpected draft fields")
        doc["draft"] = Draft(draft["objective"], _names(draft.get("constraints", [])))
    return ReasoningResponse(**doc)


def objection(request, response):
    """Say why a well-formed response does not belong to this request, or return None."""
    if ((response.request_id, response.goal, response.revision)
            != (request.request_id, request.goal, request.revision)):
        return "mismatch"
    if not set(response.evidence) <= {item.ref for item in request.evidence}:
        return "unknown-evidence"
    if not set(response.observations) <= request.metrics:
        return "unknown-metric"
    return None
