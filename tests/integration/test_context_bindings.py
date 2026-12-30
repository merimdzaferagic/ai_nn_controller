"""Bindings: which discovered metrics become observations, and which stay unqualified."""

import asyncio
from collections import deque
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import socket
import sys
import threading
import time

import pytest

from agentic_orchestrator.context import bindings as b
from agentic_orchestrator.context.discovery import App, Tool
from agentic_orchestrator.context.registry import DiscoveryRegistry, controller_discovery
from agentic_orchestrator.context.semantics import SemanticCatalogue
from agentic_orchestrator.context.service import NetworkContextService, configure
from agentic_orchestrator.observation.metrics import MetricObservation, NoSample, Resource
from agentic_orchestrator.observation.rest import rest_sources
from agentic_orchestrator.observation.sources import Selection
from test_context_refresh import DOWN, EMPTY, World, run, seen
from test_context_service import Clock, stop, world
from test_rest_observations import Stub, reply, row


def app(name="Demo", state="running", **reads):
    """app("Demo", n3=("level",)) reads level from node 3."""
    reads = {node[1:]: names for node, names in reads.items()}
    enum = json.dumps({"properties": {"node_id": {"description": "f", "enum": sorted(map(int, reads)), "type": "integer"}},
                       "required": [], "type": "object"}, separators=(",", ":"))
    return App(name, state, tuple(sorted(reads.items())), (), (
        Tool(f"{name}_get_state", "state", EMPTY), Tool(f"{name}_set_state", "state", EMPTY),
        Tool(f"{name}_get_measurements", "measurement", enum)))


def described(units, **words):
    """A catalogue that describes the metric level of node 3."""
    raw = json.dumps({
        "schema": "network-profile/1", "profile": "dummy", "revision": "1.0.0", "controller": "lab",
        "environment_type": "synthetic", "environment_id": "bench", "valid_from": 0, "valid_until": 9000,
        "metrics": [{"app": "Demo", "node": "3", "name": "level", "domain": "dummy", **words}]})
    return SemanticCatalogue.build([{"name": "dummy", "quantities": {"any": units}}],
                                   [(raw, hashlib.sha256(raw.encode()).hexdigest())])


def rule(**changes):
    return {"source_id": "bench-levels", "controller": "lab", "producer": "dummy", "trusted_time": True,
            "metrics": [{"key": "rx.level", "field": "level", "type": "number", "unit": "dB"}],
            "options": {"sampled_on_send": True}} | changes


MODE = {"key": "mode", "field": "mode", "type": "state", "unit": "none", "states": ["auto", "manual"]}
LEVEL = rule()["metrics"][0]


def readers(*rules):
    return b.read_rules(json.dumps({"version": 1, "readers": list(rules or (rule(),))}))


def planned(*apps, rules=(), catalogue=None, now=None, **answer):
    """Plan for one answer of the controller, exactly as the running service sees it."""
    result = []

    async def go():
        async with World(seen(*apps, **answer), catalogue=catalogue) as w:
            result.append(b.plan(w.service.snapshot(partial=True), readers(*rules), now or w.clock()))
    run(go())
    return result[0]


def series(plan):
    return [(x.source_id, x.metric, x.place.node) for x in plan.bindings]


def why(plan):
    return {(x.metric, x.node, x.reason) for x in plan.unbound}


# What gets bound

def test_every_advertised_node_is_bound_without_its_name_in_the_rules():
    plan = planned(app(n3=("level",), n12=("level",), n4=("other",)))
    assert series(plan) == [("bench-levels", "rx.level", "3"), ("bench-levels", "rx.level", "12")]
    item, = plan.sources
    assert item.source.resources == (Resource("3", "node:lab:3"), Resource("12", "node:lab:12"))
    assert (item.source.environment_type, item.source.environment_id) == ("synthetic", "bench")
    assert json.loads(item.options) == {"origin": "http://a", "fields": {"rx.level": "level"}, "sampled_on_send": True}
    assert plan.bindings[0].measurements == ("measurement:lab:Demo:3:level",) and not plan.unbound


def test_apps_that_share_a_node_share_one_series():
    plan = planned(app("One", n3=("level",)), app("Two", n3=("level",), n4=("level",)))
    assert series(plan) == [("bench-levels", "rx.level", "3"), ("bench-levels", "rx.level", "4")]
    assert plan.bindings[0].measurements == ("measurement:lab:One:3:level", "measurement:lab:Two:3:level")
    assert all(x.place.app is None for x in plan.bindings)


def test_a_name_alone_gives_no_unit_or_time():
    plan = planned(app(n3=("level", "power_dBm")), rules=[rule(trusted_time=False, options={})])
    assert series(plan) == [("bench-levels", "rx.level", "3")]
    assert plan.sources[0].source.trusted_time is False and "sampled_on_send" not in plan.sources[0].options


def test_what_nobody_advertises_is_not_bound():
    plan = planned(app(n3=("other",)))
    assert not plan.sources and not plan.bindings and why(plan) == {("rx.level", None, "not-advertised")}
    assert why(planned(app(n3=("*",)))) == {("rx.level", None, "not-advertised")}
    assert why(planned(app(n3=("level",)), rules=[rule(controller="other")])) == {("rx.level", None, "no-controller")}


def test_old_records_are_not_bound():
    assert why(planned(app(n3=("level",)), now=99999.0)) == {("rx.level", None, "no-controller")}


def test_a_node_number_that_the_export_cannot_serve_is_named():
    plan = planned(app(**{"n-1": ("level",), "n3": ("level",)}))
    assert series(plan) == [("bench-levels", "rx.level", "3")] and why(plan) == {("rx.level", "-1", "unsupported-node")}


def test_the_acquisition_fields_must_be_advertised_too():
    own = rule(options={"time": "measured", "identity": "sample"})
    plan = planned(app(n3=("level", "measured", "sample"), n4=("level", "measured")), rules=[own])
    assert series(plan) == [("bench-levels", "rx.level", "3")] and why(plan) == {("rx.level", "4", "no-acquisition-data")}


@pytest.mark.parametrize("words, reason", [({"unit": "percent"}, "unit-conflict"), ({"time": "received"}, "time-conflict")])
def test_a_reviewed_description_can_only_take_away(words, reason):
    catalogue = described(["dB", "percent"], quantity="any", **words)
    plan = planned(app(n3=("level", "mode"), n4=("level",)), catalogue=catalogue,
                   rules=[rule(metrics=[LEVEL, MODE])])
    assert sorted(series(plan)) == [("bench-levels", "mode", "3"), ("bench-levels", "rx.level", "4")]
    assert why(plan) == {("rx.level", "3", reason)}


def test_two_controllers_never_share_a_resource_or_identity():
    result = []

    async def go():
        async with World(seen(app(n3=("level",))), seen(app(n3=("level",)), name="hall")) as w:
            result.append(b.plan(w.service.snapshot(), readers(rule(), rule(source_id="hall", controller="hall")), w.clock()))
    run(go())
    assert {(x.source_id, x.place.resource) for x in result[0].bindings} == {
        ("bench-levels", "node:lab:3"), ("hall", "node:hall:3")}


def test_limits_are_named_and_not_silent():
    plan = planned(app(**{f"n{n}": ("level",) for n in range(1, 60)}), app("More", **{f"n{n}": ("level",) for n in range(60, 71)}))
    assert len(plan.bindings) == 64 and ("rx.level", "70", "too-many-nodes") in why(plan) and len(plan.unbound) == 6


# Rules

@pytest.mark.parametrize("rules", [
    [rule(), rule()],
    [rule(), rule(source_id="again")],
    [rule(), rule(source_id="again", metrics=[LEVEL | {"key": "other"}])],
    [rule(), rule(source_id="again", metrics=[LEVEL | {"field": "other"}])],
    [rule(resource="node:"), rule(source_id="hall", controller="hall", resource="node:")],
    [rule(resource="node")],
    [rule(metrics=[])],
    [rule(metrics=[LEVEL, LEVEL])],
    [rule(metrics=[{k: v for k, v in LEVEL.items() if k != "unit"}])],
    [rule(metrics=[{k: v for k, v in LEVEL.items() if k != "field"}])],
    [rule(metrics=[LEVEL | {"field": 3}])],
    [rule(metrics=[LEVEL | {"labels": {"a": ["b"]}}])],
    [rule(options={"origin": "http://elsewhere"})],
    [rule(options={"fields": {}})],
    [rule(options={"legacy": True})],
    [rule(options={"time": "measured"})],
    [rule(options={"sampled_on_send": True, "time": "measured", "identity": "sample"})],
    [rule(options={"time": "level", "identity": "sample"})],
    [rule(trusted_time=1)],
    [rule(path="/apps")],
    [None],
])
def test_ambiguous_or_unknown_rules_are_refused(rules):
    with pytest.raises(ValueError):
        readers(*rules)


@pytest.mark.parametrize("raw", ["[]", '{"version": 2, "readers": []}', '{"version": true, "readers": []}', '{"version": 1}', "x"])
def test_only_the_known_version_is_read(raw):
    with pytest.raises(ValueError):
        b.read_rules(raw)


# Observations that follow the context

def export(*rows, nodes=("3", "4"), fields=("level", "mode"), run="run-1", at=9, status="ok"):
    return reply({"schema": "controller-observations/1", "instance": run, "now": 1000.0, "next": at,
                  "nodes": {n: {"status": status, "gap": False, "refused": {},
                                "apps": {"Demo": {"measurements": list(fields), "commands": []}}} for n in nodes},
                  "observations": list(rows)})


class Bench(World):
    """A context whose controller's export is a stub."""

    def __init__(self, stub, *apps, rules=(), catalogue=None):
        super().__init__(self.answer(stub, *apps), catalogue=catalogue)
        self.stub = stub
        self.binder = b.ObservationBinder(self.service, readers(*rules), rest_sources([stub.origin]), clock=self.clock)

    @staticmethod
    def answer(stub, *apps, **kwargs):
        found = seen(*apps, **kwargs)
        return replace(found, controller=replace(found.controller, origin=stub.origin))

    async def __aexit__(self, *args):
        await self.binder.close()
        await super().__aexit__(*args)

    async def read(self):
        collector = self.binder.collector
        await collector.refresh()
        return {(r.metric, r.place.node): r for r in collector.shown}


def fresh(node, seq, at, **values):
    return row(node, seq, sent_at=at, received_at=at, values={"level": 4.5, "mode": "auto"} | values)


def test_a_sample_keeps_its_own_time_and_identity_when_the_context_changes():
    async def go():
        async with Stub(export(fresh(3, 1, 1000.5))) as stub, Bench(stub, app(n3=("level",))) as w:
            assert w.binder.collector is None
            await w.binder.update()
            w.clock.now += 1
            first = (await w.read())["rx.level", "3"]
            assert type(first) is MetricObservation and (first.measured_at, first.received_at) == (1000.5, 1001.0)
            await w.see(w.answer(stub, app(n3=("level",)), app("New", n3=("level",), n4=("level",))))
            before = w.binder.collector
            await w.binder.update()
            assert w.binder.collector is not before
            again = (await w.read())["rx.level", "3"]
            assert (again.observation_id, again.measured_at) == (first.observation_id, first.measured_at)
            # It was measured before the new collector began, so it is shown but counts no more.
            assert w.binder.collector.current(again.observation_id) is None
    run(go())


def test_nothing_is_rebuilt_while_nothing_changes():
    async def go():
        async with Stub(export(fresh(3, 1, 1000.5))) as stub, Bench(stub, app(n3=("level",))) as w:
            await w.binder.update()
            before = w.binder.collector
            await w.see(w.answer(stub, app(n3=("level",)), app("Unrelated", n9=("other",))))
            await w.binder.update()
            assert w.binder.collector is before
            sample = (await w.read())["rx.level", "3"]
            await w.read()    # the same sample again counts once
            assert before.current(sample.observation_id) and before.accepted("bench-levels") == 1
    run(go())


def test_only_bound_series_are_reported_even_if_the_export_has_more():
    async def go():
        catalogue = described(["percent"], quantity="any", unit="percent")
        both = app(n3=("level", "mode"), n4=("level",))
        async with (Stub(export(fresh(3, 1, 1000.0), fresh(4, 2, 1000.0))) as stub,
                    Bench(stub, both, rules=[rule(metrics=[LEVEL, MODE])], catalogue=catalogue) as w):
            await w.binder.update()
            assert set(await w.read()) == {("mode", "3"), ("rx.level", "4")}
            source, = w.binder.collector._sources.values()
            async def one():
                async for record in source.subscribe(Selection()):
                    found.append((record.metric, record.place.node))
                    if len(found) == 2:
                        return
            found = []
            await one()
            assert set(found) == {("mode", "3"), ("rx.level", "4")}
    run(go())


def test_following_uses_the_cursor_of_this_run_and_starts_over_after_a_restart():
    async def go():
        async with (Stub(export(fresh(3, 1, 1000.0), at=1), export(fresh(3, 2, 1000.0, level=5), at=2),
                         export(at=1, run="run-2"), export(fresh(3, 1, 1000.0, level=6), at=1, run="run-2")) as stub,
                    Bench(stub, app(n3=("level",)), rules=[rule(options={"sampled_on_send": True, "interval": 0.1})]) as w):
            await w.binder.update()
            source, = w.binder.collector._sources.values()
            found = []
            async for record in source.subscribe(Selection()):
                found.append(getattr(record, "value", None) or record.reason)
                if len(found) == 4:
                    break
            assert found == [4.5, 5, "restart", 6]
            paths = [r.split()[1] for r in stub.requests]
            assert ["after=1" in p for p in paths[:3]] == [False, True, False] and "after=2" in paths[2]
    run(go())


@pytest.mark.parametrize("answer, status, reason", [
    (export(fresh(3, 1, 900.0)), "stale", "expired"),
    (export(fresh(3, 1, 1000.0) | {"message_id": None}), "unknown", "no-identity"),
    (export(fresh(3, 1, 1000.0) | {"sent_at": None}), "unknown", "no-source-time"),
    (export(fresh(3, 1, 1000.0, level="high")), "unknown", "invalid-value"),
    (export(status="none"), "unknown", "no-sample"),
    (reply({}, status="404 Not Found"), "unavailable", "not-offered"),
])
def test_what_does_not_qualify_stays_a_typed_absence(answer, status, reason):
    async def go():
        async with Stub(answer) as stub, Bench(stub, app(n3=("level",))) as w:
            await w.binder.update()
            record = (await w.read())["rx.level", "3"]
            assert type(record) is NoSample and (record.status, record.reason) == (status, reason)
    run(go())


def test_an_oversized_export_is_read_node_by_node():
    async def go():
        async with (Stub(reply({}, status="413 Too Large"), export(fresh(3, 1, 1000.0), nodes=("3",)),
                         export(fresh(4, 2, 1000.0), nodes=("4",))) as stub, Bench(stub, app(n3=("level",), n4=("level",))) as w):
            await w.binder.update()
            assert [r.value for r in (await w.read()).values()] == [4.5, 4.5]
            assert ["node=" in r.split()[1] for r in stub.requests] == [False, True, True]
    run(go())


@pytest.mark.parametrize("change", ["outage", "removed", "restarted"])
def test_the_collector_is_withdrawn_as_soon_as_the_context_no_longer_supports_it(change):
    async def go():
        async with Stub(export(fresh(3, 1, 1000.0))) as stub, Bench(stub, app(n3=("level",))) as w:
            await w.binder.update()
            old = w.binder.collector
            await w.see({"outage": DOWN, "removed": w.answer(stub, app(n3=("other",))),
                         "restarted": w.answer(stub, app(n3=("level",)), run="run-2")}[change])
            assert w.binder.collector is None    # even before the next update
            await w.binder.update()
            assert (w.binder.collector is None) == (change != "restarted") and w.binder.collector is not old
            assert (await old._sources["bench-levels"].health()).state == "closed"
            await w.see(w.answer(stub, app(n3=("level",)), run="run-3"))
            await w.binder.update()
            assert w.binder.collector is not None
    run(go())


@pytest.mark.parametrize("stall", [None, "/apps", "/observations?limit=1"])
def test_only_the_interrupted_controller_loses_its_bindings_until_a_coherent_reading(stall):
    """The real discovery and service, with two controllers. Only one restarts or misses a closing check."""
    async def go():
        runs = {"lab": ["run-1"], "other": ["run-1"]}    # what the two checks of one reading see in turn

        def instance(name):
            return lambda count: {"instance": runs[name][(count - 1) % len(runs[name])]}

        async with (world(**{"/observations?limit=1": instance("lab")}) as lab,
                    world(**{"/observations?limit=1": instance("other")}) as other):
            clock, origins = Clock(), {"lab": lab.origin, "other": other.origin}
            context = configure({
                "version": 1, "environment": {"type": "synthetic", "id": "bench"}, "limits": {"retry": 0.05, "attempts": 100},
                "sources": [{"type": "controller", "options": {"name": n, "origin": o, "timeout": 0.5}}
                            for n, o in origins.items()]}, clock=clock)
            rules = readers(rule(), rule(source_id="other-levels", controller="other"))
            binder = b.ObservationBinder(context, rules, rest_sources(list(origins.values())), clock=clock)

            async def until(state):
                async with asyncio.timeout(5):
                    await context.renewed()
                    while context.state != state:
                        await context.renewed()

            def bound():
                return {x.place.resource for x in binder.bindings}

            task = asyncio.create_task(context.run())
            await until("ready")
            await binder.update()
            assert bound() == {"node:lab:3", "node:other:3"}
            before, kept = context.basis("measurement:lab:Demo:3:level"), context.basis("measurement:other:Demo:3:level")

            if stall:
                page = lab.pages[stall]
                first = page(1) if callable(page) else page
                lab.pages[stall] = lambda count: first if count % 2 else "hang"
            else:
                runs["lab"] = ["run-1", "run-2"]
            await until("partial")
            assert binder.collector is None    # even before the next update
            await binder.update()
            assert bound() == {"node:other:3"}
            assert ("measurement:lab:Demo:3:level", "lost") in context.objections(before, partial=True)
            assert context.objections(kept, partial=True) == ()

            if stall:
                lab.pages[stall] = page
            runs["lab"] = ["run-2"]
            await until("ready")
            await binder.update()
            assert bound() == {"node:lab:3", "node:other:3"}
            assert {reason for _, reason in context.objections(before)} == {"changed"} and context.objections(kept) == ()
            await binder.close()
            await stop(task)
    run(go())


def test_an_origin_that_reviewed_code_does_not_allow_is_never_asked():
    async def go():
        async with Stub(export()) as stub, World(Bench.answer(stub, app(n3=("level",)))) as w:
            binder = b.ObservationBinder(w.service, readers(), rest_sources(["http://elsewhere"]), clock=w.clock)
            with pytest.raises(ValueError, match="origin"):
                await binder.update()
            assert binder.collector is None and not stub.requests
    run(go())


def test_after_closing_nothing_is_built_again():
    async def go():
        async with Stub(export()) as stub, Bench(stub, app(n3=("level",))) as w:
            await w.binder.update()
            await w.binder.close()
            with pytest.raises(ValueError):
                await w.binder.update()
            assert w.binder.collector is None
    run(go())


# The real controller

def test_six_nodes_of_a_real_controller_are_bound_and_no_queue_changes(monkeypatch):
    pytest.importorskip("zmq")
    pytest.importorskip("fastapi")
    uvicorn = pytest.importorskip("uvicorn")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "controller_components"))
    from ai_nn_controller.AicApp import AicApp
    from ai_nn_controller.AicController import AicController
    from ai_nn_controller.decorators.aic_app import aic_app
    from ai_nn_controller.managers.AicManager import AicManager
    from ai_nn_controller.mcp.tool_registry import MCPToolRegistry
    from ai_nn_controller.observations import SETTING, ObservationStore
    from ai_nn_controller.server import create_app
    from controlled_entity.NodeRunner import NodeRunner

    monkeypatch.setattr(AicManager, "aic_apps", {})
    monkeypatch.setattr(AicManager, "routers", {})
    MCPToolRegistry.clear()
    nodes = range(93, 99)

    def make(name, number, cells, measured):
        return aic_app(name=name)(type(name, (AicApp,), {
            "aic_app_id": number, "read_measurements": {n: list(measured) for n in cells}, "control_functions": {}}))

    apps = [make("One", 1, nodes, ["level"]), make("Two", 2, (93, 94), ["level", "mode"])]
    controller = object.__new__(AicController)
    controller.stop_event, controller.max_queue_size = threading.Event(), 5
    controller.aic_apps, controller.aic_app_instances = apps, {a.u_name: a() for a in apps}
    controller.app_states = {"One": "running", "Two": "running"}
    controller.message_queue = {n: {a.u_name: deque() for a in apps if n in a.cell_ids} for n in nodes}
    monkeypatch.setattr(AicManager, "controller_instance", controller)
    controller._run_controller_only = controller.shutdown = lambda: None
    controller.observations = ObservationStore(apps, 5)

    def deliver():
        messages = [f'{n};{NodeRunner._build_measurement_payload(type("R", (), {"node_id": n}), {"level": n, "mode": "auto"})}'
                    for n in nodes]

        class Socket:
            def recv(self):
                if not messages:
                    controller.stop_event.set()
                    raise ValueError
                return messages.pop(0).encode()
        controller.stop_event.clear()
        controller.consumer = Socket()
        controller.read_message()

    monkeypatch.setenv(SETTING, "5")
    api, asked = create_app(controller), []

    @api.middleware("http")
    async def note(request, call_next):
        asked.append((request.method, request.url.path))
        return await call_next(request)

    queues = lambda: {n: {a: list(q) for a, q in by.items()} for n, by in controller.message_queue.items()}

    async def go(origin):
        source, = DiscoveryRegistry({"controller": controller_discovery([origin])}).configure([
            {"type": "controller", "options": {"name": "lab", "origin": origin, "environment_type": "synthetic", "environment_id": "bench"}}])
        service = NetworkContextService([source], environment=("synthetic", "bench"))
        task = asyncio.create_task(service.run())
        await service.first()
        binder = b.ObservationBinder(service, readers(rule(metrics=[LEVEL, MODE])), rest_sources([origin]))
        await binder.update()
        assert binder.collector, (service.status(), binder.plan)
        await asyncio.to_thread(deliver)
        before = queues()
        await binder.collector.refresh()
        await binder.collector.refresh()
        result = binder.plan, binder.collector.shown, binder.collector.accepted("bench-levels")
        await binder.close()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert queues() == before and all(q for by in before.values() for q in by.values())
        return result

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(api, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.01)
        try:
            plan, shown, accepted = asyncio.run(go("http://127.0.0.1:%d" % listener.getsockname()[1]))
        finally:
            server.should_exit = True
            thread.join(5)
            MCPToolRegistry.clear()
    assert {(r.metric, r.place.node): r.value for r in shown} == {
        **{("rx.level", str(n)): n for n in nodes}, ("mode", "93"): "auto", ("mode", "94"): "auto"}
    assert accepted == len(plan.bindings) == 8 and [len(x.measurements) for x in plan.bindings if x.metric == "rx.level"] == [2, 2, 1, 1, 1, 1]
    assert {method for method, _ in asked} == {"GET"} and not any(path.endswith("/measurements") for _, path in asked)
