"""The REST observation source against a stub server and the real controller API."""

import asyncio
from dataclasses import replace
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from agentic_orchestrator.observation.metric_ledger import MetricLedger
from agentic_orchestrator.observation.metrics import Metric, MetricObservation, NoSample, Resource, Source
from agentic_orchestrator.observation.rest import RESTObservationSource, rest_sources
from agentic_orchestrator.observation.sources import ObservationSource, Selection, SourceRegistry
from agentic_orchestrator.observation.transport import MAX_BODY

NOW = 1000.0
LEVEL, MODE = Metric("rx.level", "number", "dB", 0, 40), Metric("mode", "state", "none", states=("auto", "manual"))
AMP, ROADM = Resource("3", "node:3", "Reader"), Resource("4", "node:4", "Reader")
SOURCE = Source("controller", "dummy", "synthetic", "lab", (LEVEL, MODE), (AMP, ROADM), trusted_time=True)
FIELDS = {"rx.level": "level", "mode": "mode"}
TOKEN = "s3cret-token-value"


def row(node=3, seq=1, **changes):
    return dict({"seq": seq, "node": node, "values": {"level": 4.5, "mode": "auto"}, "sent_at": 999.0,
                 "received_at": 999.1, "source": str(node), "message_id": f"m{node}-{seq}",
                 "correlation_id": "c1", "stale": False}, **changes)


def answer(*rows, nodes=(3, 4), app="Reader", **changes):
    seen = {item["node"] for item in rows}
    return dict({"schema": "controller-observations/1", "instance": "i1", "now": 999.5, "next": 9,
                 "nodes": {str(n): {"status": "ok" if n in seen else "none", "gap": False, "refused": {},
                                    "apps": {app: {"measurements": ["level", "mode"], "commands": ["SET"]}}}
                           for n in nodes},
                 "observations": list(rows)}, **changes)


def reply(body, status="200 OK", headers=(), kind="application/json", length=None):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    lines = [f"HTTP/1.1 {status}", f"content-type: {kind}",
             f"content-length: {len(raw) if length is None else length}", *headers]
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + raw


class Stub:
    """Answers each connection with the next scripted reply and keeps the raw requests."""

    def __init__(self, *replies):
        self.replies, self.requests, self.open = list(replies), [], 0

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.origin = "http://127.0.0.1:%d" % self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()

    async def _serve(self, reader, writer):
        self.open += 1
        try:
            self.requests.append((await reader.readuntil(b"\r\n\r\n")).decode())
            item = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
            if item == "hang":
                await reader.read()
            elif item != "drop":
                writer.write(item)
                await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            self.open -= 1
            writer.close()


def build(origin, source=SOURCE, clock=lambda: NOW, tokens=None, **options):
    options = {"origin": origin, "fields": FIELDS, "timeout": 1, "sampled_on_send": True, **options}
    if options["sampled_on_send"] is None:
        del options["sampled_on_send"]
    return rest_sources([origin], tokens or {})(source, options, clock)


def run(*replies, selection=Selection(), source=SOURCE, call="read", **kwargs):
    async def go():
        async with Stub(*replies) as stub:
            item = build(stub.origin, source, **kwargs)
            result = await (item.read(selection) if call == "read" else item.discover())
            return result, await item.health(), stub.requests
    return asyncio.run(go())


def reasons(records):
    assert all(type(r) is NoSample for r in records)
    return {(r.status, r.reason) for r in records}


# When a sample was acquired

OWN = {"sampled_on_send": None, "time": "measured", "identity": "sample"}


def cached(seq, sent, **changes):
    values = {"level": 4.5, "mode": "auto", "measured": 996.0, "sample": "s1", **changes}
    return row(seq=seq, sent_at=sent, message_id=f"envelope-{seq}", values=values)


def test_a_fresh_message_does_not_qualify_a_sample_without_acquisition_data():
    records, health, _ = run(reply(answer(row(), row(4))), sampled_on_send=None)
    assert reasons(records) == {("unknown", "unqualified")} and health.state == "ready"


def test_a_cached_reading_keeps_its_time_and_identity_in_every_new_message():
    first, _, _ = run(reply(answer(cached(1, 997.0))), selection=Selection((), (AMP,)), **OWN)
    again, _, _ = run(reply(answer(cached(2, 999.9))), selection=Selection((), (AMP,)), **OWN)
    newer, _, _ = run(reply(answer(cached(3, 999.9, measured=999.0, sample="s2"))),
                      selection=Selection((), (AMP,)), **OWN)
    assert [r.measured_at for r in first + again] == [996.0] * 4 and again[0].valid_until == 1001.0
    assert [r.observation_id for r in first] == [r.observation_id for r in again]
    assert newer[0].value == first[0].value and newer[0].measured_at == 999.0
    assert newer[0].observation_id != first[0].observation_id
    late, _, _ = run(reply(answer(cached(4, 1002.0))), selection=Selection((), (AMP,)), clock=lambda: 1002.0, **OWN)
    assert reasons(late) == {("stale", "expired")}


@pytest.mark.parametrize("change,reason", [
    ({"measured": None}, "no-source-time"), ({"measured": "996"}, "no-source-time"),
    ({"sample": None}, "no-identity"), ({"sample": 1}, "no-identity")])
def test_missing_acquisition_data_is_not_replaced_by_the_message(change, reason):
    records, _, _ = run(reply(answer(cached(1, 999.0, **change))), selection=Selection((), (AMP,)), **OWN)
    assert reasons(records) == {("unknown", reason)}


@pytest.mark.parametrize("change", [
    {"sampled_on_send": 1}, {"time": "measured", "identity": "sample"}, {"sampled_on_send": None, "time": "measured"},
    {"sampled_on_send": None, "time": "level", "identity": "sample"}])
def test_contradictory_acquisition_options_are_refused(change):
    with pytest.raises(ValueError):
        build("http://127.0.0.1:1", **change)


# Reading

def test_reads_several_nodes_and_metrics_with_the_sent_time():
    records, health, requests = run(reply(answer(row(), row(4, 2, values={"level": 7}))))
    level, mode, other, missing = records
    assert (level.metric, level.value, level.unit, level.place) == ("rx.level", 4.5, "dB", AMP)
    assert (level.measured_at, level.received_at, level.valid_until) == (999.0, NOW, 1004.0)
    assert (mode.value, other.value, other.place) == ("auto", 7, ROADM)
    assert (missing.status, missing.reason, missing.metric) == ("unknown", "not-reported", "mode")
    assert (health.state, health.reason) == ("ready", "read")
    assert len(requests) == 1
    assert requests[0].splitlines()[0] == "GET /observations?app=Reader&max_age=5 HTTP/1.1"
    assert "authorization" not in requests[0].lower()


def test_records_enter_the_ledger_once_and_a_repeated_poll_is_a_replay():
    first, _, _ = run(reply(answer(row())))
    again, _, _ = run(reply(answer(row())))
    ledger = MetricLedger("synthetic", "lab", lambda: NOW)
    key = ledger.bind(SOURCE)
    ledger.append(key, first[0])
    ledger.append(key, first[1])
    with pytest.raises(ValueError, match="replayed"):
        ledger.append(key, again[0])
    assert first[0].observation_id != first[1].observation_id


def test_selection_limits_requests_and_results():
    source = replace(SOURCE, resources=(AMP, Resource("4", "node:4", "Other"), Resource("5", "node:5")))
    records, _, requests = run(reply(answer(row())), source=source,
                               selection=Selection(("mode",), (AMP,)))
    assert [(r.metric, r.node) for r in records] == [("mode", "3")]
    assert [r.split()[1] for r in requests] == ["/observations?app=Reader&max_age=5"]
    _, _, requests = run(reply(answer(row(5), nodes=(5,))), source=source,
                         selection=Selection((), (source.resources[2],)))
    assert requests[0].split()[1] == "/observations?max_age=5"
    with pytest.raises(ValueError, match="undeclared"):
        run(reply(answer()), selection=Selection(("power",)))


def test_one_failing_app_does_not_hide_another():
    source = replace(SOURCE, metrics=(LEVEL,), resources=(AMP, Resource("4", "node:4", "Other")))
    records, health, _ = run(reply(b"", "404 Not Found"), reply(answer(row())), source=source,
                             fields={"rx.level": "level"})
    assert type(records[0]) is MetricObservation
    assert (records[1].status, records[1].reason) == ("unavailable", "not-offered")
    assert health.state == "unavailable"


def test_discovery_lists_only_offered_and_declared_metrics():
    body = answer()
    for node in body["nodes"].values():
        node["apps"]["Reader"]["measurements"] = ["level", "undeclared"]
    found, _, _ = run(reply(body), call="discover")
    assert found == (LEVEL,)
    body["nodes"]["3"]["apps"]["Reader"]["measurements"] = "all"
    assert run(reply(body), call="discover")[0] == (LEVEL, MODE)
    found, health, _ = run(reply(b"", "500 Error"), call="discover")
    assert found == () and health.reason == "status"


# Data that cannot be trusted as a sample

@pytest.mark.parametrize("changes,status,reason", [
    ({"sent_at": None}, "unknown", "no-source-time"), ({"message_id": None}, "unknown", "no-identity"),
    ({"source": None}, "unknown", "no-identity"), ({"stale": True}, "stale", "expired"),
    ({"sent_at": 995.0}, "stale", "expired"), ({"sent_at": 1000.1}, "unknown", "future-time"),
    ({"values": {"level": 41, "mode": "off"}}, "unknown", "invalid-value"),
    ({"values": {"level": "4", "mode": 1}}, "unknown", "invalid-value"),
    ({"values": {"level": None, "mode": None}}, "unknown", "invalid-value"),
    ({"values": {"level": [1], "mode": {}}}, "unknown", "invalid-value")])
def test_unqualified_samples_become_typed_absences(changes, status, reason):
    records, health, _ = run(reply(answer(row(**changes))), selection=Selection((), (AMP,)))
    assert len(records) == 2 and reasons(records) == {(status, reason)}
    assert health.state == "ready"


def test_without_trusted_time_nothing_becomes_a_sample():
    records, _, _ = run(reply(answer(row())), source=replace(SOURCE, trusted_time=False),
                        selection=Selection((), (AMP,)))
    assert reasons(records) == {("unknown", "untrusted-time")}


def test_no_sample_yet():
    records, _, _ = run(reply(answer()))
    assert len(records) == 4 and reasons(records) == {("unknown", "no-sample")}


def test_nodes_outside_the_declaration_are_ignored_and_missing_ones_named():
    records, _, _ = run(reply(answer(row(), row(5), nodes=(3, 5))))
    assert [r.place.node for r in records] == ["3", "3", "4", "4"]
    assert reasons(records[2:]) == {("unavailable", "not-offered")}


# Older controllers

def test_legacy_values_are_reported_as_unqualified_never_as_samples():
    legacy = {"app": "Reader", "measurements": {"3": {"level": 4.5, "sent_at": 999}, "4": None}}
    records, health, requests = run(reply(b"", "404 Not Found"), reply(legacy), legacy=True)
    assert [r.split()[1] for r in requests] == ["/observations?app=Reader&max_age=5", "/apps/Reader/measurements"]
    assert [(r.metric, r.place.node, r.reason) for r in records] == [
        ("rx.level", "3", "unqualified"), ("mode", "3", "not-reported"),
        ("rx.level", "4", "no-sample"), ("mode", "4", "no-sample")]
    assert reasons(records) <= {("unknown", r) for r in ("unqualified", "not-reported", "no-sample")}
    assert (health.state, health.reason) == ("ready", "legacy")
    found, _, _ = run(reply(b"", "404 Not Found"), reply(legacy), legacy=True, call="discover")
    assert found == (LEVEL,)


def test_legacy_reading_is_off_by_default_and_needs_an_app():
    records, _, requests = run(reply(b"", "404 Not Found"))
    assert reasons(records) == {("unavailable", "not-offered")} and len(requests) == 1
    source = replace(SOURCE, resources=(Resource("3", "node:3"),))
    records, _, requests = run(reply(b"", "404 Not Found"), source=source, legacy=True)
    assert reasons(records) == {("unavailable", "not-offered")} and len(requests) == 1


@pytest.mark.parametrize("body", [
    {"app": "Other", "measurements": {}}, {"app": "Reader", "measurements": []}, {"measurements": {}},
    {"app": "Reader", "measurements": {"3": [1]}}])
def test_malformed_legacy_answers_are_refused(body):
    records, _, _ = run(reply(b"", "404 Not Found"), reply(body), legacy=True)
    assert reasons(records) == {("unavailable", "invalid")}


# Refusals and failures

@pytest.mark.parametrize("raw,reason", [
    (reply(b"", "401 Unauthorized"), "refused"), (reply(b"", "403 Forbidden"), "refused"),
    (reply(b"", "404 Not Found"), "not-offered"), (reply(b"", "503 Unavailable"), "status"),
    (reply(b"", "302 Found", ["location: http://127.0.0.1:1/other"]), "redirect"),
    (reply(answer(), headers=["transfer-encoding: chunked"]), "invalid"),
    (reply(answer(), headers=["content-encoding: gzip"]), "invalid"),
    (reply(answer(), headers=["content-length: 5"]), "invalid"),
    (reply(answer(), headers=["content-type: application/json"]), "invalid"),
    (reply(answer(), headers=["x-bad"]), "invalid"),
    (reply(answer(), kind="text/html"), "invalid"), (reply(b"{", length=1), "invalid"),
    (reply(answer(), length="-1"), "invalid"), (reply(b"", length=MAX_BODY + 1), "invalid"),
    (reply(answer(), headers=["x: " + "a" * 40000]), "invalid"), (b"HTTP/9 200 OK\r\n\r\n", "invalid"),
    (b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n\r\n{}", "invalid"),
    (reply(b"[" * 50000), "invalid"), (reply(b'{"schema":1,"schema":1}'), "invalid"),
    (reply(b"\xff{}"), "invalid")])
def test_bad_responses_are_unavailable_and_never_followed(raw, reason):
    records, health, requests = run(raw)
    assert len(records) == 4 and reasons(records) == {("unavailable", reason)}
    assert (health.state, health.reason) == ("unavailable", reason)
    assert len(requests) == 1


@pytest.mark.parametrize("body", [
    answer(schema="controller-observations/2"), answer(extra=1), answer(row(), row(seq=2)),
    answer(row(node=5)), answer(row(node=True)), answer(row(source="4")), answer(row(values=[])),
    answer(row(extra=1)), answer(row(sent_at="999")), answer(row(stale=0)), answer(row(message_id="")),
    answer(row(message_id=7)), answer(row(sent_at=float("nan"))), answer(row(correlation_id=0, node="3")),
    answer(observations={}), answer(app="Other"), answer(row(seq=0))])
def test_answers_outside_the_contract_or_scope_are_refused_whole(body):
    records, _, _ = run(reply(body))
    assert reasons(records) == {("unavailable", "invalid")}


def test_transport_loss_is_retried_once():
    records, _, requests = run("drop", reply(answer(row())), selection=Selection((), (AMP,)))
    assert all(type(r) is MetricObservation for r in records) and len(requests) == 2
    records, _, requests = run("drop")
    assert reasons(records) == {("unavailable", "connection")} and len(requests) == 2
    records, _, requests = run(reply(b"{}", length=50))
    assert reasons(records) == {("unavailable", "connection")} and len(requests) == 2


def test_a_closed_port_and_a_silent_server_are_bounded():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        item = build("http://127.0.0.1:%d" % probe.getsockname()[1])
    assert reasons(asyncio.run(item.read(Selection()))) == {("unavailable", "connection")}
    began = time.monotonic()
    records, _, _ = run("hang", timeout=0.2)
    assert reasons(records) == {("unavailable", "timeout")} and time.monotonic() - began < 2


def test_overlapping_reads_do_not_pile_up():
    async def go():
        async with Stub("hang") as stub:
            item = build(stub.origin, timeout=0.3)
            reads = await asyncio.gather(*(item.read(Selection()) for _ in range(20)))
            return reads, len(stub.requests)
    reads, count = asyncio.run(go())
    assert count == 1
    assert sorted(next(iter(reasons(r)))[1] for r in reads) == ["busy"] * 19 + ["timeout"]


def test_close_ends_a_read_and_refuses_more():
    async def go():
        async with Stub("hang") as stub:
            item = build(stub.origin, timeout=30)
            pending = asyncio.create_task(item.read(Selection()))
            while not stub.requests:
                await asyncio.sleep(0.01)
            await item.close()
            await item.close()
            records = await asyncio.wait_for(pending, 1)
            await asyncio.sleep(0.05)
            with pytest.raises(ValueError, match="closed"):
                await item.read(Selection())
            return records, await item.health(), stub.open
    records, health, still_open = asyncio.run(go())
    assert reasons(records) == {("unavailable", "closed")} and health.state == "closed" and not still_open


def test_cancelling_a_read_cancels_it_and_leaves_the_source_usable():
    async def go():
        async with Stub("hang", reply(answer(row()))) as stub:
            item = build(stub.origin, timeout=30)
            pending = asyncio.create_task(item.read(Selection()))
            while not stub.requests:
                await asyncio.sleep(0.01)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            return await item.read(Selection((), (AMP,)))
    assert all(type(r) is MetricObservation for r in asyncio.run(go()))


def test_cancelling_and_closing_together_still_cancels():
    async def go():
        async with Stub("hang") as stub:
            item = build(stub.origin, timeout=30)
            pending = asyncio.create_task(item.read(Selection()))
            while not stub.requests:
                await asyncio.sleep(0.01)
            pending.cancel()
            await item.close()
            with pytest.raises(asyncio.CancelledError):
                await pending
    asyncio.run(go())


@pytest.mark.parametrize("answered", [reply(answer()), reply(b"", "500 Error"), "hang"])
def test_every_connection_is_closed(monkeypatch, answered):
    writers, connect = [], asyncio.open_connection

    async def noted(*args, **kwargs):
        reader, writer = await connect(*args, **kwargs)
        writers.append(writer)
        return reader, writer

    async def go():
        async with Stub(answered) as stub:
            monkeypatch.setattr(asyncio, "open_connection", noted)
            await build(stub.origin, timeout=0.2).read(Selection())
            return [writer.is_closing() for writer in writers]
    assert asyncio.run(go()) == [True]


# Credentials

def test_the_token_is_sent_only_as_a_header_and_appears_nowhere_else(capsys):
    records, health, requests = run(reply(b"", "401 Unauthorized"), tokens={"reader": lambda: TOKEN}, token="reader")
    assert f"\r\nAuthorization: Bearer {TOKEN}\r\n" in requests[0]
    assert TOKEN not in requests[0].splitlines()[0]
    item = build("http://127.0.0.1:1", tokens={"reader": lambda: TOKEN}, token="reader")
    printed = capsys.readouterr()
    assert TOKEN not in repr(records) + repr(health) + repr(item) + repr(vars(item)) + printed.out + printed.err


@pytest.mark.parametrize("value", ["", "a b", "a\r\nX: y", "é", None, "x" * 5000])
def test_an_unusable_token_sends_nothing(value):
    records, _, requests = run(reply(answer()), tokens={"reader": lambda: value}, token="reader")
    assert reasons(records) == {("unavailable", "credentials")} and requests == []


def test_a_failing_token_provider_is_not_quoted():
    def broken():
        raise RuntimeError(TOKEN)
    records, health, requests = run(reply(answer()), tokens={"reader": broken}, token="reader")
    assert reasons(records) == {("unavailable", "credentials")} and requests == []
    assert TOKEN not in repr(records) + repr(health)


def test_a_token_needs_loopback_or_tls():
    tokens = {"reader": lambda: TOKEN}
    with pytest.raises(ValueError, match="https"):
        build("http://controller:8000", tokens=tokens, token="reader")
    build("https://controller:8443", tokens=tokens, token="reader")
    build("http://controller:8000", tokens=tokens)


# Configuration

@pytest.mark.parametrize("origin", [
    "ftp://controller", "controller:8000", "http://", "http://user:pw@controller", "http://controller/path",
    "http://controller/", "http://controller?x=1", "http://controller#x", "http://controller:0",
    "http://controller:99999", "http://con troller", "http://controller\r\nX: y", "HTTP://controller", 5, None])
def test_invalid_origins_are_refused(origin):
    with pytest.raises(ValueError):
        rest_sources([origin])


@pytest.mark.parametrize("origin", ["http://aic_server:8000", "https://controller.example", "http://10.0.0.2"])
def test_container_names_domains_and_addresses_are_valid(origin):
    build(origin)


def test_configuration_cannot_choose_another_host():
    make = rest_sources(["http://controller:8000"])
    with pytest.raises(ValueError, match="origin"):
        make(SOURCE, {"origin": "http://other:8000", "fields": FIELDS}, time.time)


@pytest.mark.parametrize("change", [
    {"fields": {}}, {"fields": {"rx.level": "level"}}, {"fields": dict(FIELDS, extra="x")},
    {"fields": dict(FIELDS, mode="")}, {"fields": dict(FIELDS, mode=1)}, {"fields": dict(FIELDS, mode="level")},
    {"fields": []}, {"timeout": 0}, {"timeout": 31}, {"timeout": True}, {"timeout": "1"}, {"legacy": 1},
    {"token": "unknown"}, {"token": None}, {"path": "/apps/Reader/control"}, {"method": "POST"}])
def test_invalid_options_are_refused(change):
    with pytest.raises(ValueError):
        build("http://127.0.0.1:1", **change)


@pytest.mark.parametrize("source", [
    replace(SOURCE, resources=(Resource("amp", "node:3"),)), replace(SOURCE, resources=(Resource("03", "node:3"),)),
    replace(SOURCE, resources=(AMP, replace(AMP, resource="node:three"))),
    replace(SOURCE, metrics=(LEVEL, replace(MODE, labels=(("side", ("east",)),))))])
def test_declarations_that_rest_cannot_serve_are_refused(source):
    with pytest.raises(ValueError):
        build("http://127.0.0.1:1", source)


def test_reviewed_code_registers_the_type_and_configuration_only_selects_it():
    config = json.dumps({"version": 1, "sources": [{
        "type": "rest", "options": {"origin": "http://controller:8000", "fields": {"rx.level": "level"}},
        "source": {"source_id": "controller", "producer": "dummy", "environment_type": "synthetic",
                   "environment_id": "lab", "trusted_time": True,
                   "metrics": [{"key": "rx.level", "type": "number", "unit": "dB"}],
                   "resources": [{"node": "3", "resource": "node:3", "app": "Reader"}]}}]})
    with pytest.raises(ValueError, match="unknown source type"):
        SourceRegistry().configure(config)
    item, = SourceRegistry({"rest": rest_sources(["http://controller:8000"])}).configure(config)
    assert type(item) is RESTObservationSource and isinstance(item, ObservationSource)
    assert asyncio.run(item.health()).reason == "not-read"


# The real controller API

def test_real_controller_reads_leave_its_queue_alone_and_send_no_write(monkeypatch):
    pytest.importorskip("zmq")
    pytest.importorskip("fastapi")
    uvicorn = pytest.importorskip("uvicorn")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "controller_components"))
    from collections import deque
    from ai_nn_controller.AicController import AicController
    from ai_nn_controller.managers.AicManager import AicManager
    from ai_nn_controller.observations import SETTING, ObservationStore
    from ai_nn_controller.server import create_app
    from controlled_entity.NodeRunner import NodeRunner

    app = type("Reader", (), {"u_name": "Reader", "cell_ids": [3, 4], "control_functions": {4: ["SET"]},
                              "read_measurements": {3: ["level", "mode"], 4: ["level"]}})
    controller = object.__new__(AicController)
    controller.stop_event, controller.max_queue_size = threading.Event(), 5
    controller.aic_apps, controller.app_states = [app], {"Reader": "running"}
    controller.message_queue = {node: {"Reader": deque()} for node in (3, 4)}
    controller._run_controller_only = controller.shutdown = lambda: None
    controller.observations = ObservationStore([app], 5)
    messages = [f'{n};{NodeRunner._build_measurement_payload(type("R", (), {"node_id": n}), {"level": n, "mode": "auto"})}'
                for n in (3, 4)]

    class Socket:
        def recv(self):
            if not messages:
                controller.stop_event.set()
                raise ValueError
            return messages.pop(0).encode()

    controller.consumer = Socket()
    controller.read_message()
    monkeypatch.setenv(SETTING, "5")
    monkeypatch.setattr(AicManager, "get_routers", classmethod(lambda cls: {}))
    api, methods = create_app(controller), []

    @api.middleware("http")
    async def note(request, call_next):
        methods.append((request.method, request.url.path))
        return await call_next(request)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(api, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.01)
        item = build("http://127.0.0.1:%d" % listener.getsockname()[1], clock=time.time, timeout=5)
        before = {node: list(queues["Reader"]) for node, queues in controller.message_queue.items()}
        records = asyncio.run(item.read(Selection()))
        again = asyncio.run(item.read(Selection()))
        found = asyncio.run(item.discover())
        server.should_exit = True
        thread.join(5)
    assert [getattr(r, "value", None) for r in records] == [3, "auto", 4, None]
    assert records[3].reason == "not-reported" and found == (LEVEL, MODE)
    assert [r.observation_id for r in again[:3]] == [r.observation_id for r in records[:3]]
    assert before == {node: list(queues["Reader"]) for node, queues in controller.message_queue.items()}
    assert all(before.values()) and set(methods) == {("GET", "/observations")}
