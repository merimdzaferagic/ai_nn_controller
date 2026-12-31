"""Read-only observations over the controller's generated MCP tools.

The controller speaks JSON-RPC in single HTTP POST requests to /mcp/message, without
sessions or streaming. It is not a standard MCP transport, so this is not a general
MCP client. The source only calls the generated `{app}_get_measurements` tool. The two
functions are also used by context.tool_executor and runtime.execution, which have their own checks.
"""

import time

from .metrics import _require, load
from .transport import MAX_BODY, PolledSource, factory

PROTOCOL = "2024-11-05"
SERVER = {"name": "aic-controller", "version": "1.0.0"}
PATH = "/mcp/message"


async def call(transport, number, method, params, *, once=False):
    """Return the result of one JSON-RPC request. once is for what must never be sent again."""
    reply = await (transport.once if once else transport.request)(
        PATH, {"jsonrpc": "2.0", "id": number, "method": method, "params": params})
    _require(set(reply) == {"jsonrpc", "id", "result"} and reply["jsonrpc"] == "2.0"
             and type(reply["id"]) is int and reply["id"] == number, "unexpected reply")
    return reply["result"]


async def greet(transport):
    """Open the exchange, and accept only the expected server."""
    hello = await call(transport, 1, "initialize", {
        "protocolVersion": PROTOCOL, "capabilities": {},
        "clientInfo": {"name": "agentic-orchestrator", "version": "1"}})
    _require(hello == {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                       "serverInfo": SERVER}, "unexpected server")
    ack = await transport.request(PATH, {"jsonrpc": "2.0", "method": "initialized"})
    _require(ack == {"jsonrpc": "2.0"}, "unexpected acknowledgement")


class MCPObservationSource(PolledSource):
    """Reads the newest value still waiting for each app from one configured controller.

    The tool returns no time or identity. Values are therefore unqualified unless the
    node itself reports both as measurements, named by the `time` and `identity` options.
    """

    def __init__(self, source, options, clock=time.time, *, token=None):
        super().__init__(source, options, clock, token=token)
        _require(all(place.app for place in source.resources), "every resource needs an app")

    async def _call(self, number, method, params):
        return await call(self._transport, number, method, params)

    async def _ask(self, app, nodes, max_age):
        await greet(self._transport)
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
        return {"values": values, "stale": False, **self._acquired(values)}, frozenset(values)


def mcp_sources(origins, tokens=()):
    """Return a registry factory limited to these origins and named token providers."""
    return factory(MCPObservationSource, origins, tokens)
