"""Asks an independent simulation twin what it predicts for the readings of a review.

A twin is another process, usually another container, behind a local socket. It gets
numbers and opaque references, and returns numbers. The profile is trusted configuration:
it says what the twin models and which reference cases it must reproduce in every answer.
A prediction is never a measurement.
"""

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
import json
import os
import re
from uuid import uuid4

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import LIMIT, _number
from ..observation.metrics import _require, load
from ..reasoning.consult import Abstain, Consultant

REQUEST = "twin-request/1"
REPLY = "twin-reply/1"
MAX_REPLY = 65536
MAX_QUANTITIES = 8
MAX_CASES = 16
MAX_LIMITATIONS = 512
FIDELITIES = ("toy", "reduced", "detailed")  # how much is modelled, never how right it is
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,63}")


@dataclass(frozen=True, slots=True)
class Quantity:
    """A number with its unit and range. For an output, also the largest uncertainty."""

    unit: str
    low: float
    high: float
    uncertainty: float = 0

    def __post_init__(self):
        _identifier(self.unit)
        _require(all(_number(v) for v in (self.low, self.high, self.uncertainty))
                 and self.low <= self.high and self.uncertainty >= 0, "invalid quantity")

    def holds(self, value):
        return _number(value) and self.low <= value <= self.high


@dataclass(frozen=True, slots=True)
class Case:
    """Inputs with outputs that are known independently of the twin."""

    inputs: dict
    outputs: dict
    tolerance: float


@dataclass(frozen=True, slots=True)
class Profile:
    """What this twin is, what it stands for and when its calibration holds, in UTC seconds."""

    twin: str
    version: str
    simulation: str           # the twin's own environment
    environment_type: str     # the environment that it models
    environment_id: str
    resources: tuple[str, ...]
    fidelity: str
    calibration: str
    calibrated_at: float
    expires_at: float
    limitations: str
    inputs: dict
    outputs: dict
    cases: tuple[Case, ...]

    def __post_init__(self):
        for value in (self.twin, self.simulation, self.environment_type, self.environment_id,
                      self.calibration):
            _identifier(value)
        _require(type(self.version) is str and _VERSION.fullmatch(self.version),
                 "invalid version")
        _require(self.simulation != self.environment_id,
                 "a simulation is not the environment it models")
        _require(type(self.resources) is tuple and 0 < len(self.resources) <= LIMIT,
                 "invalid resources")
        for value in self.resources:
            _identifier(value)
        _require(self.fidelity in FIDELITIES, "unsupported fidelity")
        _require(_number(self.calibrated_at) and _number(self.expires_at)
                 and 0 <= self.calibrated_at < self.expires_at, "invalid calibration")
        _require(type(self.limitations) is str and self.limitations.strip()
                 and len(self.limitations) <= MAX_LIMITATIONS and self.limitations.isprintable(),
                 "the limitations must be stated")
        for group in (self.inputs, self.outputs):
            _require(type(group) is dict and 0 < len(group) <= MAX_QUANTITIES
                     and all(type(q) is Quantity for q in group.values()), "invalid quantities")
            for name in group:
                _identifier(name)
        _require(type(self.cases) is tuple and 0 < len(self.cases) <= MAX_CASES,
                 "reference cases are required")
        for case in self.cases:
            _require(type(case) is Case and _fits(self.inputs, case.inputs)
                     and _fits(self.outputs, case.outputs)
                     and _number(case.tolerance) and case.tolerance >= 0, "invalid case")


def _fits(quantities, values):
    return (type(values) is dict and values.keys() == quantities.keys()
            and all(quantities[name].holds(value) for name, value in values.items()))


class Twin(ABC):
    """A way to reach one twin."""

    @abstractmethod
    async def ask(self, question):
        """Send one question and return the decoded reply. Raise OSError if there is none."""


class MockTwin(Twin):
    """Knows only the reference cases and declines everything else. Models nothing."""

    def __init__(self, profile):
        self._profile = profile

    async def ask(self, question):
        known = [next((c.outputs for c in self._profile.cases if c.inputs == run), None)
                 for run in question["runs"]]
        reply = {k: question[k] for k in ("id", "twin", "version", "calibration", "simulation",
                                          "fidelity", "evidence")}
        if None in known:
            return reply | {"schema": REPLY, "outcome": "abstain", "results": []}
        return reply | {"schema": REPLY, "outcome": "result", "results": [
            {name: {"value": value, "uncertainty": 0} for name, value in outputs.items()}
            for outputs in known]}


class SocketTwin(Twin):
    """One connection per question, over a Unix socket. A restarted twin needs no action."""

    def __init__(self, profile, path):
        _require(type(path) is str and os.path.isabs(path) and len(os.fsencode(path)) <= 100,
                 "invalid socket path")
        self._path = path

    async def ask(self, question):
        reader, writer = await asyncio.open_unix_connection(self._path, limit=MAX_REPLY)
        try:
            writer.write(json.dumps(question).encode() + b"\n")
            await writer.drain()
            return load(await reader.readuntil(b"\n"), MAX_REPLY + 1)
        finally:
            writer.close()


class Simulation(Consultant):
    """Checks scope, range, calibration and reference cases around one twin."""

    kind = "simulation"

    def __init__(self, profile, twin):
        _require(type(profile) is Profile and isinstance(twin, Twin), "expected a twin")
        self._profile, self._twin = profile, twin

    def describe(self):
        profile = self._profile
        return {"kind": self.kind, "twin": profile.twin, "version": profile.version,
                "fidelity": profile.fidelity, "calibration": profile.calibration,
                "expires_at": profile.expires_at}

    async def consult(self, review, now, deadline):
        profile = self._profile
        if not profile.calibrated_at <= now < profile.expires_at:
            raise Abstain("expired-calibration")
        used = self._inputs(review)
        evidence = [item.observation_id for item in used.values()]
        predicted = await self._predict({name: item.value for name, item in used.items()}, evidence)
        return self._document(evidence, {name: {"value": item.value, "unit": item.unit} for name, item in used.items()},
                              predicted) | {"valid_until": min(profile.expires_at, *(i.valid_until for i in used.values()))}

    async def _predict(self, run, evidence):
        """Ask about one run, together with all reference cases, and return what was predicted for it."""
        profile = self._profile
        question = {
            "schema": REQUEST, "id": uuid4().hex, "twin": profile.twin,
            "version": profile.version, "calibration": profile.calibration,
            "simulation": profile.simulation, "fidelity": profile.fidelity,
            "evidence": evidence, "runs": [*(case.inputs for case in profile.cases), run]}
        try:
            reply = await self._twin.ask(question)
        except OSError:
            raise Abstain("unavailable") from None
        except (EOFError, ValueError, asyncio.LimitOverrunError):
            raise Abstain("malformed") from None
        return self._check(question, reply)

    def _document(self, evidence, inputs, predicted):
        profile = self._profile
        return {
            "simulated": True, **self.describe(), "simulation": profile.simulation,
            "models": [profile.environment_type, profile.environment_id],
            "calibrated_at": profile.calibrated_at, "limitations": profile.limitations,
            "evidence": evidence, "inputs": inputs,
            "predicted": {name: dict(found, unit=profile.outputs[name].unit)
                          for name, found in predicted.items()},
            "reference_cases": len(profile.cases)}

    def _inputs(self, review, without=()):
        """Return exactly one suitable reading for each input, except for those named in without."""
        profile, used = self._profile, {}
        if (review.environment_type, review.environment_id) != (
                profile.environment_type, profile.environment_id):
            raise Abstain("out-of-scope")
        for name, quantity in profile.inputs.items():
            if name in without:
                continue
            found = [r for r in review.readings if r.metric == name]
            if len(found) != 1:
                raise Abstain("ambiguous-input" if found else "missing-input")
            item, = found
            if item.resource not in profile.resources or item.unit != quantity.unit:
                raise Abstain("out-of-scope")
            if not quantity.holds(item.value):
                raise Abstain("out-of-range")
            used[name] = item
        if len({(item.node, item.resource) for item in used.values()}) > 1:
            raise Abstain("ambiguous-input")
        return used

    def _check(self, question, reply):
        """Return the last result if the reply is exact and every reference case agrees."""
        profile = self._profile
        same = "id", "twin", "version", "calibration", "simulation", "fidelity", "evidence"
        if (type(reply) is not dict or reply.keys() != {"schema", "outcome", "results", *same}
                or reply["schema"] != REPLY):
            raise Abstain("malformed")
        if any(reply[k] != question[k] for k in same):
            raise Abstain("mismatch")
        if reply["outcome"] == "abstain" and reply["results"] == []:
            raise Abstain("declined")
        results = reply["results"]
        if (reply["outcome"] != "result" or type(results) is not list
                or len(results) != len(question["runs"])):
            raise Abstain("malformed")
        for result in results:
            if type(result) is not dict or result.keys() != profile.outputs.keys() or not all(
                    type(v) is dict and v.keys() == {"value", "uncertainty"}
                    and _number(v["value"]) and _number(v["uncertainty"])
                    and v["uncertainty"] >= 0 for v in result.values()):
                raise Abstain("malformed")
        *checks, predicted = results
        for case, found in zip(profile.cases, checks):
            if any(abs(found[name]["value"] - value) > case.tolerance
                   for name, value in case.outputs.items()):
                raise Abstain("failed-reference")
        for name, quantity in profile.outputs.items():
            if not quantity.holds(predicted[name]["value"]):
                raise Abstain("out-of-range")
            if predicted[name]["uncertainty"] > quantity.uncertainty:
                raise Abstain("too-uncertain")
        return predicted


def read_profile(document):
    """Build a profile from a decoded trusted document."""
    try:
        shape = dict(document)
        for group in ("inputs", "outputs"):
            shape[group] = {name: Quantity(**q) for name, q in shape[group].items()}
        _require(type(shape["resources"]) is list, "invalid resources")
        shape["resources"] = tuple(shape["resources"])
        shape["cases"] = tuple(Case(**case) for case in shape["cases"])
        return Profile(**shape)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid twin") from exc


TWINS = {"mock": MockTwin, "socket": SocketTwin}


def simulations(items, twins=None):
    """Build consultants by name from decoded trusted configuration."""
    twins = {**TWINS, **(twins or {})}
    _require(type(items) is list, "invalid twins")
    found = {}
    try:
        for item in items:
            _require(item.keys() <= {"name", "type", "options", "profile"}, "unknown field")
            profile = read_profile(item["profile"])
            _identifier(item["name"])
            _require(item["name"] not in found, "repeated twin")
            found[item["name"]] = Simulation(
                profile, twins[item["type"]](profile, **item.get("options", {})))
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid twin") from exc
    return found
