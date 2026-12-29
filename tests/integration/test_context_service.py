"""The optional context bootstrap: never ready too early, never in the way of anything else."""

import asyncio
import hashlib
import json
import signal
import subprocess
import sys

import pytest

from agentic_orchestrator.context import service as s
from agentic_orchestrator.context.contracts import Claim, Controller, Gap
from agentic_orchestrator.context.discovery import App, Discovery
from test_context_discovery import STATE, Stub, info
from test_coordinator import eventually, inspect
from test_operator_intake import client, entry, launch, write

SET = {"name": "Demo_set_state", "description": "", "inputSchema": {
    "type": "object", "properties": {"state": {"type": "string"}}, "required": ["state"]}}
READ = {"name": "Demo_get_measurements", "description": "", "inputSchema": {"type": "object", "required": [], "properties": {
    "node_id": {"type": "integer", "enum": [3], "description": "filter"}}}}


def world(**changes):
    """A stub whose app offers every tool that the framework generates, so nothing is missing."""
    pages = Stub.world(tools=(STATE, SET, READ))
    pages["/mcp/schema/Demo_get_measurements"]["type"] = "measurement"
    return Stub(**pages | changes)


def config(origin="http://127.0.0.1:1", options=None, **changes):
    return {"version": 1, "environment": {"type": "synthetic", "id": "bench"},
            "sources": [{"type": "controller", "options": {"name": "lab", "origin": origin, "timeout": 1}
                         | (options or {})}],
            "limits": {"attempts": 1, "retry": 0.05}} | changes


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class Local:
    """A kind of discovery that answers from a list. The last answer repeats."""

    def __init__(self, *answers, name="lab"):
        self.answers, self.name, self.closed, self.asked = list(answers), name, 0, 0

    async def discover(self):
        self.asked += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return await answer() if callable(answer) else answer

    async def close(self):
        self.closed += 1


def answer(status="complete", name="lab", place=("synthetic", "bench"), at=1000.0, until=1060.0, apps=(App("Demo"),),
           gaps=None):
    up = "unavailable" if status == "unavailable" else "available"
    claim = Claim(name, "observed", at, until, availability=up)
    return Discovery(Controller(name, "http://a", *place, claim), () if status == "unavailable" else apps,
                     ((Gap(f"controller:{name}", "connection"),) if status == "unavailable" else ()) if gaps is None else gaps, status)


def local(*sources, clock=None, log=None, **limits):
    return s.NetworkContextService(sources, environment=("synthetic", "bench"), clock=clock or Clock(), log=log,
                                   limits=s.Limits(**{"attempts": 1, "retry": 0.05} | limits))


async def outcome(service):
    """Run a bootstrap until its first result."""
    task = asyncio.create_task(service.run())
    await asyncio.wait_for(service.first(), 5)
    return task


async def stop(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def app():
    from agentic_orchestrator.context.discovery import Tool
    return App("Demo", "running", tools=tuple(Tool(f"Demo_{n}", "state", json.dumps(
        {"properties": {}, "required": [], "type": "object"}, separators=(",", ":"))) for n in ("get_state", "set_state")))


# States

def test_it_is_ready_only_after_a_complete_discovery():
    async def go():
        async with world() as stub:
            service = s.configure(config(stub.origin), log=(lines := []).append)
            assert service.state == "initializing" and service.snapshot() is None and stub.calls == []
            task = await outcome(service)
            assert service.state == "ready", service.status()
            found = service.snapshot()
            assert [a.name for a in found.applications] == ["Demo"] and found.complete
            assert {method for method, _ in stub.calls} == {"GET"}
            status = service.status()
            assert (status["generation"], status["digest"], status["gaps"]) == (1, found.digest, [])
            assert status["counts"]["applications"] == 1 and stub.origin not in json.dumps(status)
            assert [json.loads(line)["state"] for line in lines] == ["ready"]
            await stop(task)
            assert service.state == "unavailable" and service.snapshot(partial=True) is None
    asyncio.run(go())


def test_while_discovering_it_is_initializing_and_can_be_cancelled():
    async def go():
        async with Stub(**{"/apps": "hang"}) as stub:
            service = s.configure(config(stub.origin))
            task = asyncio.create_task(service.run())
            while ("GET", "/apps") not in stub.calls:
                await asyncio.sleep(0.01)
            assert service.state == "initializing" and service.snapshot(partial=True) is None
            async with asyncio.timeout(1):
                await stop(task)
            assert service.state == "unavailable"
            async with asyncio.timeout(1):
                await service.first()    # nobody waits for a bootstrap that has ended
            with pytest.raises(ValueError, match="once"):
                await service.run()
    asyncio.run(go())


@pytest.mark.parametrize("changes,state", [
    ({"/observations?limit=1": 404}, "partial"), ({"/apps/Demo/info": 500}, "partial"),
    ({"/mcp/schema/Demo_get_state": 404}, "partial"), ({"/apps": 503}, "unavailable"), ({"/mcp/": 302}, "unavailable")])
def test_an_incomplete_context_is_never_ready(changes, state):
    async def go():
        async with world(**changes) as stub:
            service = s.configure(config(stub.origin))
            task = await outcome(service)
            assert service.state == state and service.snapshot() is None
            assert (service.snapshot(partial=True) is not None) == (state == "partial")
            assert service.status()["gaps"]
            await stop(task)
    asyncio.run(go())


def test_a_profile_that_does_not_fit_makes_the_context_partial(tmp_path):
    def profile(node):
        raw = json.dumps({"schema": "network-profile/1", "profile": "p", "revision": "1.0.0", "controller": "lab",
                          "environment_type": "synthetic", "environment_id": "bench", "valid_from": 0,
                          "valid_until": 300000000, "nodes": [{"node": node, "domain": "dummy"}]})
        path = tmp_path / f"{node}.json"
        path.write_text(raw)
        path.chmod(0o600)
        return {"path": str(path), "sha256": hashlib.sha256(raw.encode()).hexdigest()}

    async def go(node):
        clock = Clock()
        async with world() as stub:
            service = s.configure(config(stub.origin, domains=[{"name": "dummy"}], profiles=[profile(node)]), clock=clock)
            task = await outcome(service)
            state, found = service.state, service.snapshot(partial=True)
            await stop(task)
            return state, found.meaning("node:lab:3", "domain")
    assert asyncio.run(go("3")) == ("ready", ("dummy", "declared"))
    assert asyncio.run(go("9")) == ("partial", (None, "unknown"))
    bad = profile("3") | {"sha256": "0" * 64}
    with pytest.raises(ValueError):
        s.configure(config(domains=[{"name": "dummy"}], profiles=[bad]))


def test_a_context_that_has_expired_is_not_used():
    async def go():
        clock = Clock()
        service = local(Local(answer(apps=(app(),))), clock=clock)
        task = await outcome(service)
        assert service.state == "ready", service.status()
        clock.now = 1060.0
        assert service.state == "unavailable" and service.snapshot(partial=True) is None
        assert service.status()["reason"] == "expired"
        clock.now = 999.0    # a clock that went back proves nothing either
        assert service.state == "unavailable"
        await stop(task)
    asyncio.run(go())


# Several sources, and sources that misbehave

def test_one_missing_controller_leaves_a_partial_context():
    async def go():
        service = local(Local(answer(apps=(app(),))), Local(answer("unavailable", "other"), name="other"))
        task = await outcome(service)
        assert service.state == "partial"
        assert [a.controller for a in service.snapshot(partial=True).applications] == ["lab"]
        await stop(task)
    asyncio.run(go())


@pytest.mark.parametrize("bad,reason", [
    (answer(name="other"), "unqualified"), (answer(place=("physical", "bench")), "unqualified"),
    (answer(place=("synthetic", "field")), "unqualified"), (answer(at=2000.0, until=2060.0), "unqualified"),
    (answer(at=1.0, until=2.0), "unqualified"), ({"status": "complete"}, "unqualified"),
    (answer("unavailable", gaps=()), "unqualified"), (answer("partial"), "unqualified"), (answer("fine"), "unqualified"),
    (RuntimeError("secret http://a"), "failed"), (answer(apps=(App("Demo"), App("Demo"))), "invalid")])
def test_an_answer_that_does_not_qualify_gives_no_context_at_all(bad, reason):
    async def go():
        lines = []
        service = local(Local(answer(name="good"), name="good"), Local(bad), log=lines.append)
        task = await outcome(service)
        assert service.state == "unavailable" and service.status()["reason"] == reason
        assert "secret" not in "".join(lines) + json.dumps(service.status())
        await stop(task)
    asyncio.run(go())


def test_a_source_that_hangs_is_stopped_and_attempts_are_bounded():
    async def go():
        async def hang():
            await asyncio.sleep(60)
        source = Local(hang)
        service = local(source, attempts=3, wait=0.05)
        async with asyncio.timeout(3):
            task = await outcome(service)
            while service.status()["attempts"] < 3:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.2)
        assert (source.asked, service.state, service.status()["reason"]) == (3, "unavailable", "timeout")
        await stop(task)
        assert source.closed == 1
    asyncio.run(go())


def test_a_controller_that_starts_later_is_found():
    async def go():
        source = Local(answer("unavailable"), answer(apps=(app(),)))
        service = local(source, attempts=5, log=(lines := []).append)
        task = await outcome(service)
        assert service.state == "unavailable"
        while service.state != "ready":
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        assert source.asked == 2 and service.snapshot().generation == 1
        assert [json.loads(line)["state"] for line in lines] == ["unavailable", "ready"]
        await stop(task)
    asyncio.run(asyncio.wait_for(go(), 5))


# Configuration

def test_explicitly_off_asks_nobody():
    async def go():
        async with world() as stub:
            service = s.configure(config(stub.origin, enabled=False))
            await service.run()
            await service.first()
            assert (service.state, service.snapshot(partial=True), stub.calls) == ("disabled", None, [])
            assert service.status() == {"state": "disabled"}
    asyncio.run(go())


@pytest.mark.parametrize("changes", [
    {"version": 2}, {"version": True}, {"enabled": "yes"}, {"sources": []}, {"sources": {}}, {"extra": 1},
    {"environment": {"type": "synthetic"}}, {"environment": {"type": "real", "id": "x"}}, {"environment": None},
    {"options": {"environment_id": "other"}}, {"options": {"origin": "http://a/path"}}, {"options": {"token": "x"}},
    {"sources": [{"type": "shell", "options": {"origin": "http://a", "name": "x"}}]}, {"domains": {}}, {"profiles": [{}]},
    {"profiles": [{"path": "relative.json", "sha256": "0" * 64}]}, {"limits": {"attempts": 0}},
    {"limits": {"attempts": 101}}, {"limits": {"retry": 0}}, {"limits": {"wait": 121}}, {"limits": {"other": 1}}])
def test_configuration_is_exact(changes):
    s.configure(config())
    options = changes.pop("options", None) if "options" in changes else None
    with pytest.raises((OSError, ValueError)):
        s.configure(config(options=options, **changes))


def test_reviewed_code_can_add_a_kind_of_discovery():
    from agentic_orchestrator.context.registry import DiscoveryRegistry
    made = []

    def make(options, clock):
        made.append(options)
        return Local(answer(), name=options["name"])
    document = config(sources=[{"type": "file", "options": {"name": "lab"}}])
    s.configure(document, kinds=DiscoveryRegistry({"file": make}))
    assert made == [{"name": "lab", "environment_type": "synthetic", "environment_id": "bench"}]


# The service itself

class Server:
    """The stub in a thread of its own, for a service in another process."""

    def __init__(self, stub):
        self.stub = stub

    def __enter__(self):
        import threading
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        asyncio.run_coroutine_threadsafe(self.stub.__aenter__(), self.loop).result(5)
        return self.stub

    def __exit__(self, *_):
        self.loop.call_soon_threadsafe(self.stub.server.close)
        self.loop.call_soon_threadsafe(self.loop.stop)


def save(path, document):
    path.write_text(json.dumps(document))
    path.chmod(0o600)
    return str(path)


def finish(process):
    process.send_signal(signal.SIGTERM)
    out, err = process.communicate(timeout=10)
    assert (process.returncode, err) == (0, "")
    return out


def test_the_service_builds_the_context_and_shows_its_state(tmp_path):
    with Server(world()) as stub:
        env = {"AGENTIC_NETWORK_CONTEXT": save(tmp_path / "context.json", config(stub.origin)), "AGENTIC_INSPECTION": "true"}
        for _ in range(2):    # and again after a restart
            process = launch(tmp_path, **env)
            try:
                eventually(lambda: inspect(process)["context"]["state"] == "ready")
            finally:
                out = finish(process)
            assert json.loads(out)["audit"] == "context"
    assert {method for method, _ in stub.calls} == {"GET"}


@pytest.mark.parametrize("extra", [{}, {"AGENTIC_INSPECTION": "true"}])
def test_absent_or_off_nothing_is_asked_loaded_or_shown(tmp_path, extra):
    with Server(world()) as stub:
        off = save(tmp_path / "off.json", config(stub.origin, enabled=False))
        for env in ({}, {"AGENTIC_NETWORK_CONTEXT": off}):
            process = launch(tmp_path, **env, **extra)
            if extra:
                found = inspect(process)
                assert ("context" in found) == bool(env) and found.get("context", {"state": "disabled"}) == {"state": "disabled"}
            assert finish(process) == ""
    assert stub.calls == []
    code = ("import sys\nsys.path.insert(0, '.')\nfrom agentic_orchestrator.runtime.service import Service\n"
            "import agentic_orchestrator.observation.inspection\n"
            "assert not [m for m in sys.modules if 'orchestrator.context' in m]")
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_a_hanging_controller_delays_neither_start_goals_nor_stop(tmp_path):
    with Server(world(**{"/mcp/": "hang"})) as stub:
        env = {"AGENTIC_NETWORK_CONTEXT": save(tmp_path / "context.json", config(stub.origin, {"timeout": 30})),
               "AGENTIC_GOAL_INTAKE": write(tmp_path / "operators.json", entry()), "AGENTIC_INSPECTION": "true"}
        process = launch(tmp_path, **env)
        try:
            assert client(process, {"action": "list"})[1]["ok"]
            assert inspect(process)["context"]["state"] == "initializing"
        finally:
            finish(process)


def test_a_bad_configuration_stops_the_service_before_anything_starts(tmp_path):
    good = config()
    for path in ("", "relative.json", str(tmp_path / "none"), save(tmp_path / "a.json", good | {"version": 2})):
        process = launch(tmp_path, wait=False, AGENTIC_NETWORK_CONTEXT=path)
        out, err = process.communicate(timeout=10)
        assert (process.returncode, out, err) == (2, "", "Invalid network context configuration\n")
