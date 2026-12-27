# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""What the dashboard reads, against a scripted controller and pure functions."""

from __future__ import annotations

import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from controller_dashboard import model
from controller_dashboard.upstream import ControllerReader, ReadError

PACKAGE = ROOT / "controller_dashboard"


class ScriptedController:
    """Serves whatever a test puts in ``replies`` and records every request."""

    def __init__(self):
        self.replies, self.seen = {}, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                outer.seen.append((self.command, self.path))
                reply = outer.replies.get(self.path, (404, '{"detail":"Not Found"}'))
                if callable(reply):
                    return reply(self)
                status, body, *headers = reply
                body = body if isinstance(body, bytes) else (
                    body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = answer

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.server.server_port
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def controller():
    server = ScriptedController()
    yield server
    server.close()


def failure(call, *args):
    with pytest.raises(ReadError) as caught:
        call(*args)
    return caught.value


# Requests

def test_only_fixed_get_paths_are_requested(controller):
    reader = ControllerReader(controller.url)
    for call, args in ((reader.apps, ()), (reader.metrics, ()), (reader.info, ("A b/c?d#é",)),
                       (reader.measurements, ("A",)), (reader.commands, ("A",))):
        assert failure(call, *args).kind == "missing"
    assert controller.seen == [
        ("GET", "/apps"), ("GET", "/metrics"), ("GET", "/apps/A%20b%2Fc%3Fd%23%C3%A9/info"),
        ("GET", "/apps/A/measurements"), ("GET", "/apps/A/commands?limit=50")]


@pytest.mark.parametrize("name", ["", ".", "..", "a/../b", "../state", "\ud800"])
def test_names_that_could_change_the_path_are_never_requested(controller, name):
    assert failure(ControllerReader(controller.url).info, name).kind == "invalid"
    assert controller.seen == []


@pytest.mark.parametrize("status,kind", [
    (401, "refused"), (403, "refused"), (404, "missing"), (405, "missing"),
    (422, "http"), (500, "http"), (503, "http"), (302, "http"), (204, "http")])
def test_status_codes(controller, status, kind):
    controller.replies["/apps"] = (status, "" if status == 204 else "Internal Server Error",
                                   ("Location", "/metrics"))
    error = failure(ControllerReader(controller.url).apps)
    assert error.kind == kind and str(status) in str(error)
    assert controller.seen == [("GET", "/apps")], "redirects are not followed"


@pytest.mark.parametrize("body", [
    "", "<html>", '{"apps":', b"\xff\xfe", "[" * 100000, '{"a":' * 100000, "1" * 10000])
def test_bodies_that_are_not_json(controller, body):
    controller.replies["/apps"] = (200, body)
    assert failure(ControllerReader(controller.url).apps).kind == "invalid"


def test_response_size_is_capped(controller):
    controller.replies["/apps"] = (200, json.dumps("x" * 2000))
    assert failure(ControllerReader(controller.url, max_bytes=1000).apps).kind == "invalid"


def test_numbers_that_json_cannot_carry_become_text(controller):
    controller.replies["/apps"] = (200, '{"a": NaN, "b": -Infinity, "c": 1e999, "d": 1.5}')
    body = ControllerReader(controller.url).apps()
    assert body == {"a": "NaN", "b": "-Infinity", "c": "1e999", "d": 1.5}


def test_refused_dropped_and_truncated_connections(controller):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    assert failure(ControllerReader("http://127.0.0.1:%d" % closed).apps).kind == "unreachable"
    controller.replies["/apps"] = lambda handler: handler.connection.shutdown(socket.SHUT_RDWR)
    assert failure(ControllerReader(controller.url).apps).kind == "unreachable"

    def short(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", "100")
        handler.end_headers()
        handler.wfile.write(b'{"apps":[]}')

    controller.replies["/apps"] = short
    assert failure(ControllerReader(controller.url).apps).kind == "unreachable"


@pytest.mark.parametrize("drip", [False, True])
def test_a_slow_controller_times_out(controller, drip):
    done = threading.Event()

    def slow(handler):
        if drip:
            handler.send_response(200)
            handler.end_headers()
        while not done.wait(0.05):
            if drip:
                try:
                    handler.wfile.write(b" ")
                    handler.wfile.flush()
                except OSError:
                    return

    controller.replies["/apps"] = slow
    started = time.monotonic()
    try:
        assert failure(ControllerReader(controller.url, timeout=0.3).apps).kind == "unreachable"
        assert time.monotonic() - started < 2
    finally:
        done.set()


def test_environment_proxies_are_ignored(controller, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    controller.replies["/apps"] = (200, {"apps": []})
    assert ControllerReader(controller.url).apps() == {"apps": []}


@pytest.mark.parametrize("url", [
    "127.0.0.1:8000", "ftp://host", "file:///etc/passwd", "http://", "http://user:pw@host",
    "http://host?x=1", "http://host#x", "http://host:notaport", "http://ho st", "http://host/a\r\nb"])
def test_unusable_controller_addresses(url):
    with pytest.raises(ValueError):
        ControllerReader(url)


def test_a_path_prefix_is_kept(controller):
    controller.replies["/lab/apps"] = (200, {"apps": []})
    assert ControllerReader(controller.url + "/lab/").apps() == {"apps": []}


# Response bodies

def test_apps_with_missing_extra_and_malformed_fields():
    apps, skipped = model.parse_apps({"total": 9, "apps": [
        {"name": "Full", "state": "running", "cell_ids": [3, 8], "node_id": None, "later": 1},
        {"name": "Bare"}, {"name": "Odd", "state": 7, "cell_ids": "3"},
        {"name": "Mixed", "state": "resting", "cell_ids": [3, 3, "x", None, True, {}]},
        {"name": "Full", "state": "stopped"}, {"name": ""}, {"name": ".."}, {"state": "running"}, None]})
    assert apps == [
        {"name": "Full", "state": "running", "nodes": ["3", "8"]},
        {"name": "Bare", "state": "unknown", "nodes": []},
        {"name": "Odd", "state": "unknown", "nodes": []},
        {"name": "Mixed", "state": "resting", "nodes": ["3", "x"]}]
    assert skipped == 5


@pytest.mark.parametrize("body", [None, [], "x", {}, {"apps": None}, {"apps": {}}])
def test_apps_body_of_the_wrong_shape(body):
    with pytest.raises(ReadError):
        model.parse_apps(body)


def test_app_count_is_capped():
    apps, skipped = model.parse_apps({"apps": [{"name": "A%d" % i} for i in range(model.MAX_APPS + 7)]})
    assert (len(apps), skipped) == (model.MAX_APPS, 7)


def test_info_from_current_and_older_controllers():
    body = {"app_name": "A", "aic_app_id": 1, "cell_ids": [3], "control_loop_update_time": 2,
            "read_measurements": {"3": ["level"]}, "control_functions": {"3": ["SET"]},
            "command_acknowledgments": True}
    current = model.parse_info(body, "A")
    assert current == {"interval": 2, "nodes": ["3"], "reads": {"3": ["level"]},
                       "commands": {"3": ["SET"]}, "acknowledgments": True}
    del body["command_acknowledgments"]
    assert model.parse_info(body, "A")["acknowledgments"] is None, "July controllers do not say"
    assert model.parse_info({}, "A") == {
        "interval": None, "nodes": None, "reads": {}, "commands": {}, "acknowledgments": None}
    odd = {"control_loop_update_time": True, "read_measurements": ["x"], "control_functions": {"3": "SET"}}
    assert model.parse_info(odd, "A") == model.parse_info({"control_functions": {"3": []}}, "A")


@pytest.mark.parametrize("parse,body", [
    (model.parse_info, {"app_name": "Other"}),
    (model.parse_measurements, {"app": "Other", "measurements": {"3": {"level": 1}}})])
def test_an_answer_about_another_app_is_rejected(parse, body):
    with pytest.raises(ReadError):
        parse(body, "A")


@pytest.mark.parametrize("parse", [model.parse_info, model.parse_measurements, model.parse_receipts])
@pytest.mark.parametrize("body", [None, [], "x", 3])
def test_app_bodies_of_the_wrong_shape(parse, body):
    with pytest.raises(ReadError):
        parse(body, "A")


def test_measurements():
    got = model.parse_measurements({"app": "A", "measurements": {"3": {"level": 1}, "4": None, "5": [1]}}, "A")
    assert got["3"]["values"] == [["level", "1"]] and got["4"] is None
    assert got["5"] == {"malformed": True}
    for bad in ({}, {"measurements": None}, {"measurements": []}):
        with pytest.raises(ReadError):
            model.parse_measurements(bad, "A")


def test_sample_preview_is_capped_and_hides_credentials():
    sample = {"n%d" % i: i for i in range(model.MAX_VALUES + 3)}
    got = model.parse_measurements({"measurements": {"3": sample}}, "A")["3"]
    assert (len(got["values"]), got["more"]) == (model.MAX_VALUES, 3)
    got = model.parse_measurements({"measurements": {"3": {
        "api_key": "s3cret", "nested": {"Password": "s3cret", "ok": 1}, "long": "x" * 1000,
        "flag": True, "none": None}}}, "A")["3"]
    assert "s3cret" not in json.dumps(got)
    values = dict(got["values"])
    assert values["nested"] == '{"Password": "[hidden]", "ok": 1}'
    assert len(values["long"]) == model.MAX_TEXT + 1 and values["long"].endswith("…")
    assert (values["flag"], values["none"]) == ("true", "null")


def test_change_detection_covers_values_that_are_not_shown():
    def fingerprint(last):
        sample = {"n%d" % i: 0 for i in range(20)}
        sample["n19"] = last
        return model.parse_measurements({"measurements": {"3": sample}}, "A")["3"]["fingerprint"]
    assert fingerprint(1) == fingerprint(1) != fingerprint(2)


def receipt(**changes):
    return {"receipt_id": "r1", "correlation_id": "r1", "app_name": "A", "node_id": 8,
            "command_name": "SET", "status": "acknowledged", "delivery_mode": "acknowledged",
            "reason": None, "details": {"applied": 3}, "created_at": 10.0, "updated_at": 11.0,
            "deadline": 15.0, **changes}


def test_receipts_keep_scope_and_survive_bad_records():
    rows, skipped = model.parse_receipts({"receipts": [
        receipt(), receipt(receipt_id="r2", app_name="Other"), None, {},
        receipt(receipt_id="r3", status="later_state", reason="why", details={"token": "s3cret"},
                created_at="x", updated_at=float("inf"))]}, "A")
    assert [row["id"] for row in rows] == ["r1", "r3"] and skipped == 3
    assert rows[0] == {"id": "r1", "node": "8", "command": "SET", "status": "acknowledged",
                       "reason": "", "details": '{"applied": 3}', "created": 10.0, "updated": 11.0}
    assert (rows[1]["status"], rows[1]["reason"], rows[1]["created"], rows[1]["updated"]) == (
        "later_state", "why", None, None)
    assert "s3cret" not in rows[1]["details"]
    many = {"receipts": [receipt(receipt_id=str(i)) for i in range(model.MAX_RECEIPTS + 5)]}
    assert len(model.parse_receipts(many, "A")[0]) == model.MAX_RECEIPTS
    with pytest.raises(ReadError):
        model.parse_receipts({}, "A")


def series(name, value, **labels):
    return {"type": "counter", "name": name, "labels": labels, "value": value}


def test_metrics():
    got = model.parse_metrics({"dropped_series": 0, "series": [
        series("aic_operations_total", 5, app="A", operation="process", status="success"),
        series("aic_operations_total", 1, app="A", operation="process", status="failure"),
        series("aic_operations_total", 9, app="A", operation="load", status="success"),
        series("aic_operations_total", 9, plugin="P", operation="process", status="success"),
        series("aic_app_failures_total", 1, app="A", callback="ValueError"),
        series("aic_app_failures_total", "x", app="B"), None, {"name": "aic_app_failures_total"},
        {"name": "timing", "value": {"count": 1}, "labels": {}}]})
    assert got == {"cycles": {"A": 6}, "failures": {"A": 1}, "complete": True}
    assert model.parse_metrics({"series": [], "dropped_series": 2})["complete"] is False
    assert model.parse_metrics({"series": []})["complete"] is False, "not stated"
    with pytest.raises(ReadError):
        model.parse_metrics({"series": None})


def test_extreme_numbers_do_not_break_parsing():
    huge = 10 ** 400
    assert model.parse_info({"control_loop_update_time": huge}, "A")["interval"] is None
    assert model.parse_metrics({"series": [series("aic_app_failures_total", huge, app="A")]})["failures"] == {}
    assert model.parse_measurements({"measurements": {"3": {"n": huge}}}, "A")["3"]["values"][0][1].endswith("…")


# Package boundaries

def test_package_uses_the_standard_library_only_and_stays_unwired():
    allowed = set(sys.stdlib_module_names) | {"controller_dashboard"}
    for path in PACKAGE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                assert {alias.name.split(".")[0] for alias in node.names} <= allowed, path
            elif isinstance(node, ast.ImportFrom) and not node.level:
                assert node.module.split(".")[0] in allowed, path
    for folder in ("controller_components", "fastapi_client", "control_applications",
                   "plugins", "network_nodes", "agentic_orchestrator"):
        for path in (ROOT / folder).rglob("*.py"):
            assert "controller_dashboard" not in path.read_text(encoding="utf-8"), path
    for path in ROOT.glob("docker-compose*.yml"):
        assert "controller_dashboard" not in path.read_text(encoding="utf-8"), path


def test_page_uses_no_external_resources_or_html_injection():
    text = "".join(p.read_text(encoding="utf-8") for p in sorted((PACKAGE / "static").iterdir()))
    for word in ("http://", "https://", "innerHTML", "outerHTML", "insertAdjacentHTML",
                 "document.write", "eval(", "method:", "<form", " style=", " onclick="):
        assert word not in text, word
