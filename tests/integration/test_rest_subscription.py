"""Following the controller's export by sequence number, against a feed and the real API."""

import asyncio
from dataclasses import replace
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from test_rest_observations import AMP, LEVEL, MODE, NOW, ROADM, SOURCE, Stub, answer, build, reply, row

from agentic_orchestrator.observation.mcp_source import mcp_sources
from agentic_orchestrator.observation.metric_ledger import MetricLedger
from agentic_orchestrator.observation.metrics import MetricObservation, Resource
from agentic_orchestrator.observation.rest import rest_sources
from agentic_orchestrator.observation.sources import Selection, SourceRegistry, SubscribingSource

LEVELS = Selection(("rx.level",), (AMP,))


def brief(record):
    return record.value if type(record) is MetricObservation else record.reason


def level(seq, value=None, node=3, **changes):
    return row(node, seq, values={"level": seq if value is None else value}, **changes)


def page(*rows, next=None, instance="i1", **states):
    doc = answer(*rows, instance=instance, next=next or max([item["seq"] for item in rows], default=0))
    for node, change in states.items():
        doc["nodes"][node[1:]].update(change)
    for item in doc["nodes"].values():  # quiet nodes are healthy unless a test says otherwise
        if item["status"] == "none" and "keep" not in item:
            item["status"] = "ok"
        item.pop("keep", None)
    return reply(doc)


def follow(*replies, count, selection=LEVELS, source=SOURCE, extra=0.0, **kwargs):
    """Take count records, then check for `extra` seconds that nothing else arrives."""
    async def go():
        async with Stub(*replies) as stub:
            item = build(stub.origin, source, interval=0.1, **kwargs)
            stream, records = item.subscribe(selection), []
            for _ in range(count):
                records.append(await asyncio.wait_for(anext(stream), 3))
            if extra:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(anext(stream), extra)
            await stream.aclose()
            return records, [request.split()[1] for request in stub.requests]
    return asyncio.run(go())


# Order, scope and position

def test_each_kept_sample_arrives_once_in_order():
    records, paths = follow(page(level(4)), page(level(5), level(6), next=8), page(level(9)), page(next=9),
                            count=4, extra=0.4)
    assert [brief(r) for r in records] == [4, 5, 6, 9]
    assert paths[0] == "/observations?app=Reader&max_age=5"
    assert [path.split("max_age=5")[1] for path in paths[1:4]] == [
        "&after=4&limit=15", "&after=8&limit=15", "&after=9&limit=15"]
    assert len({r.observation_id for r in records}) == 4


def test_only_selected_series_are_reported():
    mixed = page(level(1), row(4, 2), row(3, 3), row(5, 4) | {"source": "5"}, n3={}, n4={})
    doc = json.loads(mixed.split(b"\r\n\r\n", 1)[1])
    doc["nodes"]["5"] = doc["nodes"]["4"]
    records, _ = follow(reply(doc), page(next=4), count=1, extra=0.3, selection=Selection(("mode",), (AMP,)))
    assert [(r.metric, r.node, r.value) for r in records] == [("mode", "3", "auto")]


def test_every_app_keeps_its_own_position():
    source = replace(SOURCE, metrics=(LEVEL, MODE), resources=(AMP, Resource("3", "node:3", "Two")))
    one, two = page(level(5)), json.loads(page(level(7), next=8).split(b"\r\n\r\n", 1)[1])
    for item in two["nodes"].values():
        item["apps"] = {"Two": {"measurements": "all", "commands": []}}
    # Wait for actual samples on the second poll instead of racing a fixed sleep.
    later = two | {"observations": [level(10)], "next": 10}
    records, paths = follow(one, reply(two), page(level(9)), reply(later), count=4,
                            source=source, selection=Selection(("rx.level",)))
    assert [brief(r) for r in records] == [5, 7, 9, 10]
    assert "app=Reader" in paths[2] and "after=5&" in paths[2] and "app=Two" in paths[3] and "after=8&" in paths[3]


def test_a_full_page_is_followed_at_once_and_a_quiet_feed_is_not_hammered():
    full = page(*(level(seq) for seq in range(2, 17)))
    began = time.monotonic()

    async def go():
        async with Stub(page(level(1)), full, page(level(17)), page(next=17)) as stub:
            stream = build(stub.origin, interval=0.5).subscribe(LEVELS)
            for _ in range(17):
                await anext(stream)
            took = time.monotonic() - began
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(anext(stream), 1.2)
            return took, len(stub.requests)
    took, asked = asyncio.run(go())
    assert 0.4 < took < 0.95 and asked <= 6


# Loss, restart and silence

def test_loss_is_reported_before_the_samples_that_survived():
    records, _ = follow(page(level(1)), page(level(8), n3={"gap": True}), page(next=8), count=3, extra=0.3)
    assert [brief(r) for r in records] == [1, "gap", 8] and records[1].status == "unknown"


def test_a_gap_on_another_node_is_not_reported_here():
    records, _ = follow(page(level(1)), page(level(8), n4={"gap": True}), page(next=8), count=2, extra=0.3)
    assert [brief(r) for r in records] == [1, 8]


def test_a_restarted_controller_starts_a_new_history():
    records, paths = follow(page(level(40)), page(level(2), instance="i2"), page(level(3), instance="i2"),
                            page(next=3, instance="i2"), count=3, extra=0.3)
    assert [brief(r) for r in records] == [40, "restart", 3]
    assert "after=40" in paths[1] and "after" not in paths[2] and "after=3" in paths[3]


def test_a_restart_is_noticed_even_if_the_new_count_is_higher():
    records, _ = follow(page(level(4)), page(level(9), instance="i2"), page(level(9), instance="i2"),
                        page(next=9, instance="i2"), count=3, extra=0.3)
    assert [brief(r) for r in records] == [4, "restart", 9]


def test_an_outage_is_reported_once_and_following_resumes_where_it_stopped():
    records, paths = follow(page(level(1)), *["drop"] * 4, page(level(2)), *["drop"] * 2, page(level(3)),
                            page(next=3), count=5, extra=0.3)
    assert [brief(r) for r in records] == [1, "connection", 2, "connection", 3]
    assert "after=1&" in paths[5] and "after=2&" in paths[8]


def test_a_second_outage_without_samples_in_between_is_reported_again():
    records, _ = follow(page(level(1)), *["drop"] * 2, page(next=1), *["drop"] * 2, page(next=1), count=3, extra=0.3)
    assert [brief(r) for r in records] == [1, "connection", "connection"]


def test_a_silent_node_is_reported_once_as_stale():
    old = {"status": "stale"}
    records, _ = follow(page(level(1)), page(next=1, n3=old), page(next=1, n3=old), page(level(2)),
                        page(next=2, n3=old), count=4, extra=0.3)
    assert [brief(r) for r in records] == [1, "expired", 2, "expired"] and records[1].status == "stale"


def test_absent_nodes_and_an_export_that_is_off():
    records, _ = follow(page(next=0, n3={"status": "none", "keep": 1}), count=1, extra=0.3)
    assert [brief(r) for r in records] == ["no-sample"]
    records, _ = follow(reply(answer(nodes=(4,), next=0)), count=1, extra=0.3)
    assert [(r.status, r.reason) for r in records] == [("unavailable", "not-offered")]
    records, paths = follow(reply({}, "404 Not Found"), count=1, extra=0.3, legacy=True)
    assert [brief(r) for r in records] == ["not-offered"] and all("/observations?" in p for p in paths)


def test_unusable_samples_are_absences():
    records, _ = follow(page(level(1, sent_at=990.0)), page(level(2, value=99)), page(level(3, message_id=None)),
                        page(next=3), count=3, extra=0.3)
    assert [brief(r) for r in records] == ["expired", "invalid-value", "no-identity"]


def test_a_resent_message_is_refused_by_the_ledger():
    records, _ = follow(page(level(1, message_id="same")), page(level(2, 1, message_id="same")), count=2)
    ledger = MetricLedger("synthetic", "lab", lambda: NOW)
    key = ledger.bind(SOURCE)
    ledger.append(key, records[0])
    with pytest.raises(ValueError, match="replayed"):
        ledger.append(key, records[1])


# Pages that cannot be trusted

@pytest.mark.parametrize("bad", [
    page(level(6), level(5)), page(level(5), level(5)), page(level(4)), page(level(3)), page(level(9), next=8),
    page(next=2), page(level(5), next=5.0), page(level(5), next=True), page(level(5), instance=""),
    page(level(5), instance=None), page(level(5, source="4")), page(level(5), n3={"status": "fine"}),
    page(level(5), n3={"gap": 0}), reply(answer(level(5), nodes=(4,), next=5)),
    reply(answer(level(5), schema="controller-observations/2", next=5))])
def test_an_inconsistent_page_is_refused_and_the_position_kept(bad):
    records, paths = follow(page(level(4)), bad, page(level(7)), page(next=7), count=3, extra=0.2)
    expected = "restart" if b'"instance": ""' in bad or b'"instance": null' in bad else "invalid"
    if expected == "invalid":
        assert [brief(r) for r in records] == [4, "invalid", 7] and "after=4&" in paths[2]
    else:  # another instance: the following request decides
        assert [brief(r) for r in records] == [4, "restart", 7]


@pytest.mark.parametrize("instance", ["", None, 3])
def test_a_first_page_needs_an_instance(instance):
    records, _ = follow(page(level(4), instance=instance), count=1, extra=0.2)
    assert [brief(r) for r in records] == ["invalid"]


# Backpressure, ending and refusals

def test_a_slow_reader_stops_requests_instead_of_filling_memory():
    async def go():
        async with Stub(page(level(1)), page(level(2), level(3)), page(level(4), n3={"gap": True}),
                        page(next=4)) as stub:
            stream = build(stub.origin, interval=0.1).subscribe(LEVELS)
            seen = [brief(await anext(stream)), brief(await anext(stream))]
            asked = len(stub.requests)
            await asyncio.sleep(0.5)
            assert len(stub.requests) == asked == 2
            return seen + [brief(await anext(stream)) for _ in range(3)]
    assert asyncio.run(go()) == [1, 2, 3, "gap", 4]


def test_closing_ends_a_waiting_stream_and_an_active_poll():
    async def go(replies, wait):
        async with Stub(*replies) as stub:
            item = build(stub.origin, interval=60 if wait else 0.1, timeout=30)
            stream = item.subscribe(LEVELS)
            assert brief(await anext(stream)) == 1
            pending = asyncio.create_task(anext(stream, "ended"))
            await asyncio.sleep(0.3)
            await item.close()
            assert await asyncio.wait_for(pending, 1) == "ended"
            assert not item._pauses
            with pytest.raises(ValueError, match="closed"):
                await anext(item.subscribe(LEVELS))
    asyncio.run(go([page(level(1))], True))
    asyncio.run(go([page(level(1)), "hang"], False))


def test_cancelling_a_stream_leaves_the_source_usable():
    async def go():
        async with Stub(page(level(1)), "hang", page(level(2))) as stub:
            item = build(stub.origin, interval=0.1, timeout=30)
            stream = item.subscribe(LEVELS)
            await anext(stream)
            pending = asyncio.create_task(anext(stream))
            while len(stub.requests) < 2:
                await asyncio.sleep(0.01)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            return [brief(r) for r in await item.read(LEVELS)]
    assert asyncio.run(go()) == [2]


def test_a_read_during_a_poll_does_not_disturb_the_stream():
    async def go():
        async with Stub(page(level(1)), "hang", page(level(2))) as stub:
            item = build(stub.origin, interval=0.1, timeout=0.4)
            stream = item.subscribe(LEVELS)
            await anext(stream)
            other = asyncio.create_task(item.read(LEVELS))
            while len(stub.requests) < 2:
                await asyncio.sleep(0.01)
            following = asyncio.create_task(anext(stream))  # polls while the read is active
            assert [brief(r) for r in await other] == ["timeout"]
            return brief(await following)
    assert asyncio.run(go()) == 2


@pytest.mark.parametrize("interval", [0, 0.05, 61, True, "1", None])
def test_an_unbounded_interval_is_refused(interval):
    with pytest.raises(ValueError, match="interval"):
        build("http://127.0.0.1:1", interval=interval)


def test_only_declared_series_can_be_followed():
    with pytest.raises(ValueError, match="undeclared"):
        follow(page(level(1)), count=1, selection=Selection((), (Resource("9", "node:9", "Reader"),)))


def test_following_is_optional_and_the_message_broker_is_not_supported():
    options = {"origin": "http://a:1", "fields": {"rx.level": "level", "mode": "mode"}}
    assert isinstance(rest_sources(["http://a:1"])(SOURCE, options), SubscribingSource)
    assert not isinstance(mcp_sources(["http://a:1"])(SOURCE, options), SubscribingSource)
    for sources in (rest_sources, mcp_sources):
        with pytest.raises(ValueError, match="origin"):
            sources(["tcp://node_msg_broker:5554"])
    with pytest.raises(ValueError, match="unknown source type"):
        SourceRegistry().configure(json.dumps(
            {"version": 1, "sources": [{"type": "zmq", "source": {}, "options": {}}]}))


# The controller's own export

@pytest.mark.parametrize("wide", [False, True])
def test_the_real_export_is_followed_through_loss_and_restart(monkeypatch, wide):
    pytest.importorskip("fastapi")
    pytest.importorskip("zmq")
    uvicorn = pytest.importorskip("uvicorn")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "controller_components"))
    from ai_nn_controller.managers.AicManager import AicManager
    from ai_nn_controller.observations import SETTING, ObservationStore
    from ai_nn_controller.server import create_app
    from controlled_entity.NodeRunner import NodeRunner

    app = type("Reader", (), {"u_name": "Reader", "cell_ids": [3, 4], "control_functions": {4: ["SET"]},
                              "read_measurements": {3: ["level", "mode"], 4: ["level"]}})
    if wide:
        app.cell_ids.extend(range(10, 34))
        app.read_measurements.update({n: ["blob"] for n in range(10, 34)})
    controller = type("Controller", (), {"observations": ObservationStore([app], 5), "shutdown": lambda self: None,
                                         "_run_controller_only": lambda self: None})()
    if wide:
        for n in range(10, 34):
            controller.observations.record(n, json.dumps({"blob": "x" * 55000}))
    monkeypatch.setenv(SETTING, "5")
    monkeypatch.setattr(AicManager, "get_routers", classmethod(lambda cls: {}))
    api = create_app(controller)

    def send(node, *values):
        for value in values:
            controller.observations.record(node, NodeRunner._build_measurement_payload(
                type("R", (), {"node_id": node}), {"level": value}))

    async def go(origin):
        item = build(origin, clock=time.time, timeout=5, interval=0.1)
        stream = item.subscribe(Selection(("rx.level",), (AMP, ROADM)))
        send(3, 1, 2)
        assert [brief(r) for r in await item.read(LEVELS)] == [2]
        seen = [await anext(stream), await anext(stream)]
        send(4, 5)
        send(3, 3, 4)
        seen += [await anext(stream) for _ in range(3)]
        send(3, *range(10, 20))
        seen += [await anext(stream) for _ in range(6)]
        controller.observations = ObservationStore([app], 5)
        send(3, 30)
        seen += [await anext(stream) for _ in range(4)]
        await item.close()
        assert await anext(stream, "ended") == "ended"
        return [(r.place.node, brief(r)) for r in seen]

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(api, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.01)
        seen = asyncio.run(go("http://127.0.0.1:%d" % listener.getsockname()[1]))
        server.should_exit = True
        thread.join(5)
    # Separate node pages can interleave. Order within each series is invariant.
    middle = [("3", 3), ("4", 5), ("3", 4)] if wide else [("3", 3), ("3", 4), ("4", 5)]
    assert seen == [("3", 2), ("4", "no-sample"), *middle,
                    ("3", "gap"), *(("3", value) for value in range(15, 20)),
                    ("3", "restart"), ("3", 30), ("4", "restart"), ("4", "no-sample")]


def test_oversized_export_uses_only_selected_nodes_and_independent_cursors():
    def single(node, seq, watermark, instance="first"):
        return reply(answer(level(seq, node=node), nodes=(node,), next=watermark, instance=instance))

    large = reply({}, status="413 Content Too Large")
    selection = Selection(("rx.level",), (AMP, ROADM))
    samples, paths = follow(large, single(3, 1, 2), single(4, 4, 4),
                            single(3, 3, 3), single(4, 5, 5), count=4, selection=selection)
    assert [brief(record) for record in samples] == [1, 4, 3, 5]
    assert "node=3" in paths[3] and "after=2&" in paths[3]
    assert "node=4" in paths[4] and "after=4&" in paths[4]

    async def read():
        async with Stub(large, single(3, 6, 6)) as stub:
            item = build(stub.origin)
            result = await item.read(LEVELS)
            assert [brief(record) for record in result] == [6]
            assert len(stub.requests) == 2 and "node=3" in stub.requests[1]
    asyncio.run(read())
