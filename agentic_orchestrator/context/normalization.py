"""Turns a controller's own descriptions into records with a cautious kind for every tool.

A kind follows from the controller's label, the exact name and the exact schema together. If
they do not agree, the kind is unknown. Nothing here calls a tool, reads free text as an
instruction or turns a direct command into something else.
"""

from collections import Counter
from dataclasses import dataclass
import json

from ..goal_lifecycle.goals import _ID
from ..observation.evidence import _number
from ..observation.metrics import _require
from .contracts import (Application, Gap, Measurement, Membership, Node, Operation,
                        ref)
from .discovery import ALL, Discovery

CONSULTABLE = "read", "inspection"
MAX_INPUTS = 32
MAX_CHOICES = 64
TYPES = {"number": (int, float), "integer": (int,), "boolean": (bool,), "string": (str,)}

# Tools that the framework generates with a fixed schema: {suffix: (label, kind, schema)}.
_EMPTY = {"type": "object", "properties": {}, "required": []}
_FIXED = {
    "get_state": ("state", "inspection", _EMPTY),
    "get_command_result": ("command_result", "inspection", {
        "type": "object", "properties": {"receipt_id": {"type": "string"}},
        "required": ["receipt_id"]}),
    "list_command_results": ("command_result", "inspection", {
        "type": "object", "properties": {"status": {"type": "string"},
                                         "limit": {"type": "integer"}}}),
    "get_job": ("job", "inspection", {
        "type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"],
        "additionalProperties": False}),
}


@dataclass(frozen=True, slots=True)
class Input:
    """One value that an operation takes. choices and bounds are None if not stated."""

    name: str
    type: str
    required: bool
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str | int | float | bool, ...] | None = None

    def accepts(self, value):
        return (type(value) in TYPES[self.type] and (type(value) is not float or _number(value))
                and (self.choices is None or value in self.choices)
                and (self.minimum is None or value >= self.minimum)
                and (self.maximum is None or value <= self.maximum))


@dataclass(frozen=True, slots=True)
class Inputs:
    """The inputs of an operation, or the reason why its schema is not supported.

    exact says that the schema refuses other inputs.
    """

    fields: tuple[Input, ...] = ()
    exact: bool = False
    unsupported: str | None = None


def inputs(operation):
    """Read a flat schema of plain values. Anything else is unsupported as a whole."""
    try:
        return _inputs(json.loads(operation.schema))
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        return Inputs(unsupported=str(exc) if type(exc) is ValueError else "malformed")


def _inputs(doc):
    _require(doc.keys() <= {"type", "properties", "required", "additionalProperties",
                            "description", "title"}, "unsupported-keyword")
    _require(doc["type"] == "object" and doc.get("additionalProperties", True) in (True, False),
             "unsupported-type")
    found, required = [], doc.get("required", [])
    _require(type(required) is list and set(required) <= doc["properties"].keys(), "malformed")
    _require(len(doc["properties"]) <= MAX_INPUTS, "too-many-inputs")
    for name, item in sorted(doc["properties"].items()):
        _require(_ID.fullmatch(name), "unsupported-name")
        _require(item.keys() <= {"type", "enum", "minimum", "maximum", "description", "title",
                                 "default"}, "unsupported-keyword")
        _require(type(item["type"]) is str and item["type"] in TYPES, "unsupported-type")
        bounds, choices = [item.get(key) for key in ("minimum", "maximum")], item.get("enum")
        _require(all(b is None or _number(b) for b in bounds)
                 and (bounds == [None, None] or item["type"] in ("number", "integer")), "malformed")
        if None not in bounds:
            _require(bounds[0] <= bounds[1], "malformed")
        if choices is not None:
            _require(type(choices) is list and 0 < len(choices) <= MAX_CHOICES
                     and all(type(c) in TYPES[item["type"]] for c in choices), "malformed")
            choices = tuple(choices)
        found.append(Input(name, item["type"], name in required, *bounds, choices))
    return Inputs(tuple(found), doc.get("additionalProperties") is False)


def consultable(operation):
    """Say whether this only looks. It still permits nothing, and is not a qualified source."""
    return operation.kind in CONSULTABLE


class CapabilityNormalizer:
    """Builds the records of one or more discoveries. It keeps no state."""

    def normalize(self, *discoveries):
        """Return the record collections of a snapshot, by name."""
        _require(all(type(d) is Discovery for d in discoveries), "expected discovery")
        _require(len({d.controller.name for d in discoveries}) == len(discoveries),
                 "repeated controller")
        found = {name: [] for name in ("controllers", "nodes", "applications", "memberships",
                                       "measurements", "operations", "gaps")}
        for item in discoveries:
            self._controller(item, found)
        return {name: tuple(rows) for name, rows in found.items()}

    def _controller(self, item, found):
        me, claim = item.controller.name, item.controller.claim
        gaps = {(gap.subject, gap.reason) for gap in item.gaps}
        incomplete = {subject for subject, _ in gaps}
        names = Counter(tool.name for app in item.apps for tool in app.tools)
        nodes = set()
        found["controllers"].append(item.controller)
        for app in item.apps:
            subject, reads, controls = (ref("application", me, app.name), dict(app.reads),
                                        dict(app.controls))
            found["applications"].append(Application(me, app.name, claim, app.state))
            nodes.update(app.nodes)
            for node in app.nodes:
                member = Membership(me, app.name, node, bool(reads.get(node)),
                                    bool(controls.get(node)), claim)
                found["memberships"].append(member)
                if ALL in reads.get(node, ()):
                    gaps.add((member.ref, "unnamed-metrics"))
                else:
                    found["measurements"] += [Measurement(me, app.name, node, name, claim)
                                              for name in reads.get(node, ())]
            commands = self._commands(app)
            for tool in app.tools:
                kind, where, reason = self._classify(app, tool, commands)
                if names[tool.name] > 1:
                    kind, where, reason = "unknown", (), "name-collision"
                if reason:
                    gaps.add((ref("operation", me, app.name, tool.name), reason))
                found["operations"].append(
                    Operation(me, app.name, tool.name, kind, where, tool.schema, claim))
            # Two tools with one name leave only the later one, without any notice.
            expected = {f"{app.name}_get_state", f"{app.name}_set_state", *commands}
            if any(reads.values()):
                expected.add(f"{app.name}_get_measurements")
            if subject not in incomplete and not expected <= {tool.name for tool in app.tools}:
                gaps.add((subject, "missing-tool"))
        found["nodes"] += [Node(me, node, claim) for node in sorted(nodes)]
        found["gaps"] += [Gap(*gap) for gap in sorted(gaps)]

    @staticmethod
    def _commands(app):
        """Return {tool name: {command: nodes}} for the app's direct commands."""
        found = {}
        for node, commands in app.controls:
            for command in commands:
                found.setdefault(f"{app.name}_{command.lower()}", {}).setdefault(
                    command, []).append(node)
        return found

    @staticmethod
    def _classify(app, tool, commands):
        """Return the kind, its nodes and why it is unknown."""
        unknown = "unknown", ()
        if not tool.name.startswith(app.name + "_"):
            return *unknown, "unexpected-name"
        suffix, schema = tool.name[len(app.name) + 1:], json.loads(tool.schema)
        if tool.name in commands:
            if tool.type != "control" or len(commands[tool.name]) > 1 or suffix in _FIXED:
                return *unknown, "name-collision"
            (nodes,) = commands[tool.name].values()
            return "command", tuple(sorted(nodes)), None
        if tool.type == "control":
            return *unknown, "unknown-command"
        if suffix in _FIXED:
            label, kind, exact = _FIXED[suffix]
            if tool.type != label:
                return *unknown, "name-collision"
            return (kind, (), None) if schema == exact else (*unknown, "changed-schema")
        if suffix == "set_state":  # it starts and stops an app
            return ("command", (), None) if tool.type == "state" else (*unknown, "name-collision")
        if suffix == "get_measurements":
            if tool.type != "measurement":
                return *unknown, "name-collision"
            nodes = _measured(schema)
            seen = {node for node, _ in app.reads}
            return (("read", tuple(sorted(seen)), None) if nodes is not None and seen <= nodes
                    else (*unknown, "changed-schema"))
        if tool.type == "agent_controlled":
            return "operation", _stated(schema, app.nodes), None
        return *unknown, "unknown-type"


def _measured(schema):
    """Return the nodes of a generated measurement tool, or None if it is not one."""
    try:
        selector = schema["properties"]["node_id"]
        nodes = selector["enum"]
        if (schema == {"type": "object", "properties": {"node_id": selector}, "required": []}
                and selector.keys() == {"type", "enum", "description"}
                and selector["type"] == "integer" and all(type(n) is int for n in nodes)):
            return {str(n) for n in nodes}
    except (KeyError, TypeError):
        pass
    return None


def _stated(schema, nodes):
    """Return the nodes that an operation's schema names, if they are all nodes of its app."""
    try:
        found = {str(n) for n in schema["properties"]["node_id"]["enum"]}
    except (KeyError, TypeError):
        return ()
    return tuple(sorted(found)) if found <= set(nodes) else ()
