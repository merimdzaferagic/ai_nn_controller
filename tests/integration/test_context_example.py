"""The DUMMY example of the context reviews: its files, its model and its two apps in a real controller."""

import asyncio
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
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


@pytest.fixture
def running():
    """The model as its own process, like in its container."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    process = subprocess.Popen([sys.executable, "-I", "-S", ROOT / "agentic_orchestrator/context_example/model.py",
                                "127.0.0.1", str(port)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def sockets():
        return sum(os.readlink(fd).startswith("socket:") for fd in Path(f"/proc/{process.pid}/fd").iterdir())

    def probe():
        with socket.create_connection(("127.0.0.1", port), timeout=20) as link:
            link.sendall(b"POST / HTTP/1.0\r\n\r\n")
            return link.makefile("rb").read()

    def connect():
        """Return a connection that the model has accepted. Before, it has only its listener."""
        wait_for(lambda: sockets() == 1)
        link = socket.create_connection(("127.0.0.1", port), timeout=20)
        wait_for(lambda: sockets() == 2)
        return link
    try:
        wait_for(probe)
        yield process, connect, probe
    finally:
        process.kill()
        process.communicate()


def wait_for(ready):
    end = time.monotonic() + 20
    while True:
        try:
            if ready():
                return
        except OSError:
            pass
        assert time.monotonic() < end
        time.sleep(0.01)


def stopped(process):
    """The exit code and all output. Docker would kill it after ten seconds."""
    out, err = process.communicate(timeout=10)
    return process.returncode, out, err


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_the_idle_model_stops_on_a_signal(running, number):
    process, _, probe = running
    process.send_signal(number)
    assert stopped(process) == (0, b"", b"")
    with pytest.raises(ConnectionRefusedError):
        probe()


@pytest.mark.parametrize("content, status", [
    ({"network": {"items": []}}, b"200"), ({"private words": 1}, b"400")])
def test_the_model_finishes_the_answer_in_progress(running, content, status):
    process, connect, _ = running
    body = json.dumps({"messages": [{"content": json.dumps(content)}]}).encode()
    with connect() as link:
        link.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(body) + body[:9])
        process.send_signal(signal.SIGTERM)
        link.sendall(body[9:])
        reply = link.makefile("rb").read()
    assert reply.split()[1] == status
    assert stopped(process) == (0, b"", b"")


def test_a_client_that_stalls_does_not_keep_the_model(running):
    process, connect, _ = running
    with connect() as link:
        link.sendall(b"POST / HTTP/1.1\r\nContent-Length: 9\r\n\r\nword")
        process.send_signal(signal.SIGTERM)
        assert stopped(process) == (0, b"", b"")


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
            assert all((ROOT / name).exists() for name in line.split() if not name.startswith("--")), line


# The images. The modes of a checkout must not matter, so each file is copied with its own.

def copied(dockerfile, stage=-1):
    """Return the mode, source and path in the image of every file in one stage."""
    for line in re.split(r"(?m)^FROM ", dockerfile.read_text())[stage].splitlines():
        if line.startswith("COPY "):
            mode, *sources, target = line.removeprefix("COPY ").split()
            for source in sources:
                yield mode, source, target if not target.endswith("/") else target + Path(source).name


def test_the_image_has_every_file_with_its_own_mode():
    files = [*copied(SCRIPTS / "Dockerfile"), *copied(SCRIPTS / "Dockerfile", 1)]
    assert {mode for mode, *_ in files} == {"--chmod=0444"}
    assert all((ROOT / "agentic_orchestrator" / source).is_file() for _, source, _ in files)
    # It is the image of the service and only what the example adds.
    service = {(source, target) for _, source, target in copied(ROOT / "agentic_orchestrator/Dockerfile")}
    added = {(source, target) for _, source, target in copied(SCRIPTS / "Dockerfile")} - service
    assert added == {
        (name, f"/agentic_orchestrator/{name}") for name in (
            "catalogue/__init__.py", "catalogue/consultant.py", "catalogue/skill_catalogue.py",
            "shadow_example/feedback.py", "context_example/main.py", "context_example/report.py",
            "context_example/skills/dummy-gain-check/SKILL.md")}
    text, stock = ((path / "Dockerfile").read_text() for path in (SCRIPTS, ROOT / "agentic_orchestrator"))
    assert stock.partition("USER ")[0] in text    # a new file of the service belongs in both
    assert re.findall(r"(?m)^USER (.+)$", text) == ["10001:10001"] * 2
    # COPY gives a new directory the mode of its files. Without this step nobody could enter it.
    made = {str(folder) for _, name in added for folder in Path(name).relative_to("/agentic_orchestrator").parents} - {"."}
    assert set(re.search(r"cd /agentic_orchestrator && chmod 0555 (.+)", text)[1].split()) == made


def test_the_copied_files_are_enough_to_run(tmp_path):
    for _, source, target in copied(SCRIPTS / "Dockerfile"):
        path = tmp_path / target.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "agentic_orchestrator" / source, path)
    run = lambda code, **env: subprocess.run([sys.executable, "-I", "-S", *code], capture_output=True, text=True, env=env, cwd=tmp_path)
    folder = tmp_path / "agentic_orchestrator/context_example"
    assert run([folder / "main.py"]).stdout == "Agentic Orchestrator disabled\n"
    done = run([folder / "main.py"], AGENTIC_ORCHESTRATOR_ENABLED="true", AGENTIC_COORDINATOR="/missing.json")
    assert done.returncode == 2 and "AGENTIC_COORDINATOR" in done.stderr and "Traceback" not in done.stderr
    # The report finds all it imports. The skill is read and approved from the copied files.
    done = run(["-c", f"""if True:
        import runpy
        runpy.run_path({str(folder / "report.py")!r})
        build = runpy.run_path({str(folder / "main.py")!r})["gain_check"]
        build.__globals__["ContextSkillConsultant"] = lambda book, *rest, **options: print(type(book).__name__)
        build(None, None)"""])
    assert (done.returncode, done.stdout, done.stderr) == (0, "Catalogue\n", "")


def test_no_container_reads_code_from_the_checkout():
    text = (ROOT / "agentic_orchestrator/compose.context.yaml").read_text()
    mounts = re.findall(r"(?m)^      - (\S+):(/\S+)$", re.sub(r"\$\{[^}]*\}", "CONFIG", text))
    assert mounts == [("CONFIG", "/config:ro"), ("goals", "/state"), ("context_feedback", "/context-feedback")]
    assert text.count("dockerfile: context_example/Dockerfile") == 2 and "user:" not in text


def test_the_apps_need_no_other_example():
    for dockerfile in (FOLDER / "Dockerfile", FOLDER / "dummy_node/Dockerfile"):
        text = dockerfile.read_text()
        assert set(re.findall(r"control_applications/(\w+)/", text)) == {"context_example"}
        assert re.findall(r"(?m)^COPY (?!--chmod=0444 )(\S+)", text) == re.findall(r"COPY (controller_components/\S+)", text)
    # one_shot is made to be copied into an app. Keep the copy the same as the reviewed one.
    assert (FOLDER / "one_shot.py").read_bytes() == (SHARED / "one_shot.py").read_bytes()


def test_the_nodes_report_what_the_apps_read(monkeypatch):
    registered = importlib.import_module("controlled_entity.decorators.node")
    monkeypatch.setattr(registered, "_registered_node", None)    # one class per process, so leave none behind
    spec = importlib.util.spec_from_file_location("context_dummy_node", FOLDER / "dummy_node/node.py")
    node = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(node)
    for name, nodes in example.NODES.items():
        for number in nodes:
            assert set(node.VALUES[int(number)]) == set(example.FIELDS[name])
