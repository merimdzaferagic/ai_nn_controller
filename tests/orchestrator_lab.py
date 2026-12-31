"""A DUMMY controller for tests of the whole Orchestrator, on loopback and without any package."""

import asyncio
import json
import sys
import time

INSTANCE = "6f6a7a52-7f5e-4f0c-9d5e-000000000001"
EMPTY = {"type": "object", "properties": {}, "required": []}


def schema(**properties):
    return {"type": "object", "properties": properties, "required": list(properties)}


class Lab:
    """Offers one app per entry: {app: nodes}. Every app has tools to read, to inspect and to change."""

    def __init__(self, apps=None, *, name="lab", instance=INSTANCE):
        self.name, self.instance = name, instance
        self.apps = {"Demo": (3, 8)} if apps is None else apps
        self.gets, self.calls, self.down = [], [], False
        self.values, self.sent, self.fields = {}, 0, ["gain"]    # {node: values}, one new message per question

    def tools(self, app):
        """Describe the same tools as the controller generates for such an app."""
        node = {"type": "integer", "enum": list(self.apps[app]), "description": "Node"}
        state = {"type": "object", "properties": {"state": {"type": "string", "enum": ["running", "stopped"]}}, "required": ["state"]}
        return {
            f"{app}_get_measurements": ("measurement", {"type": "object", "properties": {"node_id": node}, "required": []}),
            f"{app}_get_state": ("state", EMPTY), f"{app}_set_state": ("state", state),
            f"{app}_get_command_result": ("command_result", schema(receipt_id={"type": "string"})),
            f"{app}_set_gain": ("control", schema(node_id=node, gain={"type": "number", "minimum": 0, "maximum": 100})),
            f"{app}_tune_once": ("agent_controlled", schema(node_id=node, gain={"type": "number", "minimum": 0, "maximum": 100}))}

    def export(self):
        """Return the latest message of every node, sent just now."""
        self.sent, now, nodes = self.sent + 1, time.time(), sorted({n for own in self.apps.values() for n in own})
        apps = {n: {a: {"measurements": list(self.fields)} for a, own in self.apps.items() if n in own} for n in nodes}
        return {"schema": "controller-observations/1", "instance": self.instance, "now": now, "next": self.sent * 100,
                "nodes": {str(n): {"status": "ok" if n in self.values else "none", "gap": False, "refused": 0, "apps": apps[n]} for n in nodes},
                "observations": [{"seq": self.sent * 100 - 50 + at, "node": n, "values": self.values[n], "sent_at": now, "received_at": now,
                                  "source": str(n), "message_id": f"m-{self.sent}-{n}", "correlation_id": None, "stale": False}
                                 for at, n in enumerate(nodes) if n in self.values]}

    def page(self, path):
        """Return the document of a path, or None."""
        parts = path.strip("/").split("/")
        listed = {name: tool for app in self.apps for name, tool in self.tools(app).items()}
        if path == "/mcp/":
            return {"name": "aic-controller", "version": "1.0.0", "protocol": "MCP", "transport": "HTTP/SSE",
                    "stats": {"total_tools": len(listed)}}
        if path == "/apps":
            return {"apps": [{"name": app, "state": "running", "node_id": None, "cell_ids": list(nodes),
                              "time_interval": None} for app, nodes in self.apps.items()], "total": len(self.apps)}
        if path == "/observations?limit=1":
            return {"schema": "controller-observations/1", "instance": self.instance}
        if path.startswith("/observations?"):
            return self.export()
        if parts[0] == "apps" and parts[-1] == "info" and parts[1] in self.apps:
            nodes = self.apps[parts[1]]
            return {"app_name": parts[1], "aic_app_id": 1, "cell_ids": list(nodes), "control_loop_update_time": 1,
                    "read_measurements": {str(n): list(self.fields) for n in nodes}, "control_functions": {str(n): ["SET_GAIN"] for n in nodes},
                    "command_acknowledgments": False}
        if parts[:2] == ["mcp", "tools"] and parts[-1] in self.apps:
            own = [{"name": n, "description": "DUMMY", "inputSchema": s} for n, (_, s) in self.tools(parts[-1]).items()]
            return {"app": parts[-1], "tools": own, "count": len(own)}
        if parts[:2] == ["mcp", "schema"] and parts[-1] in listed:
            kind, found = listed[parts[-1]]
            app = next(a for a in self.apps if parts[-1] in self.tools(a))
            return {"name": parts[-1], "description": "DUMMY", "inputSchema": found, "app": app, "type": kind}
        return None

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.origin = "http://127.0.0.1:%d" % self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()

    async def _serve(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            method, path, _ = head.split(" ", 2)
            size = next((int(line.split(":")[1]) for line in head.split("\r\n") if line.lower().startswith("content-length:")), 0)
            body = await reader.readexactly(size)
            if self.down:
                return
            if method == "GET":
                self.gets.append(path)
                await self._reply(writer, self.page(path))
            else:
                self.calls.append((method, path, body))
                await self.post(writer, path, body)
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def post(self, writer, path, body):
        await self._reply(writer, None)

    @staticmethod
    async def _reply(writer, page, code=200, more=""):
        raw = json.dumps(page).encode()
        writer.write(f"HTTP/1.1 {404 if page is None else code} x\r\ncontent-type: application/json\r\n{more}"
                     f"content-length: {len(raw)}\r\n\r\n".encode() + raw)
        await writer.drain()


class McpLab(Lab):
    """Also answers MCP messages, for tools that look. used lists the calls, and result can change an answer."""

    def __init__(self, *args, **options):
        super().__init__(*args, **options)
        self.used, self.result, self.values = [], lambda name, arguments, found: found, {3: {"gain": 41.0}, 8: {"gain": 7.0}}

    async def post(self, writer, path, body):
        message = json.loads(body)
        reply = {"jsonrpc": "2.0", "id": message.get("id")}
        listed = {name: tool for app in self.apps for name, tool in self.tools(app).items()}
        if message["method"] == "initialize":
            reply["result"] = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "aic-controller", "version": "1.0.0"}}
        elif message["method"] == "initialized":
            reply = {"jsonrpc": "2.0"}
        elif message["method"] == "tools/list":
            reply["result"] = {"tools": [{"name": n, "description": "DUMMY", "inputSchema": s} for n, (_, s) in listed.items()]}
        else:
            name, arguments = message["params"]["name"], message["params"]["arguments"]
            self.used.append((name, arguments))
            if name.endswith("_get_measurements"):
                found = {"node_id": arguments["node_id"], "measurements": self.values.get(arguments["node_id"])}
            else:
                found = {"app": name.partition("_")[0], "state": "running"}
            found = self.result(name, arguments, {"success": True, "result": found})
            if asyncio.iscoroutine(found):
                found = await found
            reply["result"] = {"content": [{"type": "text", "text": found if type(found) is str else json.dumps(found, indent=2)}]}
        await self._reply(writer, reply)


def call(tool, arguments, key="c1"):
    return {"id": key, "type": "function", "function": {"name": tool, "arguments": arguments if type(arguments) is str else json.dumps(arguments)}}


def calls(*rows, text=None):
    """Return what a model answers to use tools."""
    return {"message": {"role": "assistant", "content": text, "tool_calls": list(rows)}, "finish_reason": "tool_calls"}


def offered(message, part):
    """Return the name of the offered tool that contains these words."""
    return next(t["function"]["name"] for t in message["tools"] if part in t["function"]["name"])


def answers(message):
    """Return what the tools of this review answered so far."""
    return [json.loads(m["content"]) for m in message["messages"] if m["role"] == "tool"]


def lab_settings(lab, tmp_path, **changes):
    """Return a document for one operator, the fixed rule and this controller."""
    token = tmp_path / "alice.token"
    if not token.exists():
        token.write_text("t" * 40)
        token.chmod(0o600)
    return {"version": 1, "enabled": True, "controllers": [{"name": lab.name, "origin": lab.origin, "nodes": [3, 8]}],
            "operators": [{"name": "alice", "token_file": str(token)}],
            "context": {"every": 0.2, "wait": 2}, "review": {"interval": 1, "timeout": 5, "retry": 0.2, "freshness": 30},
            "stages": {"reasoner": {"enabled": True, "mode": "deterministic"}}} | changes


async def until(condition, seconds=8):
    """Wait for something that other tasks do."""
    async with asyncio.timeout(seconds):
        while not (found := condition()):
            await asyncio.sleep(0.02)
    return found


async def observed(parts, *labs):
    """Wait until the first values have been read, so that the first review can know them."""
    if any(source.startswith("readings-") for source in parts["evidence"].sources):
        await until(lambda: all(lab.sent >= 2 for lab in labs))


def loaded(package="agentic_orchestrator."):
    return {name for name in sys.modules if name.startswith(package)}


FIELDS = {"decision": "review", "cites": [], "rationale": "DUMMY rule.", "uncertainty": 0.4, "observations": [],
          "skills": [], "draft": None, "plan": []}


def advice(message, **changes):
    """Answer a review: cite the evidence of the view."""
    items = json.loads(message["messages"][1]["content"])["network"]["items"]
    return FIELDS | {"cites": [i["id"] for i in items if i["kind"] == "evidence"]} | changes


class FakeModel(Lab):
    """A DUMMY model behind the Chat Completions interface. answer maps a message to a dict, text or status code."""

    def __init__(self, answer=advice, usage=(100, 20)):
        super().__init__({})
        self.answer, self.usage, self.seen, self.heads, self.active, self.most = answer, usage, [], [], 0, 0

    @property
    def endpoint(self):
        return self.origin + "/v1/chat/completions"

    async def _serve(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            size = next(int(line.split(":")[1]) for line in head.split("\r\n") if line.lower().startswith("content-length:"))
            message = json.loads(await reader.readexactly(size))
            self.seen.append(message)
            self.heads.append(head)
            self.active += 1
            self.most = max(self.most, self.active)
            try:
                found = self.answer(message)
                if asyncio.iscoroutine(found):
                    found = await found
            finally:
                self.active -= 1
            if type(found) is int:
                return await self._reply(writer, {"error": "x"}, found)
            if type(found) is dict and "message" in found:
                choice = found
            else:
                choice = {"message": {"role": "assistant", "content": found if type(found) is str else json.dumps(found)},
                          "finish_reason": "stop"}
            await self._reply(writer, {"choices": [{"index": 0, **choice}], "usage": {
                "prompt_tokens": self.usage[0], "completion_tokens": self.usage[1]}})
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
