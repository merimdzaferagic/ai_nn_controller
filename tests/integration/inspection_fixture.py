"""Loopback-only test server. Run in a disposable, network-none namespace."""

import time
import uuid

from fastapi import FastAPI, HTTPException
from ai_nn_controller.mcp.fastapi_integration import create_mcp_router
from ai_nn_controller.mcp.server import MCPServer
from ai_nn_controller.mcp.tool_generator import MCPToolGenerator
from ai_nn_controller.mcp.tool_registry import MCPToolRegistry


class Synthetic:
    read_measurements = {3: ["gain", "observed_at", "valid_until", "source_id", "source_ref",
                             "environment_type", "environment_id", "provenance"]}

    @staticmethod
    def get_measurements(app):
        assert app == "Synthetic"
        observed = time.time()
        return {3: {"gain": 4, "observed_at": observed, "valid_until": observed + 5,
                    "source_id": "synthetic-probe", "source_ref": uuid.uuid4().hex,
                    "environment_type": "synthetic", "environment_id": "synthetic-fixture",
                    "provenance": "fixture-v1"}}


class ScopedServer(MCPServer):
    async def handle_request(self, request):
        print(request.method, request.params, flush=True)
        if request.method == "tools/call":
            params = request.params
            if (params != {"name": "Synthetic_get_measurements", "arguments": {"node_id": 3}}
                    or type(params["arguments"]["node_id"]) is not int):
                raise HTTPException(403)
        elif request.method not in {"initialize", "initialized", "tools/list"}:
            raise HTTPException(403)
        return await super().handle_request(request)


def fixture():
    # A fresh process has no applications. Install just the generated read.
    assert not MCPToolRegistry.list_tools()
    MCPToolRegistry.register_tool(MCPToolGenerator._generate_measurement_tool(
        "Synthetic", Synthetic, Synthetic))
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    for route in create_mcp_router(ScopedServer("synthetic-fixture")).routes:
        if route.path == "/mcp/message":
            app.router.routes.append(route)
    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(fixture(), host="127.0.0.1", port=8765)
