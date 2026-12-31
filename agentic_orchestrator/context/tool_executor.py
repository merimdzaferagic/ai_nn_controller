"""Uses one tool of the catalogue: checks the call, asks the controller through MCP, bounds the answer.

A caller names a tool by its ID and never an address. The tool is looked up again for every call,
and its schema is compared with what the controller offers at that moment. Only tools that look
are in the catalogue, so nothing that changes something can be reached from here.
"""

import asyncio
from collections import deque
from dataclasses import dataclass
import hashlib
import json
import time

from ..observation.mcp_source import call, greet
from ..observation.metrics import load
from ..observation.transport import MAX_BODY, Refused, Transport
from .contracts import canonical
from .tools import MAX_ARGUMENTS, NODE, ToolDescriptor, ToolRefused

NOTE = "As the app reports it: no unit, no time of measurement, and no evidence for a decision."
KEPT = 256


@dataclass(frozen=True, slots=True)
class ToolResult:
    """What came of one call. status is ok, refused (nothing was asked) or failed."""

    tool: ToolDescriptor | None
    status: str
    reason: str | None
    data: str | None    # canonical JSON
    read_at: float

    def document(self):
        """Return what a model or an operator is told. A failure never carries text of a controller."""
        doc = {"status": self.status}
        if self.reason:
            doc["reason"] = self.reason
        if self.data is not None:
            doc |= {"source": {"controller": self.tool.controller, "app": self.tool.app, "tool": self.tool.name},
                    "read_at": round(self.read_at, 3), "result": json.loads(self.data), "note": NOTE}
        return doc


class McpToolExecutor:
    """limits has seconds and result_bytes. Every call is remembered without its result."""

    def __init__(self, catalogue, limits, *, clock=time.time):
        self._catalogue, self._limits, self._clock = catalogue, limits, clock
        self._records = deque(maxlen=KEPT)

    @property
    def catalogue(self):
        return self._catalogue

    async def run(self, key, arguments, *, allowed=None, reason=None):
        """Use a tool. arguments is an object or its JSON. allowed can refuse the found tool as well.

        reason refuses the call without looking further, for example because of a limit.
        """
        tool, checked, data = None, None, None
        try:
            if reason:
                raise ToolRefused(reason)
            tool = self._catalogue.find(key)
            checked = tool.check(self._decoded(arguments))
            if allowed and not allowed(tool, checked):
                raise ToolRefused("not-allowed")
            async with asyncio.timeout(self._limits.seconds):
                data = await self._ask(tool, checked)
            status, why = "ok", None
        except ToolRefused as exc:
            status, why = "refused", str(exc)
        except TimeoutError:
            status, why = "failed", "timeout"
        except Refused as exc:
            status, why = "failed", str(exc)
        except _Failed as exc:
            status, why = "failed", str(exc)
        except (AttributeError, KeyError, TypeError, ValueError):
            status, why = "failed", "invalid"
        result = ToolResult(tool, status, why, data, self._clock())
        self._records.append({
            "tool": tool and tool.name, "id": tool and tool.id, "controller": tool and tool.controller,
            "arguments": checked, "status": status, "reason": why, "at": result.read_at,
            "sha256": data and hashlib.sha256(data.encode()).hexdigest()})
        return result

    @staticmethod
    def _decoded(arguments):
        if type(arguments) is str:
            try:
                return load(arguments or "{}", MAX_ARGUMENTS)
            except ValueError:
                raise ToolRefused("invalid-arguments") from None
        return arguments

    async def _ask(self, tool, arguments):
        transport = Transport(tool.origin)
        await greet(transport)
        rows = (await call(transport, 2, "tools/list", {}))["tools"]
        now = [row["inputSchema"] for row in rows if row["name"] == tool.name]
        if len(now) != 1 or canonical(now[0]) != tool.schema:
            raise ToolRefused("changed-tool")
        reply = await call(transport, 3, "tools/call", {"name": tool.name, "arguments": arguments})
        part, = reply["content"]
        if part.keys() != {"type", "text"} or part["type"] != "text":
            raise ValueError
        answer = load(part["text"], MAX_BODY)
        found = answer.get("result")
        if answer.get("success") is not True or type(found) is dict and "error" in found:
            raise _Failed("controller-error")
        if type(found) is not dict or NODE in arguments and found.get(NODE) != arguments[NODE]:
            raise ValueError
        data = canonical(found)
        if len(data.encode()) > self._limits.result_bytes:
            raise _Failed("too-large")
        return data

    def taken(self):
        """Return the records since the last time, for the result of a review."""
        rows = list(self._records)
        self._records.clear()
        return rows


class _Failed(Exception):
    """The controller answered with something that cannot be used."""
