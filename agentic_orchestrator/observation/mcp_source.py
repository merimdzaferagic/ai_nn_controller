"""Read-only observations over the controller's generated MCP tools.

The controller speaks JSON-RPC in single HTTP POST requests to /mcp/message, without
sessions or streaming. It is not a standard MCP transport, so this is not a general
MCP client. Only the generated `{app}_get_measurements` tool is ever called.
"""

import time

from .evidence import _number
from .metrics import _require, load
from .transport import MAX_BODY, PolledSource, factory

PROTOCOL = "2024-11-05"
SERVER = {"name": "aic-controller", "version": "1.0.0"}
PATH = "/mcp/message"


class MCPObservationSource(PolledSource):
    """Reads the newest value still waiting for each app from one configured controller.

    The tool returns no time or identity. Values are therefore unqualified unless the
    node itself reports both as measurements, named by the `time` and `identity` options.
    """

    OPTIONS = frozenset({"time", "identity"})

    def __init__(self, source, options, clock=time.time, *, token=None):
        super().__init__(source, options, clock, token=token)
        _require(all(place.app for place in source.resources), "every resource needs an app")
        own = [options[key] for key in ("time", "identity") if key in options]
        _require(len(own) in (0, 2) and all(type(f) is str and 0 < len(f) <= 256 for f in own)
                 and len({*own, *self._fields.values()}) == len(own) + len(self._fields),
                 "name separate time and identity fields, or neither")
        self._own = tuple(own)

    async def _call(self, number, method, params):
        reply = await self._transport.request(
            PATH, {"jsonrpc": "2.0", "id": number, "method": method, "params": params})
        _require(set(reply) == {"jsonrpc", "id", "result"} and reply["jsonrpc"] == "2.0"
                 and type(reply["id"]) is int and reply["id"] == number, "unexpected reply")
        return reply["result"]

    async def _ask(self, app, nodes, max_age):
        hello = await self._call(1, "initialize", {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "agentic-orchestrator", "version": "1"}})
        _require(hello == {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                           "serverInfo": SERVER}, "unexpected server")
        ack = await self._transport.request(PATH, {"jsonrpc": "2.0", "method": "initialized"})
        _require(ack == {"jsonrpc": "2.0"}, "unexpected acknowledgement")
        name = f"{app}_get_measurements"
        offered = self._nodes(name, await self._call(2, "tools/list", {}))
        found = {}
        for number, node in enumerate(nodes, 3):
            if int(node) in offered:
                found[node] = self._sample(int(node), await self._call(
                    number, "tools/call", {"name": name, "arguments": {"node_id": int(node)}}))
        return "read", found

    @staticmethod
    def _nodes(name, listing):
        """Check the tool's exact generated schema and return its nodes. Text is ignored."""
        _require(set(listing) == {"tools"}, "invalid listing")
        tool, = (tool for tool in listing["tools"] if tool["name"] == name)
        schema = tool["inputSchema"]
        selector = schema["properties"]["node_id"]
        nodes = selector["enum"]
        _require(set(tool) == {"name", "description", "inputSchema"}
                 and schema == {"type": "object", "properties": {"node_id": selector},
                                "required": []}
                 and set(selector) == {"type", "enum", "description"}
                 and selector["type"] == "integer" and type(nodes) is list
                 and all(type(node) is int for node in nodes), "changed tool schema")
        return frozenset(nodes)

    def _sample(self, node, reply):
        _require(set(reply) == {"content"}, "invalid result")
        part, = reply["content"]
        _require(set(part) == {"type", "text"} and part["type"] == "text", "invalid content")
        answer = load(part["text"], MAX_BODY)
        _require(set(answer) == {"success", "result"} and answer["success"] is True, "failed read")
        data = answer["result"]
        _require(set(data) == {"node_id", "measurements"} and type(data["node_id"]) is int
                 and data["node_id"] == node, "answer for another node")
        values = data["measurements"]
        _require(values is None or type(values) is dict, "invalid measurements")
        if values is None:
            return None, frozenset()
        row = {"values": values}
        if self._own:
            when, identity = (values.get(field) for field in self._own)
            row |= {"time": when if _number(when) else None, "stale": False,
                    "identity": identity if type(identity) is str and identity else None}
        return row, frozenset(values)


def mcp_sources(origins, tokens=()):
    """Return a registry factory limited to these origins and named token providers."""
    return factory(MCPObservationSource, origins, tokens)
