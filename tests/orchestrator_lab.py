"""A DUMMY controller for tests of the whole Orchestrator, on loopback and without any package."""

import asyncio
import json
import sys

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

    def tools(self, app):
        nodes = list(self.apps[app])
        return {
            f"{app}_get_measurements": ("measurement", schema(node_id={"type": "integer", "enum": nodes})),
            f"{app}_get_state": ("state", EMPTY),
            f"{app}_set_gain": ("control", schema(node_id={"type": "integer", "enum": nodes},
                                                  gain={"type": "number", "minimum": 0, "maximum": 100})),
            f"{app}_get_command_result": ("command_result", schema(command_id={"type": "string"}))}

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
        if parts[0] == "apps" and parts[-1] == "info" and parts[1] in self.apps:
            nodes = self.apps[parts[1]]
            return {"app_name": parts[1], "aic_app_id": 1, "cell_ids": list(nodes), "control_loop_update_time": 1,
                    "read_measurements": {str(n): ["gain"] for n in nodes}, "control_functions": {},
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


def loaded(package="agentic_orchestrator."):
    return {name for name in sys.modules if name.startswith(package)}
