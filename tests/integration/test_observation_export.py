# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""The optional observation export: independent, bounded, read-only and absent by default."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import deque
from pathlib import Path

import pytest

pytest.importorskip("zmq")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "controller_components"))

import zmq

from ai_nn_controller import observations
from ai_nn_controller.AicController import AicController
from ai_nn_controller.enums.MeasurementsHandler import MeasurementsHandler
from ai_nn_controller.observations import MAX_BYTES, SETTING, ObservationStore, observations_per_node
from ai_nn_controller.server import create_app
from controlled_entity.NodeRunner import NodeRunner

ALL = MeasurementsHandler.ALL_MEASUREMENTS


class Reader:
    u_name, cell_ids = "Reader", [3, 4]
    read_measurements = {3: ["level", "power"], 4: ["level"]}
    control_functions = {}


class Pilot:
    u_name, cell_ids = "Pilot", [3, 30]
    read_measurements, control_functions = {3: ["temperature"]}, {3: ["SET_GAIN"], 30: ["RESET"]}


def envelope(node, values, **changes):
    runner = type("Runner", (), {"node_id": node})
    message = json.loads(NodeRunner._build_measurement_payload(runner, values))
    message.update(changes)
    return message


class Socket:
    """Delivers the given messages, then stops the reader."""

    def __init__(self, controller, messages):
        self.controller, self.messages = controller, deque(messages)

    def recv(self):
        if self.messages:
            return self.messages.popleft()
        self.controller.stop_event.set()
        raise zmq.Again


def wire(node, message):
    return f"{node};{json.dumps(message)}".encode()


def controller(store=None, apps=(Reader, Pilot), limit=500):
    """A controller as many tests and embedders build it: without running __init__."""
    built = object.__new__(AicController)
    built.stop_event, built.max_queue_size = threading.Event(), limit
    built.aic_apps = [app() for app in apps]
    built.app_states = {app.u_name: "running" for app in apps}
    built.message_queue = {node: {app.u_name: deque(maxlen=limit) for app in apps if node in app.cell_ids}
                           for app in apps for node in app.cell_ids}
    if store is not None:
        built.observations = store
    return built


def deliver(target, *messages):
    target.stop_event.clear()
    target.consumer = Socket(target, messages)
    target.read_message()


def queues(target):
    return {node: {app: list(items) for app, items in apps.items()} for node, apps in target.message_queue.items()}


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(clock):
    return ObservationStore([Reader, Pilot], 3, clock=clock)


@pytest.fixture
def client(monkeypatch, store):
    monkeypatch.setenv(SETTING, "3")
    return TestClient(create_app(controller(store)))


def test_two_readers_see_every_sample_that_the_app_already_consumed(store, clock):
    target = controller(store)
    sent = [envelope(3, {"level": float(n), "power": 1}, ts=999.0) for n in range(3)]
    deliver(target, *(wire(3, message) for message in sent))
    assert target.collect_measurements(target.aic_apps[0])[3] == [message["payload"] for message in sent]
    assert not target.message_queue[3]["Reader"]

    first, second = store.read(after=0), store.read(after=0)
    assert first == second
    assert [row["values"]["level"] for row in first["observations"]] == [0.0, 1.0, 2.0]
    row = first["observations"][-1]
    assert row == {"seq": 3, "node": 3, "values": {"level": 2.0, "power": 1}, "sent_at": 999.0,
                   "received_at": 1000.0, "source": "3", "message_id": sent[2]["idempotency_key"],
                   "correlation_id": sent[2]["correlation_id"], "stale": False}


@pytest.mark.parametrize("state", ["running", "paused", "stopped"])
def test_export_never_changes_what_the_apps_receive(store, state):
    messages = [wire(3, envelope(3, {"level": 1.0, "extra": {"a": [1]}})), wire(3, {"level": 2.0}), b"junk",
                wire(3, envelope(4, {"level": 3.0})), wire(4, envelope(4, {"level": float("nan")})),
                wire(30, envelope(30, {"x": 1})), wire(77, envelope(77, {"level": 1}))]
    seen = []
    for target in (controller(), controller(store)):
        target.app_states["Reader"] = state
        deliver(target, *messages)
        seen.append(repr(queues(target)))
    assert seen[0] == seen[1]
    assert [row["seq"] for row in store.read(after=0)["observations"]] == [1, 2]


def test_off_reports_no_error_while_receiving(monkeypatch):
    printed = []
    monkeypatch.setitem(AicController.read_message.__globals__, "vprint", printed.append)
    deliver(controller(), wire(3, envelope(3, {"level": 1.0})))
    assert printed == []


def test_a_failing_store_never_reaches_the_apps():
    class Broken:
        def record(self, *_):
            raise RuntimeError("broken")

    target = controller(Broken())
    deliver(target, wire(3, envelope(3, {"level": 1.0})), wire(3, envelope(3, {"level": 2.0})))
    assert [item["level"] for item in target.message_queue[3]["Reader"]] == [1.0, 2.0]


def test_only_declared_measurements_are_exported_and_copies_are_independent(store):
    target = controller(store)
    deliver(target, wire(3, envelope(3, {"level": [1], "temperature": 20, "private": "x"})))
    target.message_queue[3]["Reader"][0]["level"].append(2)
    store.read()["observations"][0]["values"]["level"].append(3)
    assert store.read()["observations"][0]["values"] == {"level": [1], "temperature": 20}
    assert store.read(app="Reader")["observations"][0]["values"] == {"level": [1]}
    assert store.read(app="Pilot")["observations"][0]["values"] == {"temperature": 20}


def test_an_app_that_reads_everything_exports_everything():
    app = type("Every", (), {"u_name": "Every", "cell_ids": [3], "read_measurements": {3: [ALL]},
                             "control_functions": {}})
    store = ObservationStore([app], 1)
    store.record(3, json.dumps(envelope(3, {"anything": 1})))
    assert store.read(app="Every")["observations"][0]["values"] == {"anything": 1}
    assert store.read()["nodes"]["3"]["apps"] == {"Every": {"measurements": "all", "commands": []}}


def test_nodes_say_which_app_reads_and_controls_them(store):
    nodes = store.read()["nodes"]
    assert sorted(nodes) == ["3", "30", "4"]
    assert nodes["3"]["apps"] == {"Reader": {"measurements": ["level", "power"], "commands": []},
                                  "Pilot": {"measurements": ["temperature"], "commands": ["SET_GAIN"]}}
    assert sorted(store.read(app="Pilot")["nodes"]) == ["3", "30"]
    assert list(store.read(app="Pilot")["nodes"]["3"]["apps"]) == ["Pilot"]
    assert list(store.read(node=4)["nodes"]) == ["4"]


def test_none_ok_and_stale_are_distinct(store, clock):
    assert store.read()["nodes"]["3"]["status"] == "none"
    store.record(3, json.dumps(envelope(3, {"level": 1}, ts=1000.0)))
    assert store.read(max_age=5)["nodes"]["3"]["status"] == "ok"
    clock.now += 5
    assert store.read(max_age=5)["nodes"]["3"]["status"] == "ok"
    clock.now += 1
    answer = store.read(max_age=5)
    assert answer["nodes"]["3"]["status"] == "stale" and answer["observations"][0]["stale"] is True
    assert answer["nodes"]["4"]["status"] == "none"


def test_an_old_sample_does_not_hide_behind_another_apps_newer_one(store, clock):
    store.record(3, json.dumps(envelope(3, {"level": 1}, ts=1000.0)))
    clock.now += 60
    store.record(3, json.dumps(envelope(3, {"temperature": 2}, ts=clock.now)))
    assert store.read(app="Reader")["nodes"]["3"]["status"] == "stale"
    assert store.read(app="Reader")["observations"][0]["values"] == {"level": 1}
    assert store.read(app="Pilot")["nodes"]["3"]["status"] == "ok"


@pytest.mark.parametrize("sent_at", [900.0, 1100.0])
def test_a_sent_time_far_from_the_controller_clock_is_stale_not_repaired(store, sent_at):
    store.record(3, json.dumps(envelope(3, {"level": 1}, ts=sent_at)))
    row = store.read()["observations"][0]
    assert (row["sent_at"], row["received_at"], row["stale"]) == (sent_at, 1000.0, True)


def test_a_message_without_an_envelope_has_no_invented_source_data(store):
    store.record(3, json.dumps({"level": 1}))
    row = store.read()["observations"][0]
    assert [row[key] for key in ("sent_at", "source", "message_id", "correlation_id")] == [None] * 4
    assert row["received_at"] == 1000.0


def test_fields_of_an_unknown_message_format_are_not_trusted(store):
    store.record(3, json.dumps(envelope(3, {"level": 1}, schema="other")))
    row = store.read()["observations"][0]
    assert [row[key] for key in ("sent_at", "source", "message_id", "correlation_id")] == [None] * 4


def test_messages_of_unused_nodes_are_ignored(store):
    store.record(77, json.dumps(envelope(77, {"level": 1})))
    assert store.read()["next"] == 0


@pytest.mark.parametrize("field,value,key", [
    ("ts", "1000", "sent_at"), ("ts", True, "sent_at"), ("ts", float("inf"), "sent_at"), ("ts", 10 ** 400, "sent_at"),
    ("correlation_id", "x" * 257, "correlation_id"), ("idempotency_key", ["x"], "message_id"),
    ("idempotency_key", "", "message_id"), ("correlation_id", "\ud800", "correlation_id")])
def test_unusable_source_fields_become_null(store, field, value, key):
    store.record(3, json.dumps(envelope(3, {"level": 1}, **{field: value})))
    assert store.read()["observations"][0][key] is None


@pytest.mark.parametrize("message,reason", [
    (envelope(4, {"level": 1}), "source_mismatch"), (envelope(3, {"level": float("nan")}), "invalid"),
    (envelope(3, {"level": "\ud800"}), "invalid"),
    (envelope(3, {"level": "x" * MAX_BYTES}), "too_large"), (envelope(3, {"private": 1}), "undeclared"),
    (envelope(3, [1]), "invalid"), ([1], "invalid"), ("text", "invalid")])
def test_refused_messages_are_counted(store, message, reason):
    store.record(3, json.dumps(message))
    answer = store.read()
    assert answer["observations"] == [] and answer["nodes"]["3"]["status"] == "none"
    assert answer["nodes"]["3"]["refused"] == {reason: 1}


def test_retention_is_bounded_per_node_and_reports_gaps(store):
    store.record(4, json.dumps(envelope(4, {"level": 9})))
    for value in range(50):
        store.record(3, json.dumps(envelope(3, {"level": value})))
    answer = store.read(after=1)
    assert [row["seq"] for row in answer["observations"]] == [49, 50, 51]
    assert answer["nodes"]["3"]["gap"] is True and answer["nodes"]["4"]["gap"] is False
    assert store.read(after=48)["nodes"]["3"]["gap"] is False
    assert store.read(after=47)["nodes"]["3"]["gap"] is True
    assert [row["seq"] for row in store.read(after=0, node=4)["observations"]] == [1]
    assert store.read()["nodes"]["3"]["gap"] is False


def test_paging_with_next_reaches_every_retained_sample_once(store):
    for value in range(3):
        store.record(3, json.dumps(envelope(3, {"level": value})))
        store.record(4, json.dumps(envelope(4, {"level": value})))
    seen, after = [], 0
    for _ in range(3):
        page = store.read(after=after, limit=2)
        assert len(page["observations"]) == 2
        seen += [row["seq"] for row in page["observations"]]
        after = page["next"]
    assert seen == [1, 2, 3, 4, 5, 6] and after == 6
    assert store.read(after=after)["observations"] == [] and store.read(after=after)["next"] == 6
    assert store.read()["next"] == 6
    assert [row["seq"] for row in store.read()["observations"]] == [5, 6]


def test_a_page_is_bounded_in_bytes_and_continues(clock):
    app = type("Wide", (), {"u_name": "Wide", "cell_ids": [3], "read_measurements": {3: ["blob"]},
                            "control_functions": {}})
    store = ObservationStore([app], 40, clock=clock)
    for _ in range(40):
        store.record(3, json.dumps(envelope(3, {"blob": "x" * 60_000})))
    first = store.read(after=0, limit=100)
    assert 0 < len(first["observations"]) < 20
    rest = store.read(after=first["next"], limit=100)["observations"]
    assert rest[0]["seq"] == first["next"] + 1


def test_a_restart_is_visible(clock):
    assert ObservationStore([Reader], 1).read()["instance"] != ObservationStore([Reader], 1).read()["instance"]


def test_concurrent_recording_and_reading_stay_consistent(store):
    errors, done = [], threading.Event()

    def read():
        while not done.is_set():
            rows = [row["seq"] for row in store.read(after=0)["observations"]]
            if rows != sorted(set(rows)) or len(rows) > 6:
                errors.append(rows)

    readers = [threading.Thread(target=read) for _ in range(4)]
    for thread in readers:
        thread.start()
    for value in range(3000):
        store.record(3 + value % 2, json.dumps(envelope(3 + value % 2, {"level": value})))
    done.set()
    for thread in readers:
        thread.join(5)
    assert not errors and store.read()["next"] == 3000


@pytest.mark.parametrize("raw,expected", [(None, 0), ("", 0), ("0", 0), ("1", 1), (" 32 ", 32), ("1000", 1000)])
def test_setting(monkeypatch, raw, expected):
    monkeypatch.delenv(SETTING, raising=False)
    if raw is not None:
        monkeypatch.setenv(SETTING, raw)
    assert observations_per_node() == expected


@pytest.mark.parametrize("raw", ["-1", "1001", "yes", "1.5"])
def test_invalid_setting_stops_the_start(monkeypatch, raw):
    monkeypatch.setenv(SETTING, raw)
    with pytest.raises(ValueError, match=SETTING):
        observations_per_node()
    with pytest.raises(ValueError, match=SETTING):
        create_app(controller())


def test_off_by_default_leaves_the_api_unchanged(monkeypatch):
    monkeypatch.delenv(SETTING, raising=False)
    off = create_app(controller())
    assert TestClient(off).get("/observations").status_code == 404
    monkeypatch.setenv(SETTING, "3")
    on = create_app(controller())
    paths = on.openapi()["paths"]
    assert list(paths.pop("/observations")) == ["get"]
    assert paths == off.openapi()["paths"]


def test_startup_creates_the_store_only_when_set(monkeypatch):
    made = []
    for raw in ("0", "2"):
        monkeypatch.setenv(SETTING, raw)
        target = controller()
        target._startup_lock_value, target.command_result_subscriber = threading.Lock(), None
        target._AicController__aic_app_setup = target._AicController__set_topics = lambda: None
        target._start_worker = lambda work, *_: made.append(target.observations)
        target.stop_event.wait = lambda: None
        target._run_controller_only()
    assert made[:2] == [None, None] and made[2] is made[3] and isinstance(made[2], ObservationStore)


def test_route_reads_without_changing_anything(client, store):
    store.record(3, json.dumps(envelope(3, {"level": 1.5}, ts=1000.0)))
    first = client.get("/observations", params={"app": "Reader", "node": 3, "after": 0, "limit": 5, "max_age": 60})
    assert first.status_code == 200 and first.json()["observations"][0]["values"] == {"level": 1.5}
    assert first.json() == client.get("/observations?app=Reader&node=3&after=0&limit=5&max_age=60").json()
    assert first.json()["schema"] == observations.SCHEMA


@pytest.mark.parametrize("query,status", [
    ("app=Nope", 404), ("node=99", 404), ("app=Reader&node=30", 404), ("node=x", 422), ("after=-1", 422),
    ("limit=0", 422), ("limit=101", 422), ("max_age=0", 422), ("max_age=nan", 422), ("max_age=inf", 422)])
def test_route_refuses_bad_or_out_of_scope_reads(client, query, status):
    assert client.get("/observations?" + query).status_code == status


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_route_has_no_write_method(client, method):
    assert getattr(client, method)("/observations").status_code == 405


def test_route_says_when_the_controller_is_not_ready(monkeypatch):
    monkeypatch.setenv(SETTING, "3")
    assert TestClient(create_app(controller())).get("/observations").status_code == 503


def test_recording_is_cheap(store):
    message, began = json.dumps(envelope(3, {"level": 1.0, "power": 2.0})), time.perf_counter()
    for _ in range(2000):
        store.record(3, message)
    assert time.perf_counter() - began < 2


def test_large_latest_requires_narrower_scope(monkeypatch):
    monkeypatch.setenv(SETTING, "2")
    nodes = range(24)
    wide = type("Wide", (), {"u_name": "Wide", "cell_ids": nodes, "control_functions": {},
                             "read_measurements": {n: ["blob"] for n in nodes}})
    store = ObservationStore([wide], 2)
    for n in nodes:
        store.record(n, json.dumps({"blob": "x" * 55000}))
    api = TestClient(create_app(controller(store, (wide,))))
    response = api.get("/observations")
    assert len(response.content) <= observations.PAGE_BYTES
    assert response.status_code == 413
    for n in nodes:
        one = api.get(f"/observations?node={n}")
        assert one.status_code == 200
        assert one.json()["observations"][0]["seq"] == n + 1


def test_page_budget_includes_metadata_and_unicode(monkeypatch):
    monkeypatch.setenv(SETTING, "2")
    store = ObservationStore([Reader], 2, clock=lambda: 100)
    for n in (3, 4):
        store.record(n, json.dumps({"level": "é" * 50}))
    api = TestClient(create_app(controller(store)))
    size = len(api.get("/observations?after=0").content)
    monkeypatch.setattr(observations, "PAGE_BYTES", size)
    assert len(api.get("/observations?after=0").json()["observations"]) == 2
    monkeypatch.setattr(observations, "PAGE_BYTES", size - 1)
    first = api.get("/observations?after=0")
    assert len(first.content) < size and first.json()["next"] == 1
    assert [r["seq"] for r in api.get("/observations?after=1").json()["observations"]] == [2]


def test_even_a_single_oversized_summary_never_returns_a_success(monkeypatch):
    monkeypatch.setenv(SETTING, "2")
    monkeypatch.setattr(observations, "PAGE_BYTES", 128)
    api = TestClient(create_app(controller(ObservationStore([Reader], 2))))
    for path in ("/observations?node=3", "/observations?node=3&after=0"):
        reply = api.get(path)
        assert reply.status_code == 413 and len(reply.content) <= observations.PAGE_BYTES
