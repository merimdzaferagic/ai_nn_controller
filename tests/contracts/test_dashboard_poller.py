# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Schedule, history and wording inputs of the dashboard, with a scripted reader and clock."""

from __future__ import annotations

from pathlib import Path
import sys
import threading
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from controller_dashboard.poller import Poller
from controller_dashboard.upstream import ReadError


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Reader:
    source = "http://controller"

    def __init__(self):
        self.states = {"A": "running", "B": "running"}
        self.samples = {"A": {"3": None, "8": None}, "B": {"3": None}}
        self.cycles, self.failures, self.dropped = {"A": 1, "B": 1}, {}, 0
        self.receipts = {"A": [], "B": []}
        self.errors, self.calls = {}, []

    def _call(self, kind, app=None):
        self.calls.append((kind, app) if app else kind)
        error = self.errors.get((kind, app)) or self.errors.get(kind)
        if error:
            raise error

    def apps(self):
        self._call("apps")
        return {"apps": [{"name": name, "state": state, "cell_ids": [int(n) for n in self.samples[name]]}
                         for name, state in self.states.items()]}

    def metrics(self):
        self._call("metrics")
        rows = [{"name": "aic_operations_total", "value": value,
                 "labels": {"app": app, "operation": "process"}} for app, value in self.cycles.items()]
        rows += [{"name": "aic_app_failures_total", "value": value, "labels": {"app": app}}
                 for app, value in self.failures.items()]
        return {"series": rows, "dropped_series": self.dropped}

    def info(self, app):
        self._call("info", app)
        return {"app_name": app, "control_loop_update_time": 2}

    def measurements(self, app):
        self._call("measurements", app)
        return {"app": app, "measurements": self.samples[app]}

    def commands(self, app):
        self._call("commands", app)
        return {"receipts": self.receipts[app]}


@pytest.fixture
def rig():
    clock, reader = Clock(), Reader()
    poller = Poller(reader, clock=clock, wall=clock, pace=0, jitter=lambda: 1.0)

    def step(seconds=5):
        clock.now += seconds
        poller.check()
        return poller.snapshot("A")

    return reader, poller, clock, step


def sample(snapshot, node="3"):
    return next(row for row in snapshot["detail"]["samples"] if row["node"] == node)


def row(snapshot, name="A"):
    return next(app for app in snapshot["apps"] if app["name"] == name)


def lost(message="timed out"):
    return ReadError("unreachable", message)


# One node, from a buffered sample to an ordinary empty poll to a paused app

def test_buffered_sample_life_cycle(rig):
    reader, _, clock, step = rig
    reader.samples["A"]["3"] = {"level": 1}
    got = sample(step())
    assert (got["kind"], got["since"]) == ("first", clock.now)
    reader.samples["A"]["3"] = {"level": 2}
    got = sample(step())
    assert (got["kind"], got["since"], got["values"]) == ("changed", clock.now, [["level", "2"]])
    changed_at = clock.now
    got = sample(step())
    assert (got["kind"], got["since"]) == ("same", changed_at)
    last_seen = clock.now
    reader.samples["A"]["3"] = None
    got = sample(step())
    assert (got["kind"], got["last_seen"], got.get("values")) == ("empty", last_seen, None)
    reader.samples["A"]["3"] = {"level": 2}
    got = sample(step())
    assert (got["kind"], got["since"]) == ("changed", clock.now), "it was gone at the last poll"
    reader.states["A"] = "paused"
    assert sample(step())["kind"] == "held"
    reader.samples["A"]["3"] = None
    assert sample(step())["kind"] == "empty"


def test_a_node_without_samples_is_only_reported_as_unseen(rig):
    snapshot = rig[3]()
    assert sample(snapshot) == {"node": "3", "kind": "empty", "last_seen": None}
    text = str(snapshot).lower()
    assert "offline" not in text and "online" not in text
    assert all(node["registration"] is None for node in snapshot["nodes"])


def test_a_failed_read_does_not_erase_history_or_count_as_empty(rig):
    reader, _, clock, step = rig
    reader.samples["A"]["3"] = {"level": 1}
    step()
    seen = clock.now
    reader.errors["measurements", "A"] = ReadError("http", "HTTP 500")
    snapshot = step()
    assert sample(snapshot) == {"node": "3", "kind": "error", "error": "HTTP 500", "last_seen": seen}
    assert snapshot["connection"]["state"] == "connected"
    assert snapshot["missing"] == [{"app": "A", "part": "samples", "error": "HTTP 500"}]
    reader.errors.clear()
    snapshot = step()
    assert (sample(snapshot)["kind"], sample(snapshot)["since"]) == ("same", seen)
    assert snapshot["missing"] == []


def test_a_configured_node_absent_from_the_answer_is_not_empty(rig):
    reader, _, _, step = rig
    original = reader.measurements
    reader.measurements = lambda app: {"app": app, "measurements": {"3": None}}
    assert sample(step(), "8")["kind"] == "absent"
    reader.measurements = lambda app: {"app": app, "measurements": {"3": None, "8": 4}}
    assert sample(step(), "8")["kind"] == "error"
    reader.measurements = original
    assert sample(step(), "8")["kind"] == "empty"


def test_the_same_node_is_kept_apart_per_app(rig):
    reader, poller, _, step = rig
    reader.samples["A"]["3"] = {"level": 1}
    reader.receipts["A"] = [dict(receipt_id="r", app_name="A", node_id=3, command_name="SET",
                                 status="acknowledged", created_at=1, updated_at=2)]
    snapshot = step()
    node = next(n for n in snapshot["nodes"] if n["node"] == "3")
    assert [(a["app"], a["kind"]) for a in node["apps"]] == [("A", "first"), ("B", "empty")]
    assert node["last_reply"] == {"at": 2, "app": "A", "command": "SET", "status": "acknowledged"}
    other = poller.snapshot("B")["detail"]
    assert (other["name"], other["receipts"]) == ("B", [])
    assert "level" not in str(other)


def test_only_replies_count_as_node_evidence(rig):
    reader, _, _, step = rig
    reader.receipts["A"] = [dict(receipt_id=str(i), app_name="A", node_id=3, command_name="SET",
                                 status=status, created_at=i, updated_at=i)
                            for i, status in enumerate(("sent", "pending", "timed_out", "later"))]
    assert next(n for n in step()["nodes"] if n["node"] == "3")["last_reply"] is None


def test_one_absurdly_nested_sample_does_not_stop_the_round(rig):
    reader, _, _, step = rig
    value = 1
    for _ in range(3000):
        value = [value]
    reader.samples["A"]["3"] = {"level": value}
    snapshot = step()
    assert snapshot["connection"]["state"] == "connected"
    assert [item["part"] for item in snapshot["missing"]] == ["samples"]
    assert ("measurements", "B") in reader.calls


def test_a_node_used_by_many_apps_is_capped(rig):
    reader, _, _, step = rig
    names = ["App%d" % i for i in range(60)]
    reader.states, reader.cycles = dict.fromkeys(names, "running"), {}
    reader.samples, reader.receipts = {n: {"3": None} for n in names}, {n: [] for n in names}
    node, = step()["nodes"]
    assert (len(node["apps"]), node["apps_total"]) == (50, 60)


# Loop activity, failures and restarts

def test_loop_activity_and_failures(rig):
    reader, _, _, step = rig
    assert row(step())["loop"] is None, "one reading gives no change"
    reader.cycles["A"] = 4
    assert row(step())["loop"] == {"count": 3, "seconds": 5}
    assert row(step(10))["loop"] == {"count": 0, "seconds": 10}
    assert row(step())["failures"] == 0
    reader.failures["A"], reader.states["A"] = 1, "stopped"
    assert row(step())["failures"] == 1


def test_missing_counters_are_unknown_when_metrics_are_incomplete(rig):
    reader, _, _, step = rig
    reader.cycles.pop("A")
    reader.dropped = 3
    step()
    assert (row(step())["loop"], row(step())["failures"]) == (None, None)
    reader.dropped = 0
    step()
    assert (row(step())["loop"], row(step())["failures"]) == ({"count": 0, "seconds": 5}, 0)


@pytest.mark.parametrize("cycles", [{"A": 1, "B": 9}, {"B": 9}])
def test_a_controller_restart_clears_history(rig, cycles):
    reader, _, clock, step = rig
    reader.cycles = {"A": 5, "B": 5}
    reader.samples["A"]["3"] = {"level": 1}
    step()
    reader.samples["A"]["3"] = None
    assert sample(step())["last_seen"]
    reader.cycles = cycles
    snapshot = step()
    assert sample(snapshot)["last_seen"] is None
    assert snapshot["restarted_at"] == clock.now
    assert row(snapshot)["loop"] is None


def test_metrics_failure_keeps_everything_else(rig):
    reader, _, _, step = rig
    step()
    reader.errors["metrics"] = ReadError("http", "HTTP 500")
    snapshot = step()
    assert (row(snapshot)["loop"], row(snapshot)["failures"]) == (None, None)
    assert snapshot["missing"] == [{"app": None, "part": "metrics", "error": "HTTP 500"}]


def test_an_older_controller_without_metrics_and_commands(rig):
    reader, _, _, step = rig
    reader.errors["metrics"] = reader.errors["commands"] = ReadError("missing", "HTTP 404")
    snapshot = step()
    assert snapshot["missing"] == []
    assert sorted(snapshot["unsupported"]) == ["commands", "metrics"]
    assert snapshot["detail"]["receipts"] is None
    reader.calls.clear()
    step()
    assert "metrics" not in reader.calls and ("commands", "A") not in reader.calls
    reader.errors.clear()
    step(60)
    assert step()["unsupported"] == []


# Connection states

def test_first_load_and_idle_are_not_connected(rig):
    assert rig[1].snapshot()["connection"]["state"] == "connecting"
    assert rig[1].snapshot()["apps"] == []


def test_unreachable_keeps_old_data_and_backs_off(rig):
    reader, poller, clock, step = rig
    reader.samples["A"]["3"] = {"level": 1}
    step()
    updated = clock.now
    reader.errors["apps"] = lost()
    waits = []
    for _ in range(6):
        snapshot = step()
        waits.append(snapshot["connection"]["retry_in"])
    assert waits == [5, 10, 20, 40, 60, 60]
    assert snapshot["connection"]["state"] == "disconnected"
    assert (snapshot["connection"]["since"], snapshot["updated_at"]) == (updated + 5, updated)
    assert sample(snapshot)["values"]
    reader.errors.clear()
    assert step()["connection"]["state"] == "connected"
    assert poller.snapshot()["connection"]["retry_in"] == 5


@pytest.mark.parametrize("error", [ReadError("http", "HTTP 500"), ReadError("invalid", "not JSON"),
                                   ReadError("missing", "HTTP 404")])
def test_an_answer_that_is_not_a_controller(rig, error):
    rig[0].errors["apps"] = error
    connection = rig[3]()["connection"]
    assert (connection["state"], connection["detail"]) == ("failing", str(error))


def test_repeated_timeouts_end_the_round_as_disconnected(rig):
    reader, _, _, step = rig
    reader.errors["measurements"] = lost()
    assert step()["connection"]["state"] == "disconnected"
    assert ("info", "B") not in reader.calls


@pytest.mark.parametrize("part", ["apps", "metrics", ("measurements", "B")])
def test_refused_access_clears_data_and_stops(rig, part):
    reader, _, _, step = rig
    step()
    reader.errors[part] = ReadError("refused", "HTTP 403")
    snapshot = step()
    assert snapshot["connection"]["state"] == "refused"
    assert (snapshot["apps"], snapshot["nodes"], snapshot["detail"]) == ([], [], None)
    assert snapshot["connection"]["retry_in"] is None


def test_apps_that_are_not_ready_are_not_asked_for_data(rig):
    reader, _, _, step = rig
    reader.states = dict.fromkeys("AB", "not_initialized")
    snapshot = step()
    assert sample(snapshot)["kind"] == "not_ready"
    assert not [call for call in reader.calls if call[0] in ("measurements", "commands")]
    assert snapshot["missing"] == []


def test_apps_come_and_go(rig):
    reader, poller, _, step = rig
    reader.samples["A"]["3"] = {"level": 1}
    step()
    del reader.states["A"]
    snapshot = step()
    assert ([a["name"] for a in snapshot["apps"]], snapshot["detail"]) == (["B"], None)
    reader.states["A"] = "running"
    assert sample(step())["kind"] == "first"
    reader.states.clear()
    snapshot = step()
    assert (snapshot["connection"]["state"], snapshot["apps"]) == ("connected", [])
    assert poller.snapshot("never existed")["detail"] is None


def test_unexpected_errors_do_not_look_like_success(rig):
    rig[3]()
    rig[0].errors["apps"] = RuntimeError("private text")
    snapshot = rig[3]()
    assert snapshot["connection"]["state"] == "failing"
    assert "private text" not in str(snapshot)


# Schedule

def test_request_schedule(rig):
    reader, poller, _, step = rig
    step()
    assert reader.calls == ["apps", "metrics", ("measurements", "A"), ("commands", "A"), ("info", "A"),
                            ("measurements", "B"), ("commands", "B"), ("info", "B")]
    reader.calls.clear()
    step()     # A is open since the first snapshot
    assert reader.calls == ["apps", "metrics", ("measurements", "A"), ("commands", "A"), ("measurements", "B")]
    reader.calls.clear()
    step(10)
    assert ("commands", "B") in reader.calls and ("info", "B") not in reader.calls
    reader.calls.clear()
    step(45)
    assert ("info", "B") in reader.calls


def wait_for(condition, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


def rounds(reader):
    return reader.calls.count("apps")


def test_checks_run_only_while_someone_is_looking():
    reader = Reader()
    poller = Poller(reader, interval=0.05, idle_after=0.3, pace=0)
    poller.start()
    try:
        time.sleep(0.15)
        assert reader.calls == [], "starting the program sends nothing"
        poller.snapshot()
        assert wait_for(lambda: rounds(reader) >= 3)
        assert wait_for(lambda: poller._state == "idle")
        count = rounds(reader)
        time.sleep(0.2)
        assert rounds(reader) == count
        assert poller.snapshot()["connection"]["state"] == "idle", "old data is not shown as current"
        assert wait_for(lambda: rounds(reader) > count)
    finally:
        poller.stop()
    count = rounds(reader)
    time.sleep(0.15)
    assert rounds(reader) == count


def test_manual_refresh_is_limited_and_restarts_after_refusal():
    reader = Reader()
    reader.errors["apps"] = ReadError("refused", "HTTP 401")
    poller = Poller(reader, interval=0.05, pace=0, refresh_gap=0.3)
    poller.start()
    try:
        poller.snapshot()
        assert wait_for(lambda: rounds(reader) == 1)
        for _ in range(20):
            poller.refresh()
            poller.snapshot()
        time.sleep(0.15)
        assert rounds(reader) == 1
        time.sleep(0.2)
        poller.refresh()
        assert wait_for(lambda: rounds(reader) == 2)
    finally:
        poller.stop()


def test_many_viewers_share_one_round():
    reader, gate = Reader(), threading.Event()
    original = reader.apps

    def slow():
        answer = original()
        gate.wait(5)
        return answer

    reader.apps = slow
    poller = Poller(reader, pace=0)
    poller.start()
    try:
        for _ in range(20):
            poller.snapshot()
            poller.refresh()
        assert wait_for(lambda: rounds(reader) == 1)
        started = time.monotonic()
        poller.snapshot()
        assert time.monotonic() - started < 0.5, "a slow controller does not block the page"
        gate.set()
        assert wait_for(lambda: poller.snapshot()["connection"]["state"] == "connected")
        time.sleep(0.1)
        assert rounds(reader) == 1
    finally:
        gate.set()
        poller.stop()


def test_requests_are_paced():
    clock, slept = Clock(), []
    poller = Poller(Reader(), clock=clock, wall=clock, pace=0.125)
    poller._sleep = lambda seconds: slept.append(seconds)
    poller.check()
    assert slept == [0.125] * 7
