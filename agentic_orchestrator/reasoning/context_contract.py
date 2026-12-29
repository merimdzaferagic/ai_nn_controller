"""Version 2 of the reasoning messages, for a provider that gets a view of the network.

A provider can refer only to IDs of that view. It may ask for observations, point to a fitting
skill or draft a plan of listed operations. A plan is a suggestion in words and values. Neither
message has a field for a command, tool, address or permission.
"""

from dataclasses import asdict, dataclass, fields
import json

from ..context.builder import ContextView
from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import LIMIT, _number
from ..observation.metrics import _require, _tuple, load
from .contract import (DECISIONS, MAX_RATIONALE, MAX_REQUEST, MAX_RESPONSE, Allowance, Draft,
                       _amount, _goal_text, _names, _plain, _text)

REQUEST = "reasoning-request/2"
RESPONSE = "reasoning-response/2"
CHOICES = *DECISIONS, "plan"
MAX_STEPS = 8
MAX_INPUTS = 16
MAX_PURPOSE = 512


@dataclass(frozen=True, slots=True)
class ContextRequest:
    """One question. metrics are those that the goal needs, whether observed or missing."""

    request_id: str
    objective: str
    constraints: tuple[str, ...]
    view: ContextView
    metrics: tuple[str, ...]
    issued_at: float
    deadline: float
    allowance: Allowance
    schema: str = REQUEST

    def __post_init__(self):
        _require(self.schema == REQUEST, "unsupported request version")
        _identifier(self.request_id)
        _goal_text(self.objective, self.constraints)
        _require(type(self.view) is ContextView, "expected view")
        for name in _tuple(self.metrics, str, 2 * LIMIT):
            _identifier(name)
        _require(len(set(self.metrics)) == len(self.metrics), "repeated metric")
        _require(type(self.allowance) is Allowance, "expected allowance")
        _require(_number(self.issued_at) and _number(self.deadline)
                 and self.view.issued_at <= self.issued_at < self.deadline <= self.view.valid_until,
                 "invalid times")

    # A session counts these as it does for version 1.

    @property
    def evidence(self):
        return self.view.items

    @property
    def history(self):
        return ()


@dataclass(frozen=True, slots=True)
class Step:
    """One listed operation with a value for each of its inputs, in their order.

    A value is None if it is left open for a person.
    """

    operation: str
    inputs: tuple[float | int | bool | str | None, ...]
    purpose: str

    def __post_init__(self):
        _identifier(self.operation)
        _require(type(self.inputs) is tuple and len(self.inputs) <= MAX_INPUTS, "invalid inputs")
        for value in self.inputs:
            _require(value is None or type(value) is bool or _number(value) or type(value) is str
                     and len(value) <= 64, "invalid input")
        _words(self.purpose, MAX_PURPOSE)


@dataclass(frozen=True, slots=True)
class ContextResponse:
    """Advice. generation names the state of the network that it is about."""

    request_id: str
    goal: str
    revision: int
    generation: int
    decision: str
    cites: tuple[str, ...]
    rationale: str
    uncertainty: float
    observations: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    draft: Draft | None = None
    plan: tuple[Step, ...] = ()
    schema: str = RESPONSE

    def __post_init__(self):
        _require(self.schema == RESPONSE, "unsupported response version")
        _identifier(self.request_id)
        _identifier(self.goal)
        _amount(self.revision, 1)
        _amount(self.generation, 1)
        _require(type(self.decision) is str and self.decision in CHOICES, "unknown decision")
        for values, most in ((self.cites, 4 * LIMIT), (self.observations, LIMIT),
                             (self.skills, LIMIT)):
            for value in _tuple(values, str, most):
                _identifier(value)
            _require(len(set(values)) == len(values), "repeated reference")
        _words(self.rationale, MAX_RATIONALE)
        _require(_number(self.uncertainty) and 0 <= self.uncertainty <= 1, "invalid uncertainty")
        _require(self.draft is None or type(self.draft) is Draft, "expected draft")
        if self.draft:
            for text in (self.draft.objective, *self.draft.constraints):
                _words(text, len(text))
        _tuple(self.plan, Step, MAX_STEPS)
        _require((self.decision == "draft") == (self.draft is not None)
                 and (self.decision == "plan") == bool(self.plan), "misplaced draft or plan")
        _require(self.observations or self.decision != "observe", "nothing to observe")
        _require(self.cites or self.decision in ("observe", "abstain"), "no evidence cited")


def _words(value, limit):
    """Accept a provider's words for a person to read. They cannot point anywhere."""
    _text(value, limit)
    _plain(value)
    _require("://" not in value, "addresses are not accepted")


def encode_request(request):
    """Return the exact text that a provider may see."""
    _require(type(request) is ContextRequest, "expected request")
    doc = {f.name: getattr(request, f.name) for f in fields(request)}
    doc |= {"view": json.loads(request.view.encode()), "allowance": asdict(request.allowance)}
    return _encoded(doc, 2 * MAX_REQUEST)


def encode_response(response):
    _require(type(response) is ContextResponse, "expected response")
    return _encoded(asdict(response), MAX_RESPONSE)


def _encoded(doc, limit):
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False)
    _require(len(raw) <= limit, "oversized document")
    return raw


def _exactly(doc, kind):
    _require(type(doc) is dict and doc.keys() == {f.name for f in fields(kind)}, "unexpected fields")
    return doc


def decode_response(text):
    """Decode exactly one response. Every field must be there, and no other."""
    _require(type(text) is str, "expected text")
    doc = _exactly(load(text, MAX_RESPONSE), ContextResponse)
    for name in ("cites", "observations", "skills"):
        doc[name] = _names(doc[name])
    if doc["draft"] is not None:
        draft = _exactly(doc["draft"], Draft)
        doc["draft"] = Draft(draft["objective"], _names(draft["constraints"]))
    doc["plan"] = tuple(Step(**step | {"inputs": _names(step["inputs"])})
                        for step in (_exactly(step, Step) for step in _names(doc["plan"])))
    return ContextResponse(**doc)


def objection(request, response):
    """Say why a well-formed response does not belong to this request, or return None."""
    view = request.view
    if ((response.request_id, response.goal, response.revision)
            != (request.request_id, view.goal, view.revision)):
        return "mismatch"
    if response.generation != view.generation:
        return "stale-generation"
    kinds = {item.id: item.kind for item in view.items}
    if not set(response.cites) <= kinds.keys():
        return "unknown-reference"
    if (response.decision in ("review", "draft", "plan")
            and not any(kinds[key] == "evidence" for key in response.cites)):
        return "no-evidence"
    if any(kinds.get(key) != "skill" for key in response.skills):
        return "unknown-skill"
    if any(name not in request.metrics and kinds.get(name) != "measurement"
           for name in response.observations):
        return "unknown-metric"
    facts = {item.id: json.loads(item.facts) for item in view.items if item.kind == "operation"}
    for step in response.plan:
        if step.operation not in facts:
            return "unknown-operation"
        # If the inputs are not known, there is nothing to fill in.
        wanted = facts[step.operation].get("inputs", ())
        if len(wanted) != len(step.inputs) or not all(map(_fits, wanted, step.inputs)):
            return "unfit-input"
    return None


def _fits(wanted, value):
    """Say whether a value fits what the view says about an input. Free text never does."""
    if value is None:
        return True
    if "choices" in wanted:    # a number means that the choices are not shown
        return type(wanted["choices"]) is list and any(
            type(value) is type(choice) and value == choice for choice in wanted["choices"])
    if wanted["type"] == "boolean":
        return type(value) is bool
    if wanted["type"] == "string" or not _number(value) or (
            wanted["type"] == "integer" and type(value) is not int):
        return False
    return wanted.get("minimum", value) <= value <= wanted.get("maximum", value)
