"""One synthetic measurement over the controller's JSON-RPC HTTP dialect."""

import asyncio
import json
import time

from .evidence import Evidence
from .inspection import Event

FIXTURE = "synthetic-fixture"
SOURCE = "synthetic-probe"

_TOOL = "Synthetic_get_measurements"
_VERSION = "2024-11-05"
_SCHEMA = {
    "type": "object",
    "properties": {"node_id": {
        "type": "integer", "enum": [3],
        "description": "Optional: filter measurements to a specific node (available: [3])",
    }},
    "required": [],
}


def _require(condition):
    if not condition:
        raise ValueError("unexpected fixture response")


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


async def _exchange(message):
    # Fixed loopback, no proxy, redirects, cookies, compression or chunking.
    reader, writer = await asyncio.open_connection("127.0.0.1", 8765, limit=8192)
    try:
        body = json.dumps(message).encode()
        writer.write((
            "POST /mcp/message HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
            "Connection: close\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode() + body)
        await writer.drain()
        header = await reader.readuntil(b"\r\n\r\n")
        status, *lines = header[:-4].split(b"\r\n")
        _require(status == b"HTTP/1.1 200 OK")
        headers = _unique([(k.lower(), v.strip()) for k, v in
                           (line.split(b":", 1) for line in lines)])
        _require(headers[b"content-type"] == b"application/json")
        _require(b"transfer-encoding" not in headers and b"content-encoding" not in headers)
        size = int(headers[b"content-length"])
        _require(0 < size <= 16384)
        return json.loads(await reader.readexactly(size), object_pairs_hook=_unique)
    finally:
        writer.close()


async def _sample(exchange):
    async def request(number, method, params):
        response = await exchange(dict(jsonrpc="2.0", id=number, method=method, params=params))
        _require(set(response) == {"jsonrpc", "id", "result"} and response["jsonrpc"] == "2.0")
        _require(type(response["id"]) is int and response["id"] == number)
        return response["result"]

    hello = await request(1, "initialize", {
        "protocolVersion": _VERSION, "capabilities": {},
        "clientInfo": {"name": "agentic-orchestrator", "version": "1"},
    })
    _require(hello["serverInfo"] == {"name": FIXTURE, "version": "1.0.0"})
    _require(hello["protocolVersion"] == _VERSION and hello["capabilities"] == {"tools": {}})
    # This router accepts 'initialized' and emits a bare JSON-RPC envelope.
    ack = await exchange(dict(jsonrpc="2.0", method="initialized"))
    _require(ack == {"jsonrpc": "2.0"})
    listing = await request(2, "tools/list", {})
    _require(set(listing) == {"tools"} and type(listing["tools"]) is list)
    tool, = listing["tools"]
    _require(tool["name"] == _TOOL and tool["inputSchema"] == _SCHEMA)
    _require(type(tool["inputSchema"]["properties"]["node_id"]["enum"][0]) is int)

    reply = await request(3, "tools/call", {"name": _TOOL, "arguments": {"node_id": 3}})
    _require(set(reply) == {"content"} and type(reply["content"]) is list)
    part, = reply["content"]
    _require(set(part) == {"type", "text"} and part["type"] == "text")
    payload = json.loads(part["text"], object_pairs_hook=_unique)
    _require(set(payload) == {"success", "result"} and payload["success"] is True)
    data = payload["result"]
    _require(set(data) == {"node_id", "measurements"})
    _require(type(data["node_id"]) is int and data["node_id"] == 3)
    values = data["measurements"]
    _require(set(values) == {"gain", "observed_at", "valid_until", "source_id", "source_ref",
                             "environment_type", "environment_id", "provenance"})
    _require(values["environment_type"] == "synthetic" and values["environment_id"] == FIXTURE
             and values["source_id"] == SOURCE and values["provenance"] == "fixture-v1")
    evidence = Evidence(identity="node:3", kind="measurement", **values)
    event = Event("telemetry", _TOOL, "synthetic", "node:3", evidence.observed_at,
                  evidence.gain, evidence)
    event.validate(time.time())
    return event


async def read(exchange=_exchange, timeout=1):
    """Retry a transient transport loss once, including fresh discovery."""
    for attempt in range(2):
        try:
            return await asyncio.wait_for(_sample(exchange), timeout)
        except (OSError, asyncio.IncompleteReadError):
            if attempt == 0:
                await asyncio.sleep(0.1)
        except (KeyError, TypeError, ValueError, RecursionError, asyncio.LimitOverrunError):
            return None
    return None
