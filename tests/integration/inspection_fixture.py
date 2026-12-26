"""Loopback-only test server. Run in a disposable, network-none namespace."""

import time

from fastapi import FastAPI, HTTPException
from ai_nn_controller.mcp.fastapi_integration import create_mcp_router
from ai_nn_controller.mcp.server import MCPServer
from ai_nn_controller.mcp.tool_generator import MCPToolGenerator
from ai_nn_controller.mcp.tool_registry import MCPToolRegistry


class Synthetic:
    read_measurements = {3: ["gain", "observed_at"]}

    @staticmethod
    def get_measurements(app):
        assert app == "Synthetic"
        return {3: {"gain": 4, "observed_at": time.time()}}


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
