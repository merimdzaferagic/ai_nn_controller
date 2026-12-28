"""One approved action, at most once, through a normal app. DUMMY nodes only, one with acknowledgements and one without.

The controller, its REST interface, the app, the guard and the reviewer are the real ones. Only ZeroMQ is replaced.
"""

import asyncio
import importlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

pytest.importorskip("zmq")
pytest.importorskip("fastapi")
uvicorn = pytest.importorskip("uvicorn")

from agentic_orchestrator.assurance import shadow_review
from agentic_orchestrator.guarded import guard as guarded
from agentic_orchestrator.guarded.guard import Config, Controller, Guard, Ledger, digest
from agentic_orchestrator.guarded.prepare import APP, prepare
from agentic_orchestrator.runtime.actions import ActionDesk
from agentic_orchestrator.runtime.coordinator import configure
from agentic_orchestrator.runtime.decisions import DecisionDesk
from ai_nn_controller import registry
from ai_nn_controller.AicController import AicController
from ai_nn_controller.arbitration import CommandArbitrator
from ai_nn_controller.command_receipts import CommandReceiptStore
from ai_nn_controller.managers.AicManager import AicManager
from ai_nn_controller.mcp.tool_generator import MCPToolGenerator
from ai_nn_controller.mcp.tool_registry import MCPToolRegistry
from ai_nn_controller.observations import SETTING, ObservationStore
from ai_nn_controller.safety import SafetyPolicyEngine
from ai_nn_controller.server import create_app
from controlled_entity.NodeRunner import NodeRunner
from test_chat_completions import later
from test_coordinator import GoalBook, document, eventually, inspect
from test_decision_records import Local, rule, rules
from test_operator_intake import client, launch
from test_reasoning import Case, Mock
from test_review_planner import ONE

# The package exports the decorator under the same name as its module.
agent_controlled = importlib.import_module("ai_nn_controller.decorators.agent_controlled")
ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "control_applications/guarded_action_example"
GUARD = ROOT / "agentic_orchestrator/guarded"
TOKEN = "t" * 40
OTHER = "o" * 40


# The guard alone, with a controller, Orchestrator and reviewer that a test can change

class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class World:
    """A controller with one node. It notes each call, and its answers can be changed."""

    def __init__(self, clock):
        self.clock, self.calls, self.rows, self.instance = clock, [], [], "i"
        self.reply, self.effect, self.status, self.found = None, True, "acknowledged", True
        self.level, self.error, self.stale, self.checks = 0, None, False, True
        self.measure()

    def measure(self, node=92, **values):
        self.rows.append({"seq": len(self.rows) + 1, "node": node, "values": values or {"level": self.level},
                          "sent_at": self.clock.now, "received_at": self.clock.now, "source": str(node),
                          "message_id": f"m{len(self.rows) + 1}", "correlation_id": None, "stale": self.stale})

    def observations(self, app, node, after=0):
        assert (app, node) == ("App", 92)
        if self.error == "read":
            raise OSError
        self.clock.now += 1
        if after:
            self.measure()
        rows = [r for r in self.rows if r["seq"] > after]
        return {"instance": self.instance, "now": self.clock.now, "next": len(self.rows), "rows": rows}

    def operation(self, app, tool, parameters):
        return (app, tool) == ("App", "App_op") and self.checks

    def receipt(self, app, command):
        if not self.found:
            raise ValueError
        return {"receipt_id": command, "status": self.status, "reason": None, "updated_at": self.clock.now}

    def submit(self, tool, arguments):
        self.calls.append((tool, arguments))
        if self.effect:
            self.level = arguments["level"]
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply if self.reply is not None else {"success": True, "result": {"result": {"status": "queued", "command": "c1"}}}


def settings(**changes):
    return {**{
        "version": 1, "environment": {"type": "synthetic", "id": "lab"}, "controller": "http://controller:8000",
        "orchestrator": "/run/o.sock", "assurance": "/run/a.sock", "window": 0.3,
        "approvers": [{"name": "bob", "token_sha256": guarded.hashlib.sha256(TOKEN.encode()).hexdigest(), "actions": ["set"]},
                      {"name": "eve", "token_sha256": guarded.hashlib.sha256(OTHER.encode()).hexdigest(), "actions": []}],
        "actions": [action()]}, **changes}


def action(**changes):
    return {"name": "set", "app": "App", "operation": "op", "node": 92, "resource": "node:92",
            "parameters": {"level": {"low": 0, "high": 10}, "mode": {"choices": ["slow", "fast"]}},
            "readings": {"level": {"field": "level", "unit": "points"}}, **changes}


EXPECT = {"metric": "level", "unit": "points", "low": 4.5, "high": 5.5}


def request(sign=True, **changes):
    found = {"schema": "action-request/1", "goal": "g", "revision": 2, "decision": "d" * 64, "evidence": [["s1", "e" * 64]],
             "environment_type": "synthetic", "environment_id": "lab", "resource": "node:92", "action": "set",
             "parameters": {"level": 5, "mode": "slow"}, "expect": [EXPECT], "created_at": 1000, "expires_at": 1200, **changes}
    return {**found, "id": digest(found) if sign else request()["id"]}


class Lab:
    def __init__(self, tmp, doc=None):
        self.tmp, self.clock, self.log = tmp, Clock(), []
        self.world, self.doc = World(self.clock), doc or settings()
        self.open, self.verdict, self.facts, self.asked = {}, {}, {}, []
        if not list(tmp.iterdir()):
            Ledger.create(tmp)
        self.start()

    def start(self):
        self.guard = Guard(Config(self.doc), Ledger(self.tmp), self.world, clock=self.clock, log=self.log.append,
                           poll=0.01, asking=self.ask)

    def restart(self):
        self.guard.close()
        self.guard._ledger.close()
        self.start()

    def ask(self, path, question):
        self.asked.append(question)
        if path == "/run/o.sock":
            if question["id"] not in self.open:
                raise OSError
            found = self.open[question["id"]]
            candidate = {"id": f"n{len(self.asked)}", **{k: found[k] for k in (
                "goal", "revision", "environment_type", "environment_id", "resource")}, "valid_until": self.clock.now + 30}
            return {"schema": "action-facts/1", "request": found, "candidate": candidate, "facts": {}, **self.facts}
        if self.verdict is None:
            raise OSError
        return {"schema": "assurance-verdict/1", "candidate": question["candidate"]["id"], "verdict": "admit", **self.verdict}

    def send(self, asked, token=TOKEN):
        reply, _ = self.guard.handle(json.dumps({"version": 1, "token": token, "request": asked}))
        return reply

    def approve(self, found=None, until=1100, **options):
        found = found or request()
        self.open[found["id"]] = found
        target = self.guard._config.target("set", "bob")
        return self.send({"action": "approve", "target": target, "request": found,
                          "expires_at": until}, **options)

    def act(self, name, key=None, **options):
        return self.send({"action": name, "id": key or request()["id"]}, **options)

    def run(self, key=None):
        reply = self.act("run", key)
        return self.end(key) if reply["ok"] else reply["error"]

    def end(self, key=None):
        return eventually(lambda: (lambda e: e["outcome"] and e)(self.act("show", key)))


def elsewhere(call, *args):
    """Make this call from another thread, as another client would."""
    found = []
    thread = threading.Thread(target=lambda: found.append(call(*args)), daemon=True)
    thread.start()
    thread.join(2)
    assert found, "no answer"
    return found[0]


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def test_an_approved_action_runs_once_and_a_later_reading_decides(lab):
    assert lab.approve()["state"] == "approved" and not lab.world.calls
    done = lab.run()
    key = request()["id"]
    assert lab.world.calls == [("App_op", {"level": 5, "mode": "slow", "node_id": 92, "action": key, "expires_at": 1100})]
    assert (done["state"], done["delivery"], done["command"], done["outcome"], done["by"]) == (
        "submitted", "queued", "c1", "satisfied", "bob")
    assert done["receipt"]["status"] == "acknowledged"
    reading, = done["readings"]
    assert reading["value"] == 5 and reading["sent_at"] > done["submitted_at"] and reading["met"] is True
    assert lab.act("run")["error"] == "submitted" and lab.act("cancel")["error"] == "submitted"
    assert lab.approve()["error"] == "repeated"
    lab.restart()
    assert lab.act("run")["error"] == "submitted" and lab.approve()["error"] == "repeated"
    assert len(lab.world.calls) == 1
    assert TOKEN not in "".join(lab.log) + (lab.tmp / "ledger.json").read_text()


@pytest.mark.parametrize("found,error", [
    (request(sign=False, revision=3), "altered"),
    (request(environment_type="physical"), "environment"), (request(environment_id="other"), "environment"),
    (request(action="other"), "unknown-action"), (request(resource="node:93"), "resource"),
    (request(parameters={"level": 10.1, "mode": "slow"}), "parameters"),
    (request(parameters={"level": True, "mode": "slow"}), "parameters"),
    (request(parameters={"level": 5, "mode": "other"}), "parameters"),
    (request(parameters={"level": 5}), "parameters"), (request(parameters={"level": 5, "mode": "slow", "x": 1}), "parameters"),
    (request(expect=[]), "expectation"), (request(expect=[EXPECT, EXPECT]), "expectation"),
    (request(expect=[{**EXPECT, "metric": "other"}]), "expectation"),
    (request(expect=[{**EXPECT, "unit": "dB"}]), "expectation"), (request(expect=[{**EXPECT, "low": 6}]), "expectation"),
    (request(expires_at=1000), "expired"), (request(created_at=1001), "expired"),
    (request(schema="action-request/2"), "invalid"), (request(goal="a b"), "invalid"), (request(revision="2"), "invalid"),
    (request(evidence=[["s"]]), "invalid"), (request(evidence=[[[]]]), "invalid"), (request(evidence=[["s", "e" * 257]]), "invalid"), (request(evidence=[["s", "e"]] * 65), "invalid"),
    ({**request(), "authorized": True}, "invalid")])
def test_a_request_outside_the_configuration_cannot_be_approved(lab, found, error):
    assert lab.approve(found)["error"] == error
    assert lab.act("run", found["id"])["error"] == "not-found" and not lab.world.calls


def test_only_a_named_approver_with_this_action_is_accepted(lab):
    for token in ("x" * 40, "", None, 1, TOKEN + "x"):
        assert lab.approve(token=token) == {"ok": False, "error": "unauthorized"}
    assert lab.approve(token=OTHER)["error"] == "forbidden"
    lab.approve()
    assert lab.act("run", token=OTHER)["error"] == lab.act("cancel", token=OTHER)["error"] == "forbidden"
    assert lab.act("run", token="x" * 40)["error"] == "unauthorized"
    assert not lab.world.calls


def test_an_expired_or_cancelled_approval_sends_nothing(lab):
    second = request(goal="g2")
    lab.approve()
    lab.approve(second)
    assert lab.act("cancel")["state"] == "cancelled"
    assert lab.run() == "cancelled"
    lab.clock.now = 1100
    assert lab.run(second["id"]) == "expired"
    lab.clock.now = 1050  # a clock that runs backwards does not bring it back
    assert lab.run(second["id"]) == "expired"
    lab.restart()
    assert lab.run() == "cancelled" and lab.run(second["id"]) == "expired" and not lab.world.calls


def test_nothing_runs_while_the_clock_is_behind(lab):
    lab.approve()
    lab.clock.now = 999
    assert lab.run() == "clock" and not lab.world.calls


def test_an_approval_can_not_outlive_the_request(lab):
    assert lab.approve(until=9999)["expires_at"] == 1200


def test_it_expires_while_the_others_are_asked(lab):
    lab.approve()
    ask = lab.guard._ask

    def slow(*args):
        lab.clock.now += 60
        return ask(*args)
    lab.guard._ask = slow
    assert lab.run() == "expired" and not lab.world.calls


def test_evidence_that_ends_while_the_others_are_asked_is_not_used(lab):
    lab.approve()
    lab.facts = {"candidate": {**{k: request()[k] for k in ("goal", "revision", "environment_type", "environment_id", "resource")},
                               "id": "n", "valid_until": 1000.5}}
    assert lab.run() == "old-evidence" and not lab.world.calls


@pytest.mark.parametrize("change,error", [
    (lambda lab: lab.open.clear(), "unconfirmed"),  # goal withdrawn or revised, evidence gone, or no Orchestrator
    (lambda lab: lab.facts.update(request=request(goal="g2")), "unconfirmed"),
    (lambda lab: lab.facts.update(schema="x"), "unconfirmed"), (lambda lab: lab.facts.update(candidate=None), "unconfirmed"),
    (lambda lab: lab.facts.update(candidate={**request(), "valid_until": 2000, "revision": 3}), "unconfirmed"),
    (lambda lab: lab.facts.update(candidate={**request(), "valid_until": 2000, "resource": "node:93"}), "unconfirmed"),
    (lambda lab: setattr(lab, "verdict", None), "no-verdict"), (lambda lab: lab.verdict.update(schema="x"), "no-verdict"),
    (lambda lab: lab.verdict.update(candidate="other"), "no-verdict"), (lambda lab: lab.verdict.update(verdict="deny"), "deny"),
    (lambda lab: lab.verdict.update(verdict="abstain"), "abstain"), (lambda lab: lab.verdict.update(verdict=True), "deny"),
    (lambda lab: setattr(lab.world, "checks", False), "not-an-operation"),
    (lambda lab: setattr(lab.world, "error", "read"), "no-reading"), (lambda lab: lab.world.rows.clear(), "no-reading"),
    (lambda lab: lab.world.rows[0].update(stale=True), "no-reading"), (lambda lab: lab.world.rows[0].update(sent_at=None), "no-reading"),
    (lambda lab: lab.world.rows[0].update(values={"level": "5"}), "no-reading"), (lambda lab: lab.world.rows[0].update(node=93), "no-reading"),
    (lambda lab: lab.world.rows[0].update(values={"level": 5}), "already-met")])
def test_no_action_without_the_goal_an_admission_and_a_reading(lab, change, error):
    lab.approve()
    change(lab)
    assert lab.run() == error and not lab.world.calls
    assert lab.act("show")["state"] == "approved"


def test_a_changed_configuration_counts_when_the_action_runs(lab):
    lab.approve()
    lab.doc = settings(actions=[action(parameters={"level": {"low": 0, "high": 4}, "mode": {"choices": ["slow"]}})])
    lab.restart()
    assert lab.run() == "parameters"
    lab.doc = settings(actions=[action(name="other")], approvers=[{**settings()["approvers"][0], "actions": ["other"]}])
    lab.restart()
    assert lab.run() == "forbidden"
    lab.doc = settings(environment={"type": "physical", "id": "lab"})
    lab.restart()
    assert lab.run() == "environment" and not lab.world.calls


def test_stop_lasts_until_it_is_lifted_and_ends_every_approval(lab):
    lab.approve()
    assert lab.send({"action": "stop"}, OTHER)["stopped"] is True  # every approver may stop
    assert lab.run() == "stopped"
    assert lab.approve(request(goal="g2"))["error"] == "stopped"
    lab.restart()
    assert lab.send({"action": "list"})["stopped"] is True
    assert lab.approve(request(goal="g2"))["error"] == "stopped"
    lab.send({"action": "resume"})
    assert lab.run() == "cancelled" and lab.act("show")["reason"] == "stopped"
    assert lab.approve(request(goal="g2"))["ok"] and not lab.world.calls


def test_stop_works_while_an_action_is_being_checked(lab):
    lab.approve()
    ask = lab.guard._ask

    def ask_and_stop(path, question):
        if path == "/run/a.sock":
            assert elsewhere(lab.send, {"action": "stop"})["stopped"]  # answered at once, from another client
        return ask(path, question)
    lab.guard._ask = ask_and_stop
    assert lab.run() == "stopped" and not lab.world.calls


def test_cancel_works_while_an_action_is_being_checked(lab):
    lab.approve()
    operation = lab.world.operation

    def cancel(*args):
        assert elsewhere(lab.act, "cancel")["state"] == "cancelled"
        return operation(*args)
    lab.world.operation = cancel
    assert lab.run() == "cancelled" and not lab.world.calls


def test_other_requests_are_answered_while_an_action_is_being_checked(lab):
    second = request(goal="g2")
    lab.approve()
    lab.approve(second)
    operation = lab.world.operation

    def look(*args):
        assert elsewhere(lab.act, "show")["state"] == "approved" and elsewhere(lab.send, {"action": "list"})["ok"]
        assert elsewhere(lab.act, "run", second["id"])["error"] == "busy"
        return operation(*args)
    lab.world.operation = look
    assert lab.run()["outcome"] == "satisfied" and len(lab.world.calls) == 1
    lab.world.operation, lab.world.level = operation, 0
    lab.world.measure()
    assert lab.run(second["id"])["outcome"] == "satisfied"


def test_a_goal_withdrawn_while_the_controller_is_asked_stops_the_action(lab):
    lab.approve()
    observations = lab.world.observations

    def withdraw(*args):
        lab.open.clear()
        return observations(*args)
    lab.world.observations = withdraw
    assert lab.run() == "unconfirmed" and not lab.world.calls


def test_a_stop_during_a_resume_is_not_lost(lab):
    lab.send({"action": "stop"})
    save, saving, go = lab.guard._ledger.save, threading.Event(), threading.Event()

    def slow():
        saving.set()
        go.wait(2)
        save()
    lab.guard._ledger.save = slow
    first = threading.Thread(target=lab.send, args=({"action": "resume"},))
    first.start()
    assert saving.wait(2)
    second = threading.Thread(target=lab.send, args=({"action": "stop"},))
    second.start()
    time.sleep(0.1)
    go.set()
    first.join(2)
    second.join(2)
    assert lab.approve()["error"] == "stopped" and lab.send({"action": "list"})["stopped"] is True


def test_an_approval_ends_with_the_right_of_its_approver(lab):
    lab.approve()
    bob, eve = settings()["approvers"]
    lab.doc = settings(approvers=[{**eve, "actions": ["set"]}])
    lab.restart()
    assert lab.act("run", token=OTHER)["error"] == "approver"
    lab.doc = settings(approvers=[{**bob, "actions": []}, {**eve, "actions": ["set"]}])
    lab.restart()
    assert lab.act("run", token=OTHER)["error"] == "approver" and not lab.world.calls


def test_stop_between_the_ledger_and_the_call_sends_nothing(lab):
    lab.approve()
    save = lab.guard._ledger.save

    def save_and_stop():
        save()
        lab.guard._ledger.save = save
        lab.guard._stop()
    lab.guard._ledger.save = save_and_stop
    done = lab.run()
    assert (done["delivery"], done["reason"], done["outcome"]) == ("refused", "stopped", "not-sent")
    assert not lab.world.calls


def test_a_stop_before_the_call_counts_even_if_it_is_lifted_at_once(lab):
    lab.approve()
    send = lab.guard._send

    def stopped(*args):
        assert lab.send({"action": "stop"})["ok"] and lab.send({"action": "resume"})["ok"]
        send(*args)
    lab.guard._send = stopped
    assert lab.run()["outcome"] == "not-sent" and not lab.world.calls


@pytest.mark.parametrize("reply", [
    OSError(), TimeoutError(), guarded.http.client.BadStatusLine(""), {}, {"success": True, "result": {"error": "Timeout waiting"}},
    {"success": True, "result": {"result": None}}, {"success": True, "result": {"result": {"status": "queued"}}},
    {"success": True, "result": {"result": {"status": "queued", "command": "a/../b"}}}])
def test_a_lost_reply_is_unknown_and_never_repeated(lab, reply):
    lab.world.reply = reply
    lab.world.effect = False
    lab.approve()
    done = lab.run()
    assert (done["delivery"], done["command"], done["receipt"], done["outcome"]) == ("unknown", None, None, "unknown")
    assert lab.act("run")["error"] == "submitted" and len(lab.world.calls) == 1


def test_a_late_effect_counts_even_if_the_reply_was_lost(lab):
    lab.world.reply = TimeoutError()
    lab.approve()
    done = lab.run()
    assert (done["delivery"], done["outcome"]) == ("unknown", "satisfied")


@pytest.mark.parametrize("end", [lambda lab: setattr(lab.world, "instance", "j"), lambda lab: lab.guard.close()])
def test_an_observation_that_was_cut_short_is_unknown(lab, end):
    lab.guard._config.window = 5
    lab.world.effect = False
    lab.approve()
    assert lab.act("run")["ok"]
    eventually(lambda: lab.act("show")["readings"])
    end(lab)
    assert lab.end()["outcome"] == "unknown"


def test_a_node_that_went_silent_did_not_show_a_failure(lab):
    lab.guard._config.window = 0.5
    lab.world.effect = False
    lab.approve()
    observations, answers = lab.world.observations, []

    def once(app, node, after=0):
        if after and answers:
            return {"instance": "i", "now": lab.clock.now, "next": after, "rows": []}
        answers.append(after) if after else None
        return observations(app, node, after)
    lab.world.observations = once
    done = lab.run()
    assert done["readings"] and done["outcome"] == "unknown"


def test_a_reading_that_was_fetched_late_is_not_recent(lab):
    lab.guard._config.window = 0.5
    lab.world.effect = False
    lab.approve()
    observations = lab.world.observations

    def late(app, node, after=0):
        found = observations(app, node, after)
        return found | {"now": found["now"] + 0.4} if after else found  # the controller had them for a while
    lab.world.observations = late
    assert lab.run()["outcome"] == "unknown"


def test_an_acknowledgement_is_not_an_effect(lab):
    lab.world.effect = False
    lab.approve()
    done = lab.run()
    assert (done["receipt"]["status"], done["outcome"]) == ("acknowledged", "failed")


@pytest.mark.parametrize("found,status,kept", [(False, None, None), (True, "sent", "sent"), (True, "nacked", "nacked"),
                                               (True, "timed_out", "timed_out"), (True, "pending", "pending")])
def test_an_effect_counts_without_an_acknowledgement(lab, found, status, kept):
    lab.world.found, lab.world.status = found, status
    lab.approve()
    done = lab.run()
    assert (done["receipt"] and done["receipt"]["status"], done["outcome"]) == (kept, "satisfied")


def test_a_refusal_by_the_app_was_not_sent(lab):
    lab.world.reply = {"success": True, "result": {"result": {"status": "refused", "reason": "level not allowed"}}}
    lab.approve()
    done = lab.run()
    assert (done["delivery"], done["reason"], done["outcome"]) == ("refused", "level not allowed", "not-sent")


@pytest.mark.parametrize("lose", [lambda w: setattr(w, "error", "read"), lambda w: setattr(w, "instance", "j")])
def test_without_a_later_reading_the_outcome_is_unknown(lab, lose):
    lab.approve()
    submit = lab.world.submit

    def and_lose(*args):
        lose(lab.world)
        return submit(*args)
    lab.world.submit = and_lose
    assert lab.run()["outcome"] == "unknown"


def test_a_reading_that_was_taken_before_does_not_count(lab):
    lab.approve()
    measure = lab.world.measure

    def old(*args, **values):
        measure(*args, **values)
        lab.world.rows[-1]["sent_at"] = 1000.0
    lab.world.measure = old
    assert lab.run()["outcome"] == "unknown"


def test_some_of_the_expected_readings_are_a_partial_outcome(tmp_path):
    lab = Lab(tmp_path, settings(actions=[action(readings={
        "level": {"field": "level", "unit": "points"}, "power": {"field": "power", "unit": "dB"}})]))
    lab.world.measure(power=0)
    found = request(expect=[EXPECT, {"metric": "power", "unit": "dB", "low": 1, "high": 2}])
    lab.approve(found)
    done = lab.run(found["id"])
    assert done["outcome"] == "partial" and [r["met"] for r in done["readings"]] == [True]


def test_only_one_action_is_open_at_a_time(lab):
    lab.guard._config.window = 5
    lab.world.effect = False
    second = request(goal="g2")
    lab.approve()
    lab.approve(second)
    assert lab.act("run")["ok"]
    assert lab.act("run", second["id"])["error"] == "busy"
    lab.guard.close()


# The ledger

def test_a_crash_after_the_ledger_was_written_never_sends_again(lab):
    lab.approve()
    lab.guard._finish = lambda *args: None  # the process ends here
    assert lab.act("run")["ok"]
    lab.restart()
    shown = lab.act("show")
    assert (shown["state"], shown["outcome"], shown["reason"]) == ("submitted", "unknown", "interrupted")
    assert lab.act("run")["error"] == "submitted" and not lab.world.calls


def test_a_ledger_that_cannot_be_written_sends_nothing(lab, monkeypatch):
    lab.approve()
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError))
    assert lab.act("run")["error"] == "unavailable" and not lab.world.calls
    assert lab.approve(request(goal="g2"))["error"] == "unavailable"
    monkeypatch.setattr(os, "replace", real)
    assert lab.act("run")["error"] == "cancelled"
    assert lab.act("show", request(goal="g2")["id"])["error"] == "not-found"
    lab.restart()  # nothing was sent, so the approval on the disk still stands
    assert lab.run()["outcome"] == "satisfied" and len(lab.world.calls) == 1


def test_a_change_that_cannot_be_written_stays_on_the_safe_side(lab, monkeypatch):
    lab.approve()
    real = os.replace

    def broken(*args):
        raise OSError
    monkeypatch.setattr(os, "replace", broken)
    assert lab.act("cancel")["error"] == "unavailable" and lab.act("run")["error"] == "cancelled"
    monkeypatch.setattr(os, "replace", real)
    assert lab.act("cancel")["state"] == "cancelled"  # repeated, so now it is on the disk
    lab.restart()
    assert lab.act("run")["error"] == "cancelled"
    lab.send({"action": "stop"})
    monkeypatch.setattr(os, "replace", broken)
    assert lab.send({"action": "resume"})["error"] == "unavailable"
    monkeypatch.setattr(os, "replace", real)
    assert lab.approve(request(goal="g2"))["error"] == "stopped" and not lab.world.calls


def test_an_approval_also_expires_while_nobody_asks(lab):
    lab.approve()
    lab.clock.now = 1100
    lab.guard.tick()
    lab.clock.now = 1050
    lab.guard.tick()
    lab.restart()
    assert lab.act("show")["state"] == "expired" and lab.run() == "expired" and not lab.world.calls


def test_a_missing_damaged_or_shared_ledger_is_refused(lab, tmp_path_factory):
    with pytest.raises(OSError):
        Ledger(lab.tmp)  # another guard holds it
    lab.guard._ledger.close()
    path = lab.tmp / "ledger.json"
    whole = path.read_text()
    for text in ("", "{}", whole[:-5], whole.replace('"stopped":false', '"stopped":true')):
        path.write_text(text)
        with pytest.raises(ValueError):
            Ledger(lab.tmp)
    path.write_text(whole)
    Ledger(lab.tmp).close()
    with pytest.raises(ValueError):
        Ledger.create(lab.tmp)  # never replaces one
    with pytest.raises(OSError):
        Ledger(tmp_path_factory.mktemp("empty"))


def test_a_full_ledger_forgets_only_what_cannot_return(lab, monkeypatch):
    monkeypatch.setattr(guarded, "MAX_ACTIONS", 1)
    lab.approve()
    second = request(goal="g2", expires_at=2000)
    assert lab.approve(second)["error"] == "full"
    lab.clock.now = 1200
    assert lab.approve(second, until=1300)["ok"]
    assert lab.act("show")["error"] == "not-found" and lab.approve(until=1300)["error"] == "expired"


@pytest.mark.parametrize("change", [
    {"version": 2}, {"environment": {"type": "twin", "id": "lab"}}, {"environment": {"type": "synthetic"}},
    {"controller": "https://c"}, {"controller": "http://u:p@c"}, {"controller": "http://c/x"}, {"controller": "c:8000"},
    {"orchestrator": "o.sock"}, {"assurance": 1}, {"window": 0}, {"window": 601}, {"approvers": []}, {"actions": []},
    {"approvers": [{"name": "bob", "token_sha256": "x", "actions": []}]},
    {"approvers": [{"name": "bob", "token_sha256": "a" * 64, "actions": ["other"]}]},
    {"approvers": [{"name": n, "token_sha256": "a" * 64, "actions": []} for n in "ab"]},
    {"approvers": [{"name": "a", "token_sha256": c * 64, "actions": []} for c in "ab"]},
    {"actions": [action(), action()]}, {"actions": [action(readings={})]}, {"actions": [action(node="92")]},
    {"actions": [action(app="../x")]}, {"actions": [action(parameters={"node_id": {"low": 0, "high": 1}})]},
    {"actions": [action(parameters={"level": {"low": 2, "high": 1}})]}, {"actions": [action(parameters={"level": {"choices": [1]}})]},
    {"actions": [action(parameters={"level": {}})]}, {"enabled": True}])
def test_a_wrong_configuration_does_not_start(tmp_path, change):
    with pytest.raises((ValueError, TypeError)):
        Config(settings(**change))
    path = tmp_path / "guard.json"
    path.write_text(json.dumps(settings(**change)))
    (tmp_path / "ledger").mkdir()
    Ledger.create(tmp_path / "ledger")
    assert guarded.main([str(path), str(tmp_path / "ledger")]) == "invalid guard configuration"


def test_a_configuration_that_others_can_write_is_refused(tmp_path):
    path = tmp_path / "guard.json"
    path.write_text(json.dumps(settings()))
    path.chmod(0o622)
    with pytest.raises(ValueError):
        guarded.read_config(path)


@pytest.mark.parametrize("line", ["", "[]", "{", "null", '{"token": "a", "token": "b"}', "[" * 100000,
                                  json.dumps({"version": 1, "token": TOKEN, "request": {"action": "send"}}),
                                  json.dumps({"version": 1, "token": TOKEN, "request": {"action": "stop", "x": 1}}),
                                  json.dumps({"version": 1, "token": TOKEN, "request": {"action": "run", "id": "x"}})])
def test_anything_else_is_refused(lab, line):
    assert lab.guard.handle(line)[0]["ok"] is False and not lab.world.calls


# Requests from the Orchestrator

OFFER = {"action": "set", "parameters": {"level": 5, "mode": "slow"}, "expect": [EXPECT]}


class Desk(Case):
    """One admitted review, with the desk that turns it into a request."""

    def __init__(self, link=None, offer=OFFER, **options):
        super().__init__(Mock())
        self.records = DecisionDesk(self.book, self.collector, link or Local(clock=self.clock), clock=self.clock)
        self.desk = ActionDesk(self.book, self.collector, self.records, {"x": ONE}, {"x": offer}, clock=self.clock, **options)

    def offer(self, decision="review", review=None):
        record = asyncio.run(self.records.record(review or self.review, decision))
        return self.desk.offer(review or self.review, decision, record)


def test_an_admitted_review_becomes_a_request_that_binds_everything():
    case = Desk()
    found = case.offer()
    assert found["id"] == digest({k: v for k, v in found.items() if k != "id"})
    assert (found["goal"], found["revision"], found["resource"], found["environment_id"]) == ("a", 1, "x", "lab")
    assert [ref for ref, _ in found["evidence"]] == ["s1"]
    assert {k: found[k] for k in OFFER} == OFFER and found["expires_at"] - found["created_at"] <= 300
    case.now += 1
    assert case.offer() == found and case.desk.status() == {"open": 1}  # the same one while it is open
    guarded._require(found.keys() == guarded._REQUEST)


@pytest.mark.parametrize("decision,document", [("observe", None), ("review", rules(rule(decisions=["observe"]))),
                                               ("review", rules(rule(resources=["y"])))])
def test_nothing_else_becomes_a_request(decision, document):
    case = Desk(Local(document) if document else None)
    assert case.offer(decision) is None and case.desk.status() == {"open": 0}


def test_without_a_decision_record_there_is_no_request():
    case = Desk()
    assert case.desk.offer(case.review, "review", None) is None


def test_a_store_that_fails_gives_no_request_and_no_error():
    case = Desk()
    record = asyncio.run(case.records.record(case.review, "review"))
    inspect_goal = case.book.inspect

    def broken(key):
        raise OSError
    case.book.inspect = broken
    assert case.desk.offer(case.review, "review", record) is None
    case.book.inspect = inspect_goal
    assert case.desk.offer(case.review, "review", record)


def test_a_confirmation_has_new_facts_that_the_reviewer_admits():
    case = Desk()
    found = case.offer()
    case.now += 1
    reply = case.desk.confirm(found["id"])
    assert reply["request"] == found and reply["candidate"]["id"] != found["decision"]
    verdict = shadow_review.Reviewer(rules(), case.clock).review(json.loads(json.dumps(
        {"schema": "assurance-request/1", "candidate": reply["candidate"], "facts": reply["facts"]})))
    assert verdict.verdict == "admit"
    assert case.desk.confirm("0" * 64) is None


@pytest.mark.parametrize("change", ["goal", "evidence", "expired"])
def test_an_outdated_request_is_not_confirmed(change):
    case = Desk(lifetime=3)
    found = case.offer()
    assert case.desk.confirm(found["id"])
    if change == "goal":
        case.book.cancel("alice", "a", 1, "end")
    elif change == "evidence":
        case.collector.revoke("probe", "x")
    else:
        case.now += 3
    assert case.desk.confirm(found["id"]) is None


@pytest.mark.parametrize("options", [
    {"lifetime": 0}, {"lifetime": 3601}, {"path": "x.sock"}, {"path": 1}, {"offer": {}}, {"offer": {**OFFER, "expect": []}},
    {"offer": {**OFFER, "action": "a b"}}, {"offer": {**OFFER, "parameters": [1]}}, {"offer": {**OFFER, "token": "x"}},
    {"offer": {**OFFER, "parameters": {"level": float("nan")}}}])
def test_a_wrong_offer_is_refused(options):
    with pytest.raises(ValueError):
        Desk(**options)


@pytest.mark.parametrize("actions", [{}, {"offers": {}}, {"offers": {"node:9": OFFER}}, [], {"offers": {"node:3": OFFER}, "x": 1}])
def test_a_wrong_configuration_of_the_loop_is_refused(actions):
    reviewer = {"type": "socket", "options": {"path": "/run/a.sock"}}
    with pytest.raises(ValueError):
        configure(document(actions=actions, assurance=reviewer), GoalBook(lambda: later(), {}))


def test_actions_need_assurance_and_are_off_by_default():
    actions = {"offers": {"node:3": OFFER}}
    with pytest.raises(ValueError):
        configure(document(actions=actions), GoalBook(lambda: later(), {}))
    assert "actions" not in configure(document(), GoalBook(lambda: later(), {})).status()


# The helper for apps, and the example app in a real controller

@pytest.fixture(scope="module")
def example():
    """Import the example app and node like their containers do, then remove every trace."""
    shared = (AicManager.aic_apps, AicManager.routers, MCPToolRegistry._tools, agent_controlled._app_agent_operations,
              registry._command_handlers, registry._command_schemas)
    kept = [dict(item) for item in shared]
    names = "aic_app", "commands", "one_shot"
    held = {name: sys.modules.pop(name) for name in names if name in sys.modules}
    AicManager.aic_apps.clear()
    sys.path.insert(0, str(EXAMPLE))
    try:
        app = importlib.import_module("aic_app")
        spec = importlib.util.spec_from_file_location("guarded_dummy_node", EXAMPLE / "dummy_node/node.py")
        app.node = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app.node)
        yield app
    finally:
        sys.path.remove(str(EXAMPLE))
        for item, before in zip(shared, kept):
            item.clear()
            item.update(before)
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(held)


def call(**changes):
    return {k: v for k, v in {"action": "a" * 64, "expires_at": 1100, "node_id": 92, "level": 5, **changes}.items() if v is not None}


def test_the_helper_runs_an_action_once(example):
    now, sent = [1000], []
    helper = sys.modules["one_shot"].OneShot({92}, {"level": {"low": 0, "high": 10}}, clock=lambda: now[0], capacity=2)

    def queue(*args):
        sent.append(args)
        return "c1"
    assert helper.run(call(), queue) == {"status": "queued", "command": "c1"} and sent == [(92, {"level": 5})]
    assert helper.run(call(), queue)["reason"] == "repeated action"
    for wrong in ({"action": "x"}, {"action": None}, {"expires_at": 1000}, {"expires_at": 9999}, {"expires_at": None},
                  {"expires_at": True}, {"node_id": 93}, {"node_id": "92"}, {"level": 11}, {"level": True}, {"level": "5"},
                  {"level": None}, {"level": float("nan")}, {"other": 1}):
        assert helper.run(call(**{"action": "b" * 64, **wrong}), queue)["status"] == "refused", wrong
    assert helper.run(call(action="b" * 64), queue)["status"] == "queued"
    assert helper.run(call(action="c" * 64), queue)["reason"] == "too many actions"
    now[0] = 1100
    assert helper.run(call(), queue)["reason"].startswith("expired")
    assert helper.run(call(action="c" * 64, expires_at=1200), queue)["status"] == "queued" and len(sent) == 3


def test_a_failure_to_queue_does_not_free_the_action(example):
    helper = sys.modules["one_shot"].OneShot({92}, {"level": {"low": 0, "high": 10}}, clock=lambda: 1000)
    with pytest.raises(RuntimeError):
        helper.run(call(), lambda *args: (_ for _ in ()).throw(RuntimeError))
    assert helper.run(call(), None)["reason"] == "repeated action"


class Rig:
    """The real controller, app loop and REST server. Dummy nodes take commands from the pusher and send measurements."""

    def __init__(self, monkeypatch, example):
        monkeypatch.setenv(SETTING, "100")
        app = example.GuardedActionDemo
        self.nodes, self.wire, self.lost = {}, [], set()
        for number, acknowledge in ((92, "yes"), (93, "no")):
            self.nodes[number] = example.node.GuardedActionDummyNode()
            self.nodes[number].config = {"node_id": number, "acknowledge": acknowledge}
        c = self.controller = AicController.__new__(AicController)
        c.stop_event, c.verbose, c.message_queue = threading.Event(), False, {}
        c.aic_apps = [app()]
        MCPToolGenerator.refresh_control_tools(APP, app, AicManager)  # as the controller does when it starts
        c.aic_app_instances, c.app_states = {APP: c.aic_apps[0]}, {APP: "running"}
        c.command_ack_timeout = 1
        c.node_capabilities = {n: {"command_acknowledgments": node.command_acknowledgments} for n, node in self.nodes.items()}
        c.command_receipts, c.policy_engine = CommandReceiptStore(100, 60), SafetyPolicyEngine()
        c.arbitrator, c.command_pusher = CommandArbitrator(), self
        c.observations = ObservationStore([app], 100)
        c._run_controller_only = lambda: None
        monkeypatch.setattr(AicManager, "controller_instance", c)
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(create_app(c), port=self.port, log_level="error", access_log=False))
        self.threads = [threading.Thread(target=f, daemon=True) for f in (
            self.server.run, self.measure, lambda: c._AicController__execute(c.aic_apps[0]))]
        for thread in self.threads:
            thread.start()
        eventually(lambda: self.server.started)

    def send_string(self, message):
        """Takes the place of ZeroMQ, the broker and the nodes' command loop."""
        topic, raw = message.split(";", 1)
        self.wire.append(json.loads(raw))
        node, envelope = self.nodes[int(topic)], self.wire[-1]
        if "command" not in self.lost:
            node.handle_command(envelope["payload"])
        if envelope["ack_requested"] and "receipt" not in self.lost:
            threading.Timer(0.05, self.controller.command_receipts.complete, (envelope["correlation_id"], "acknowledged")).start()

    def measure(self):
        while not self.controller.stop_event.wait(0.1):
            self.controller.command_receipts.expire_pending()
            for number, node in self.nodes.items():
                runner = type("Runner", (), {"node_id": number})
                self.controller.observations.record(number, NodeRunner._build_measurement_payload(runner, node.poll_measurements()))

    def close(self):
        self.controller.stop_event.set()
        self.server.should_exit = True
        for thread in self.threads:
            thread.join(10)
            assert not thread.is_alive()


@pytest.fixture
def rig(monkeypatch, example):
    made = Rig(monkeypatch, example)
    yield made
    made.close()


class Parts:
    """The service, the reviewer and the guard as separate processes, with the files from prepare.py."""

    def __init__(self, tmp, origin):
        self.tmp, self.root = tmp, tmp / "guarded"
        prepare(self.root, origin)
        for name in ("state", "journal", "ledger"):
            (tmp / name).mkdir()
        self.tokens = {n: (self.root / f"{n}.token").read_text().strip() for n in ("alice", "bob")}
        paths = {"/run/actions/actions.sock": str(tmp / "o.sock"), "/run/assurance/assurance.sock": str(tmp / "a.sock"),
                 "/journal": str(tmp / "journal")}
        for name in ("config/coordinator.json", "guard/guard.json"):
            path = self.root / name
            text = path.read_text()
            for old, new in paths.items():
                text = text.replace(json.dumps(old), json.dumps(new))
            doc = json.loads(text)
            if "window" in doc:
                doc["window"] = 3
            else:
                doc["limits"] = {"pause": 0.1, "gap": 0.05, "poll": 0.1, "retry": 0.1}
                doc["policies"]["trigger"]["options"]["every"] = 0.3
            path.write_text(json.dumps(doc))
        self.running = {}
        self.begin("reviewer", shadow_review.__file__, self.root / "rules/rules.json", tmp / "a.sock", "--any-network")
        assert subprocess.run([sys.executable, "-I", "-S", GUARD / "guard.py", "init", tmp / "ledger"]).returncode == 0
        self.guard()
        self.running["service"] = launch(tmp, AGENTIC_INSPECTION="true", AGENTIC_ORCHESTRATOR_STORE=str(tmp / "state"),
                                         AGENTIC_COORDINATOR=str(self.root / "config/coordinator.json"),
                                         AGENTIC_GOAL_INTAKE=str(self.root / "config/operators.json"))

    def begin(self, name, *args):
        self.running[name] = process = subprocess.Popen([sys.executable, "-I", "-S", *map(str, args)],
                                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert "ready" in process.stdout.readline(), process.stderr.read()

    def guard(self):
        self.begin("guard", GUARD / "guard.py", self.root / "guard/guard.json", self.tmp / "ledger")

    def end(self, name, how=signal.SIGTERM):
        process = self.running.pop(name)
        process.send_signal(how)
        out, err = process.communicate(timeout=10)
        assert err == "" and (how != signal.SIGTERM or process.returncode == 0)
        assert not any(token in out for token in self.tokens.values())
        return out

    def goal(self, node):
        service, alice = self.running["service"], self.tokens["alice"]
        draft = {"action": "draft", "goal": f"goal-{node}", "request_id": f"d{node}", "environment": "lab",
                 "resource": f"node:{node}", "text": "Raise the level", "constraints": [], "priority": 10, "budget": 50,
                 "freshness_seconds": 60, "expires_at": later()}
        assert client(service, draft, alice)[0] == 0
        assert client(service, {"action": "activate", "goal": f"goal-{node}", "request_id": f"a{node}", "revision": 1}, alice)[0] == 0

    def offered(self, node):
        found = eventually(lambda: [r["action"] for r in inspect(self.running["service"])["reviews"]["results"]
                                    if r.get("action") and r["goal"] == f"goal-{node}"], 10)
        return found[-1]

    def ask(self, asked, who="bob"):
        done = subprocess.run([sys.executable, "-I", "-S", GUARD / "client.py", str(self.running["guard"].pid)],
                              input=self.tokens[who] + "\n" + json.dumps(asked), capture_output=True, text=True, timeout=40)
        reply = json.loads(done.stdout)
        assert done.stderr == "" and done.returncode == (0 if reply["ok"] else 1)
        return reply

    def approve(self, found):
        target = self.ask({"action": "resolve", "name": found["action"]})["target"]
        return self.ask({"action": "approve", "target": target, "request": found,
                         "expires_at": time.time() + 60})

    def finish(self, key):
        return eventually(lambda: (lambda e: e["outcome"] and e)(self.ask({"action": "show", "id": key})), 10)


@pytest.fixture
def parts(tmp_path, rig):
    made = Parts(tmp_path, f"http://127.0.0.1:{rig.port}")
    yield made
    for name in list(made.running):
        made.end(name)


@pytest.mark.parametrize("node,receipt", [(92, "acknowledged"), (93, "sent")])
def test_from_goal_to_outcome_on_a_node_with_and_without_acknowledgements(rig, parts, node, receipt):
    parts.goal(node)
    found = parts.offered(node)
    key = found["id"]
    assert parts.ask({"action": "run", "id": key})["error"] == "not-found"
    assert parts.ask({"action": "list"}, "alice")["error"] == "unauthorized"  # goal tokens approve nothing
    assert parts.approve({**found, "parameters": {"level": 9}})["error"] == "altered"
    time.sleep(0.5)
    assert not rig.wire  # neither an offer, an admission nor a wrong approval sends anything
    assert parts.approve(found)["state"] == "approved"
    assert not rig.wire
    assert parts.ask({"action": "run", "id": key})["state"] == "submitted"
    done = parts.finish(key)
    assert (done["delivery"], done["receipt"]["status"], done["outcome"]) == ("queued", receipt, "satisfied")
    sent, = rig.wire
    assert sent["payload"] == {"level": 5} and sent["target"] == str(node) and sent["correlation_id"] == done["command"]
    assert {n: r.level for n, r in rig.nodes.items()} == {**dict.fromkeys(rig.nodes, 0), node: 5}

    parts.end("guard", signal.SIGKILL)
    parts.guard()
    assert parts.ask({"action": "run", "id": key})["error"] == "submitted" and len(rig.wire) == 1

    recorded = subprocess.run([sys.executable, GUARD / "record.py", json.dumps(done),
                               parts.root / "config/coordinator.json"], text=True, capture_output=True, env={"PYTHONPATH": str(ROOT)})
    assert (recorded.stdout, recorded.stderr) == ("accepted\n", "")


def test_a_withdrawn_goal_a_lost_reviewer_and_a_lost_service_send_nothing(rig, parts):
    parts.goal(92)
    found = parts.offered(92)
    assert parts.approve(found)["ok"]
    parts.end("reviewer", signal.SIGKILL)
    assert parts.ask({"action": "run", "id": found["id"]})["error"] == "no-verdict"
    service, alice = parts.running["service"], parts.tokens["alice"]
    assert client(service, {"action": "revoke", "goal": "goal-92", "request_id": "x", "revision": 2}, alice)[0] == 0
    assert parts.ask({"action": "run", "id": found["id"]})["error"] == "unconfirmed"
    parts.end("service", signal.SIGKILL)
    assert parts.ask({"action": "run", "id": found["id"]})["error"] == "unconfirmed"
    assert not rig.wire


def direct(rig, tmp_path, operation="set_level_once", **changes):
    """A guard beside the real controller, with the goal and the admission taken as given."""
    doc = settings(controller=f"http://127.0.0.1:{rig.port}", window=2, actions=[action(
        app=APP, operation=operation, parameters={"level": {"low": 0, "high": 20}})], **changes)
    lab = Lab.__new__(Lab)
    lab.tmp, lab.clock, lab.log, lab.doc = tmp_path, time.time, [], doc
    lab.open, lab.verdict, lab.facts, lab.asked = {}, {}, {}, []
    lab.ask = lambda path, question: Lab.ask(lab, path, question)
    config = Config(doc)
    Ledger.create(tmp_path)
    lab.guard = Guard(config, Ledger(tmp_path), Controller(config.host, config.port), log=lab.log.append, poll=0.05, asking=lab.ask)
    lab.clock = type("Now", (), {"now": property(lambda self: time.time())})()
    eventually(lambda: rig.controller.observations.read(node=92)["observations"])
    return lab


def run_level(lab, level, expect=EXPECT, until=30):
    now = time.time()
    found = request(parameters={"level": level}, expect=[expect], created_at=now, expires_at=now + 60)
    assert lab.approve(found, until=now + until)["ok"]
    return found["id"], lab.run(found["id"])


def test_the_app_and_the_controller_still_refuse(rig, tmp_path):
    lab = direct(rig, tmp_path)
    key, done = run_level(lab, 15, {**EXPECT, "low": 14, "high": 16})  # allowed by the guard, not by the app
    assert (done["delivery"], done["reason"], done["outcome"]) == ("refused", "level not allowed", "not-sent")
    rig.controller.policy_engine.register_blocklist(["SET_LEVEL"])
    key, done = run_level(lab, 5)
    assert (done["delivery"], done["receipt"], done["outcome"]) == ("queued", None, "failed")
    assert not rig.wire


@pytest.mark.parametrize("operation", ["set_level", "set_state", "missing"])
def test_the_tool_of_a_command_is_never_called(rig, tmp_path, operation):
    """The controller makes a tool set_level for the command SET_LEVEL. It would skip the checks in the app."""
    lab = direct(rig, tmp_path, operation)
    assert run_level(lab, 5)[1] == "not-an-operation"
    assert not rig.wire


@pytest.mark.parametrize("lost,receipt,outcome", [("command", "acknowledged", "failed"), ("receipt", "timed_out", "satisfied")])
def test_the_reading_decides_and_not_the_receipt(rig, tmp_path, lost, receipt, outcome):
    rig.lost.add(lost)
    key, done = run_level(direct(rig, tmp_path), 5)
    assert (done["receipt"]["status"], done["outcome"]) == (receipt, outcome) and len(rig.wire) == 1


def test_a_stopped_app_is_unknown_and_sends_nothing(rig, tmp_path):
    lab = direct(rig, tmp_path)
    rig.controller.app_states[APP] = "stopped"
    key, done = run_level(lab, 5)
    assert (done["delivery"], done["outcome"]) == ("unknown", "unknown") and not rig.wire


def test_an_action_that_waited_too_long_is_refused_by_the_app(rig, tmp_path, monkeypatch, example):
    """The operation times out for the caller but stays queued. It must not run after its expiry."""
    monkeypatch.setattr(example.GuardedActionDemo, "control_loop_update_time", -1.5)
    lab = direct(rig, tmp_path)
    rig.controller.app_states[APP] = "paused"
    monkeypatch.setattr(AicManager, "get_app_state", classmethod(lambda cls, name: "running"))
    key, done = run_level(lab, 5, until=1)
    assert done["delivery"] == "unknown" and len(example.GuardedActionDemo.agent_requests) == 1
    monkeypatch.setattr(example.GuardedActionDemo, "control_loop_update_time", 0.25)
    rig.controller.app_states[APP] = "running"
    eventually(lambda: not example.GuardedActionDemo.agent_requests)
    time.sleep(0.5)
    assert not rig.wire


def test_without_the_guard_nothing_can_reach_the_app(tmp_path):
    """The service has no code that could: its image does not hold the guard, and its settings do not name it."""
    assert "guarded" not in (ROOT / "agentic_orchestrator/Dockerfile").read_text()
    assert "guard" not in (ROOT / "agentic_orchestrator/compose.yaml").read_text()
    source = (ROOT / "agentic_orchestrator/runtime/actions.py").read_text()
    assert not any(word in source for word in ("http", "urllib", "submit"))
    assert guarded.main([str(tmp_path / "guard.json"), str(tmp_path)]) == "invalid guard configuration"


@pytest.mark.parametrize("change", [
    {"node": 93}, {"app": "Another"}, {"operation": "other"},
    {"readings": {"level": {"field": "other", "unit": "points"}}},
    {"parameters": {"level": {"low": 0, "high": 20}, "mode": {"choices": ["slow", "fast"]}}},
    {"controller": "http://replacement:8000"},
])
def test_pending_approval_cannot_move_after_restart(lab, change):
    assert lab.approve()["ok"]
    lab.doc = settings(**change) if "controller" in change else settings(actions=[action(**change)])
    lab.restart()
    assert lab.run() == "target-changed"
    assert not lab.world.calls


def test_an_unbound_approval_is_refused(lab):
    assert lab.send({"action": "approve", "request": request(), "expires_at": 1100})["error"] == "invalid"
    assert not lab.world.calls


def test_approver_reviews_the_exact_mapping_before_approval(lab):
    resolve = {"action": "resolve", "name": "set"}
    assert lab.send(resolve, OTHER)["error"] == "forbidden"
    target = lab.send(resolve)["target"]
    assert target["schema"] == "guard-target/1" and target["action"]["node"] == 92
    assert target["controller"] == {"host": "controller", "port": 8000}
    approve = {"action": "approve", "request": request(), "expires_at": 1100, "target": target}
    lab.doc = settings(actions=[action(node=93)])
    lab.restart()
    assert lab.send(approve)["error"] == "target-changed"
    assert lab.act("run")["error"] == "not-found" and not lab.world.calls


def test_restart_keeps_only_bound_approvals(lab):
    approved = lab.approve()
    approved["target"]["action"]["node"] = 93  # replies cannot mutate the ledger
    lab.restart()
    assert lab.act("show")["target"]["action"]["node"] == 92
    assert lab.run()["delivery"] == "queued"
    assert lab.world.calls[0][1]["node_id"] == 92


def test_old_ledger_cancels_unbound_requests_without_erasing_history(lab):
    lab.approve()
    lab.guard._ledger.actions[request()["id"]].pop("target")
    lab.guard._ledger.save()
    lab.restart()
    assert lab.act("show")["reason"] == "unbound"
    assert lab.run() == "cancelled" and lab.approve()["error"] == "repeated"
    assert not lab.world.calls


def test_change_while_confirming_cannot_redirect_an_action(lab):
    lab.approve()
    ask = lab.guard._ask

    def change(path, question):
        lab.guard._config.actions["set"].node = 93
        return ask(path, question)

    lab.guard._ask = change
    assert lab.run() == "target-changed" and not lab.world.calls
