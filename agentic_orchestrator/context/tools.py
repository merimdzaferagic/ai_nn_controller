"""The tools of the controllers that a model may be offered, as an immutable catalogue.

Everything comes from discovery: an app that is added brings its tools along. A tool is offered
only if its label, name and exact schema all say that it just looks, and only for the nodes in
scope. The configuration can take tools away and never add one. No text of a controller is passed
on. Nothing in here calls a tool.
"""

from dataclasses import dataclass
import hashlib
import json
import re

from ..observation.metrics import _require
from .normalization import CONSULTABLE, TYPES, Input, inputs

MAX_TEXT = 256
MAX_TOOLS = 128
MAX_ARGUMENTS = 4096
NODE = "node_id"    # how the generated tools name the node
_PLAIN = re.compile(r"[^A-Za-z0-9_-]")
_ABOUT = {
    "get_measurements": "Reads the latest values that the app {app} has for one node of controller {controller}. "
                        "They carry no unit and no time of measurement.",
    "get_state": "Reads whether the app {app} of controller {controller} is running.",
    "get_command_result": "Looks up what became of one earlier command of the app {app} of controller {controller}.",
    "list_command_results": "Lists what became of earlier commands of the app {app} of controller {controller}.",
    "get_job": "Looks up one background job of the app {app} of controller {controller}."}


class ToolRefused(Exception):
    """A tool or its arguments cannot be used, for a short fixed reason."""


@dataclass(frozen=True, slots=True)
class ToolDescriptor:
    """One tool of one run of one controller. The ID changes with its schema, scope or run.

    nodes are the nodes in scope for a tool that takes one, otherwise the tuple is empty.
    """

    id: str
    controller: str
    origin: str
    app: str
    name: str
    kind: str
    nodes: tuple[str, ...]
    fields: tuple[Input, ...]
    schema: str
    digest: str
    instance: str | None
    valid_until: float

    @property
    def about(self):
        return _ABOUT[self.name[len(self.app) + 1:]].format(app=self.app, controller=self.controller)

    def definition(self):
        """Return it in the form that Chat Completions providers take."""
        properties = {}
        for field in self.fields:
            rule = {"type": field.type, "enum": list(field.choices) if field.choices is not None else None,
                    "minimum": field.minimum, "maximum": field.maximum}
            properties[field.name] = {key: value for key, value in rule.items() if value is not None}
        return {"type": "function", "function": {
            "name": self.id, "description": self.about, "strict": False,
            "parameters": {"type": "object", "properties": properties,
                           "required": [f.name for f in self.fields if f.required], "additionalProperties": False}}}

    def check(self, arguments):
        """Return the arguments if the tool takes exactly these."""
        if type(arguments) is not dict or len(json.dumps(arguments)) > MAX_ARGUMENTS:
            raise ToolRefused("invalid-arguments")
        known = {f.name: f for f in self.fields}
        if not arguments.keys() <= known.keys():
            raise ToolRefused("unknown-argument")
        if any(f.required and f.name not in arguments for f in self.fields):
            raise ToolRefused("missing-argument")
        for name, value in arguments.items():
            plain = type(value) is not str or 0 < len(value) <= MAX_TEXT and value.isprintable()
            if type(value) not in TYPES[known[name].type] or not plain or not known[name].accepts(value):
                raise ToolRefused("invalid-argument")
        return dict(arguments)


class ToolCatalogue:
    """Follows a NetworkContextService. rules has kinds, apps (none means every one) and exclude."""

    def __init__(self, context, controllers, rules, *, clock=None):
        self._context, self._rules = context, rules
        self._scope = {c.name: (c.origin, frozenset(c.nodes)) for c in controllers if c.enabled}
        _require(set(rules.kinds) <= set(CONSULTABLE), "a tool that changes something is never offered")
        self._clock = clock or context.now
        self._seen, self._known = {}, (None, (), ())
        self.retired = 0

    def _current(self):
        found = self._context.snapshot(partial=True)
        if found is None:
            return (), ()
        generation, tools, withheld = self._known
        if generation != found.generation:
            tools, withheld = self._read(found)
            self.retired += len({t.id for t in self._known[1]} - {t.id for t in tools})
            self._seen = {key: None for key in [*self._seen, *(t.id for t in tools)][-8 * MAX_TOOLS:]}
            self._known = found.generation, tools, withheld
        now = self._clock()
        return tuple(t for t in tools if now < t.valid_until), withheld

    def tools(self):
        return self._current()[0]

    def withheld(self):
        """Return (name, reason) of every other tool, for the operator."""
        return self._current()[1]

    def definitions(self):
        return [tool.definition() for tool in self.tools()]

    def find(self, key):
        """Return the tool with this ID as it is now."""
        tool = next((t for t in self.tools() if t.id == key), None)
        if tool is None:
            raise ToolRefused("retired-tool" if key in self._seen else "unknown-tool")
        return tool

    def find_name(self, name, controller=None):
        """Return the one tool with the name that the controller uses."""
        rows = [t for t in self.tools() if t.name == name and controller in (None, t.controller)]
        if len(rows) != 1:
            raise ToolRefused("ambiguous-tool" if rows else "unknown-tool")
        return rows[0]

    def _read(self, found):
        controllers = {c.name: c for c in found.controllers if c.claim.availability == "available"}
        # The generated read tool names every node of an app, also those outside the scope.
        inside, tools, withheld = set(), [], []
        for row in found.operations:
            if row.kind == "read" and row.controller in self._scope:
                nodes = {str(n) for n in json.loads(row.schema)["properties"][NODE]["enum"]}
                if nodes <= self._scope[row.controller][1]:
                    inside.add((row.controller, row.app))
        for row in found.operations:
            if row.controller not in controllers or row.claim.availability != "available":
                continue
            reason = self._objection(row, inside)
            if reason is None and len(tools) == MAX_TOOLS:
                reason = "too-many-tools"
            if reason:
                withheld.append((row.name, reason))
            else:
                tools.append(self._describe(row, controllers[row.controller]))
        return tuple(tools), tuple(withheld)

    def _objection(self, row, inside):
        rules = self._rules
        if row.controller not in self._scope:
            return "scope"
        if row.kind not in CONSULTABLE or row.name[len(row.app) + 1:] not in _ABOUT:
            return "kind"
        if row.kind not in rules.kinds or rules.apps and row.app not in rules.apps or row.name in rules.exclude:
            return "configuration"
        found = inputs(row)
        if found.unsupported:
            return "schema"
        if row.kind == "read":
            return None if self._nodes(row) else "scope"
        if row.name.endswith("_get_state"):
            return None
        return None if (row.controller, row.app) in inside else "scope"    # it could answer about any node

    def _nodes(self, row):
        named = {str(n) for n in json.loads(row.schema)["properties"][NODE]["enum"]}
        return tuple(sorted(named & self._scope[row.controller][1], key=lambda n: (len(n), n)))

    def _describe(self, row, controller):
        nodes = self._nodes(row) if row.kind == "read" else ()
        fields = tuple(Input(f.name, f.type, True, choices=tuple(map(int, nodes))) if nodes and f.name == NODE else f
                       for f in inputs(row).fields)
        origin = self._scope[row.controller][0]
        digest = hashlib.sha256(row.schema.encode()).hexdigest()
        identity = json.dumps([row.controller, origin, controller.instance, row.app, row.name, row.kind, digest, nodes])
        key = f"{_PLAIN.sub('_', row.name)[:50]}-{hashlib.sha256(identity.encode()).hexdigest()[:12]}"
        return ToolDescriptor(key, row.controller, origin, row.app, row.name, row.kind, nodes, fields, row.schema,
                              digest, controller.instance, min(row.claim.until, controller.claim.until))

    def status(self):
        tools, withheld = self._current()
        return {"offered": [{"id": t.id, "kind": t.kind, "nodes": list(t.nodes)} for t in tools],
                "withheld": [list(row) for row in withheld[:64]], "retired": self.retired}
