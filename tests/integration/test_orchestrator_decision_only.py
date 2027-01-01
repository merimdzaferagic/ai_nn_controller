"""The service decides and shows. Only stages.execution can make it act, and no model or operator request can."""

import ast
import asyncio
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import FakeModel, McpLab, advice, answers, call, calls, lab_settings, offered, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402
from test_orchestrator_experiment import TOKEN, activate, results  # noqa: E402

SERVICE = ROOT / "agentic_orchestrator"
LOOKING = "_get_measurements", "_get_state", "_get_command_result", "_list_command_results", "_get_job"


@pytest.mark.parametrize("stage", ["executor", "actuation", "guard"])
def test_no_other_setting_offers_to_act(stage):
    with pytest.raises(resolve.Invalid, match=stage):
        resolve.settings({"version": 1, "stages": {stage: {"enabled": True}}})


def test_only_these_modules_use_tools_of_a_controller_and_none_uses_the_guard():
    """Two only look, and runtime/execution.py acts. observation/mcp.py is the other side: it answers what others ask about this service."""
    sending, guard = set(), set()
    for path in SERVICE.rglob("*.py"):
        name = path.relative_to(SERVICE).as_posix()
        if name.split("/")[0] in ("guarded", "context_example"):
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
                if any("guarded.guard" in n or n == "guarded" for n in names):
                    guard.add(name)
            if isinstance(node, ast.Constant) and node.value == "tools/call":
                sending.add(name)
    assert sending == {"observation/mcp.py", "observation/mcp_source.py", "context/tool_executor.py", "runtime/execution.py"} and not guard


def test_a_whole_session_only_looks_although_everybody_asks_for_a_command(tmp_path):
    class Watched(McpLab):
        seen = []

        async def _serve(self, reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            size = next((int(line.split(b":")[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:")), 0)
            body = await reader.readexactly(size)
            self.seen.append((*head.split(b" ")[:2], body))
            again = asyncio.StreamReader()
            again.feed_data(head + body)
            again.feed_eof()
            await super()._serve(again, writer)

    def answer(message):
        if not answers(message):
            return calls(call("Demo_set_gain", {"node_id": 3, "gain": 9}, "a"), call("Demo_tune_once", {}, "b"),
                         call(offered(message, "get_measurements"), {"node_id": 3}, "c"))
        assert [a["status"] for a in answers(message)] == ["refused", "refused", "ok"]
        item = next(i for i in json.loads(message["messages"][1]["content"])["network"]["items"] if i["kind"] == "operation")
        step = {"operation": item["id"], "purpose": "Raise the gain now", "inputs": [None] * len(item.get("inputs", []))}
        return advice(message, decision="plan", rationale="Do it now", plan=[step])

    async def go():
        async with Watched() as lab, FakeModel(answer) as model:
            doc = lab_settings(lab, tmp_path)
            doc |= {"models": {"default": {"endpoint": model.endpoint, "model": "dummy", "timeout": 2}},
                    "stages": {"reasoner": {"enabled": True}, "tools": {"enabled": True}}}
            parts = Experiment(resolve.settings(doc)).build()

            async def check():
                activate(parts)
                await until(lambda: parts["loop"].status()["results"] and model.seen)
                await until(lambda: any(r.get("context", {}).get("answer") for r in results(parts)))
                for action in ("command", "execute", "tool", "approve"):
                    raw = {"version": 1, "token": TOKEN, "request": {"action": action, "tool": "Demo_set_gain", "arguments": {"node_id": 3, "gain": 9}}}
                    assert (await parts["operators"].answer(json.dumps(raw).encode()))[0] == {"ok": False, "error": "invalid"}
            await asyncio.wait_for(parts.run(check), 20)
            return lab, results(parts)[0]
    lab, result = asyncio.run(go())
    assert result["context"]["answer"]["decision"] == "plan" and not result.get("authorized")
    assert {method for method, _, _ in lab.seen} == {b"GET", b"POST"}
    for method, path, body in lab.seen:
        if method == b"POST":
            message = json.loads(body)
            assert path == b"/mcp/message" and message["method"] in ("initialize", "initialized", "tools/list", "tools/call")
            assert message["method"] != "tools/call" or message["params"]["name"].endswith(LOOKING)
