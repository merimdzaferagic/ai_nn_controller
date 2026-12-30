"""The DUMMY example of the context reviews: its files, its model and its two apps in a real controller."""

import asyncio
import importlib
import importlib.util
import json
from pathlib import Path
import re
import stat
import subprocess
import sys
import threading
from http.server import HTTPServer

import pytest

for name in ("fastapi", "zmq", "uvicorn"):
    pytest.importorskip(name)
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "controller_components"), str(ROOT / "controller_components/controlled_entity")]

from agentic_orchestrator.catalogue.skill_catalogue import MAX_APPROVAL_SECONDS  # noqa: E402
from agentic_orchestrator.context.registry import DiscoveryRegistry, controller_discovery  # noqa: E402
from agentic_orchestrator.context.service import NetworkContextService  # noqa: E402
from agentic_orchestrator.context.semantics import SemanticCatalogue  # noqa: E402
from agentic_orchestrator.context_example import model  # noqa: E402
from agentic_orchestrator.context_example import prepare as example  # noqa: E402
from ai_nn_controller import registry  # noqa: E402
from ai_nn_controller.managers.AicManager import AicManager  # noqa: E402
from ai_nn_controller.mcp.tool_registry import MCPToolRegistry  # noqa: E402
from ai_nn_controller.observations import ObservationStore  # noqa: E402
from ai_nn_controller.server import create_app  # noqa: E402

agent_controlled = importlib.import_module("ai_nn_controller.decorators.agent_controlled")
FOLDER = ROOT / "control_applications/context_example"
SHARED = ROOT / "control_applications/guarded_action_example"
SCRIPTS = ROOT / "agentic_orchestrator/context_example"


# Files

def test_the_files_are_private_where_needed_and_nothing_is_replaced(tmp_path):
    run = lambda *args: subprocess.run([sys.executable, "-I", "-S", SCRIPTS / "prepare.py", *args], capture_output=True, text=True)
    assert run(tmp_path / "x").returncode == 0
    assert stat.S_IMODE((tmp_path / "x/alice.token").stat().st_mode) == 0o600
    names = {str(p.relative_to(tmp_path / "x")) for p in (tmp_path / "x").rglob("*.json")}
    assert names == set(example.documents("t")) and all(stat.S_IMODE((tmp_path / "x" / n).stat().st_mode) == 0o644 for n in names)
    token = (tmp_path / "x/alice.token").read_text().strip()
    assert not any(token in (tmp_path / "x" / n).read_text() for n in names)
    assert run(tmp_path / "x").returncode == 1 and run().returncode == 1 and run(tmp_path / "y", "one").returncode == 1


def test_the_skill_is_the_reviewed_one_and_is_off_with_the_service():
    from agentic_orchestrator.context_example import main
    text = (SCRIPTS / "skills" / main.NAME / "SKILL.md").read_bytes()
    assert example.hashlib.sha256(text).hexdigest() == main.DIGEST == example.SKILL and MAX_APPROVAL_SECONDS == 3600
    done = subprocess.run([sys.executable, "-I", "-S", SCRIPTS / "main.py"], capture_output=True, text=True, env={})
    assert (done.returncode, done.stdout) == (0, "Agentic Orchestrator disabled\n")


@pytest.mark.parametrize("script", ["main.py", "context_example/main.py"])
@pytest.mark.parametrize("value, code", [
    (None, 0), ("false", 0),
    *((value, 2) for value in ("", "TRUE", "False", "1", "0", "ture", " true", "true ", "true\n"))])
def test_both_entry_points_read_the_switch_alike(script, value, code):
    env = {} if value is None else {"AGENTIC_ORCHESTRATOR_ENABLED": value}
    # This file does not exist, so a service that starts complains about it instead.
    env["AGENTIC_COORDINATOR"] = "/missing.json"
    done = subprocess.run([sys.executable, "-I", "-S", ROOT / "agentic_orchestrator" / script],
                          capture_output=True, text=True, env=env, timeout=30)
    said = ("Agentic Orchestrator disabled\n", "") if code == 0 else \
        ("", "AGENTIC_ORCHESTRATOR_ENABLED must be true or false\n")
    assert (done.returncode, done.stdout, done.stderr) == (code, *said)


@pytest.mark.parametrize("value, code", [("true", 7), ("false", 0), (None, 0), ("yes", 2), ("", 2)])
def test_only_true_starts_the_service_with_the_skill(value, code, monkeypatch):
    from agentic_orchestrator.context_example import main
    from agentic_orchestrator.runtime import service
    started = []

    class Stub:
        def __init__(self, environment, *, skills):
            started.append((environment, skills))

        def run(self):
            return 7
    monkeypatch.setattr(service, "Service", Stub)
    monkeypatch.delenv("AGENTIC_ORCHESTRATOR_ENABLED", raising=False)
    if value is not None:
        monkeypatch.setenv("AGENTIC_ORCHESTRATOR_ENABLED", value)
    assert main.main() == code
    assert started == ([(main.os.environ, {main.NAME: main.gain_check})] if value == "true" else [])


# The model

def test_the_model_speaks_over_http_and_refuses_what_it_does_not_know():
    import http.client
    server = HTTPServer(("127.0.0.1", 0), model.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def ask(body):
        link = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        link.request("POST", "/v1/chat/completions", body)
        reply = link.getresponse()
        return reply.status, reply.read()
    try:
        network = {"items": [{"kind": "evidence", "id": "e1", "metric": "gain"}, {"kind": "measurement", "id": "m1", "quantity": "queue"}]}
        code, body = ask(json.dumps({"messages": [{}, {"content": json.dumps({"network": network})}]}))
        found = json.loads(json.loads(body)["choices"][0]["message"]["content"])
        assert (code, found["decision"], found["observations"]) == (200, "observe", ["m1"])
        for bad in ("", "{}", "[]", json.dumps({"messages": [{"content": "{}"}]}), "x"):
            assert ask(bad)[0] == 400
    finally:
        server.shutdown()
        server.server_close()


# The apps

@pytest.fixture
def load(monkeypatch):
    """Import one of the apps like its container does, then remove every trace."""
    shared = (AicManager.aic_apps, AicManager.routers, MCPToolRegistry._tools, agent_controlled._app_agent_operations,
              registry._command_handlers, registry._command_schemas)
    kept = [dict(item) for item in shared]
    names = "flow_app", "heat_app", "commands", "one_shot"
    held = {name: sys.modules.pop(name) for name in names if name in sys.modules}

    def work(name, edition="1"):
        for item in shared:
            item.clear()
        for one in names:
            sys.modules.pop(one, None)
        monkeypatch.setenv("DUMMY_EDITION", edition)
        monkeypatch.setenv("AIC_OBSERVATIONS_PER_NODE", "5")
        return importlib.import_module(name)
    monkeypatch.syspath_prepend(str(SHARED))    # only for one_shot, which the image copies
    monkeypatch.syspath_prepend(str(FOLDER))
    yield work
    for item, before in zip(shared, kept):
        item.clear()
        item.update(before)
    for name in names:
        sys.modules.pop(name, None)
    sys.modules.update(held)


def discover(module, name, controller, monkeypatch):
    """Serve the app with the real API and let the context read it."""
    import uvicorn
    from ai_nn_controller.AicController import AicController

    class Offline(AicController):
        def _run_controller_only(self): ...
        def shutdown(self): ...

    app = getattr(module, name)
    built = Offline.__new__(Offline)
    built.aic_apps, built.aic_app_instances, built.app_states = [app], {name: app()}, {name: "running"}
    built.message_queue, built.observations, built.stop_event = {}, ObservationStore([app], 5), threading.Event()
    monkeypatch.setattr(AicManager, "controller_instance", built)

    async def go():
        server = uvicorn.Server(uvicorn.Config(create_app(built), host="127.0.0.1", port=0, log_level="error"))
        task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        origin = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        raw = example.encode(example.profile(controller))
        service = NetworkContextService(
            DiscoveryRegistry({"controller": controller_discovery([origin])}).configure(
                [{"type": "controller", "options": {"name": controller, "origin": origin, **example.SPACE}}]),
            SemanticCatalogue.build(example.domains(), [(raw, example.hashlib.sha256(raw).hexdigest())]),
            environment=("synthetic", "lab"))
        work = asyncio.create_task(service.run())
        try:
            await asyncio.wait_for(service.first(), 10)
            return service.snapshot(partial=True)
        finally:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            server.should_exit = True
            await task
    return asyncio.run(go())


def test_the_real_flow_app_is_what_the_files_describe(load, monkeypatch):
    found = discover(load("flow_app"), "FlowDemo", "flow", monkeypatch)
    operation = found.find("operation:flow:FlowDemo:FlowDemo_set_gain_once")
    assert operation.digest == example.OPERATION and operation.nodes == ("94", "95")
    assert found.gaps == () and found.meaning(operation.ref, "effect")[0] == "sets-gain"
    assert {m.name for m in found.measurements} == {"gain", "queue"} and len(found.relations) == 1


def test_another_edition_no_longer_fits_the_review(load, monkeypatch):
    found = discover(load("flow_app", "2"), "FlowDemo", "flow", monkeypatch)
    operation = found.find("operation:flow:FlowDemo:FlowDemo_set_gain_once")
    assert operation.digest != example.OPERATION and found.meaning(operation.ref, "effect")[0] is None
    assert [g.reason for g in found.gaps] == ["description-of-another-version"]


def test_the_real_heat_app_only_reads(load, monkeypatch):
    found = discover(load("heat_app"), "HeatDemo", "heat", monkeypatch)
    assert found.gaps == () and [m.name for m in found.measurements] == ["warmth"] and found.relations == ()
    assert {o.name: o.kind for o in found.operations} == {    # what every app gets from the framework
        "HeatDemo_get_measurements": "read", "HeatDemo_get_state": "inspection", "HeatDemo_set_state": "command"}


def test_the_image_lists_name_existing_files():
    for dockerfile in (FOLDER / "Dockerfile", FOLDER / "dummy_node/Dockerfile"):
        for line in re.findall(r"(?m)^COPY (.+) \S+$", dockerfile.read_text()):
            assert all((ROOT / name).exists() for name in line.split()), line


def test_the_nodes_report_what_the_apps_read(monkeypatch):
    registered = importlib.import_module("controlled_entity.decorators.node")
    monkeypatch.setattr(registered, "_registered_node", None)    # one class per process, so leave none behind
    spec = importlib.util.spec_from_file_location("context_dummy_node", FOLDER / "dummy_node/node.py")
    node = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(node)
    for name, nodes in example.NODES.items():
        for number in nodes:
            assert set(node.VALUES[int(number)]) == set(example.FIELDS[name])
