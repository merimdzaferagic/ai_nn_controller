"""The Orchestrator carries out a listed operation itself only if the file says so, once, and stops when something is unclear."""

import asyncio
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import McpLab, advice, lab_settings, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.config.fields import Invalid  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402
from test_orchestrator_cycle import GAIN, RULE, TUNE, cycles, is_plan, planner, session  # noqa: E402
from test_orchestrator_feedback import SECOND, ask, data, judged, on, outcomes  # noqa: E402

LLM = {"enabled": True, "mode": "llm"}
ACCEPTED = {"success": True, "result": {"result": {"status": "queued", "command": "c-1"}, "request_id": "r-1"}}

COMMANDED = {"success": True, "result": {"status": "sent", "command": {"command": "SET_GAIN", "payload": {}}, "receipt": {"receipt_id": "c-2", "status": "sent"}}}


def sent(lab):
    return [(name, arguments) for name, arguments in lab.used if name.endswith(("_tune_once", "_set_gain"))]


class Acting(McpLab):
    """Carries out what it is told: the node shows the value at once. reply can change the answer or the effect."""

    def __init__(self, reply=None, *args, **options):
        super().__init__(*args, **options)
        self.reply, self.result = reply, self._acted

    def _acted(self, name, arguments, found):
        if not name.endswith(("_tune_once", "_set_gain")):
            return found
        if self.reply:
            return self.reply(self, name, arguments)
        self.values[arguments["node_id"]] = {"gain": float(arguments["gain"])}
        return COMMANDED if name.endswith("_set_gain") else ACCEPTED


def kept(tmp_path):
    found = {}
    for name in ("outcomes", "execution"):
        (tmp_path / name).mkdir(mode=0o700, exist_ok=True)
        found[name] = str(tmp_path / name)
    return found


def direct(*, operations=(TUNE,), window=1.2, stages=None, **more):
    return on(operations=operations, window=window, **(stages or {}),
              execution={"enabled": True, "mode": "direct", "per_hour": 10, "stop_after_failures": 1, **more})


def run(tmp_path, check, *, reply=None, lab=None, stages=None, **options):
    return session(tmp_path, check, stages=stages or direct(), lab=lab or Acting(reply), persistence=kept(tmp_path), **options)


def carried(parts):
    """Return what the stage said, oldest first."""
    return [(row["status"], row.get("reason")) for c in cycles(parts) for row in c["stages"] if row["stage"] == "execution"]


async def said(parts, status, reason=None):
    return await until(lambda: [row for row in carried(parts) if row == (status, reason)])


def later(parts, count=2):
    """Wait for some more reviews."""
    before = len(cycles(parts))
    return until(lambda: len(cycles(parts)) >= before + count)


# Who may act

def test_without_the_stage_nothing_is_sent_or_offered(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: any(c.get("candidate") for c in cycles(parts)))
        assert not sent(lab) and {c["execution"] for c in cycles(parts)} == {"none"}
        for action in ("resume", "executions"):
            assert not (await ask(parts, action))["ok"]
    session(tmp_path, check, stages=on(), lab=Acting())


def test_the_mode_has_to_be_written_down():
    from agentic_orchestrator.config.model import Execution
    assert Execution().enabled is False and Execution(enabled=True).mode == "guard"


def test_the_orchestrator_carries_out_a_listed_operation_and_later_readings_judge_it(tmp_path):
    lines = []

    async def check(parts, lab, model):
        found, = await judged(parts)
        assert sent(lab) == [("Demo_tune_once", {"node_id": 3, "gain": 50})]
        assert found["applied"] | {"at": 0} == {"at": 0, "by": "orchestrator", "receipt": "c-1"}
        assert (found["outcome"], found["before"], found["after"], found["cause"]) == ("success", {"gain": 41.0}, {"gain": 50.0}, "unconfirmed")
        one = next(c for c in cycles(parts) if c["execution"] != "none")
        assert one["execution"] == "accepted" and one["candidate"]["id"] == found["candidate"]["id"] and one["candidate"]["authorized"] is False
        assert [s["stage"] for s in one["stages"]] == ["reasoning", "planning", "execution", "evaluation"]
        row, = (await ask(parts, "executions"))["executions"]
        assert (row["id"], row["state"], row["values"], row["node"], row["receipt"]) == (found["candidate"]["id"], "accepted", {"gain": 50}, "3", "c-1")
        assert (await ask(parts, "suggestions"))["suggestions"] == []
    run(tmp_path, check, log=lines.append)
    audits = [json.loads(line) for line in lines if '"audit": "execution"' in line]
    assert [a["state"] for a in audits] == ["sending", "accepted"] and audits[0]["values"] == {"gain": 50}


def test_a_direct_command_is_not_sent_unless_the_file_says_so(tmp_path):
    async def check(parts, lab, model):
        await said(parts, "held-back", "not-an-operation")
        assert not sent(lab) and any(c.get("candidate") for c in cycles(parts))    # a person can still do it
    run(tmp_path, check, stages=direct(operations=[SECOND]))


def commands(*operations, **more):
    return direct(operations=list(operations) or [SECOND], commands=True, **more)


def test_a_listed_command_goes_the_same_way(tmp_path):
    async def check(parts, lab, model):
        found, = await judged(parts)
        assert sent(lab) == [("Demo_set_gain", {"node_id": 3, "gain": 48})]
        assert (found["applied"]["by"], found["applied"]["receipt"], found["outcome"]) == ("orchestrator", "c-2", "success")
        row, = (await ask(parts, "executions"))["executions"]
        assert (row["operation"], row["state"], row["receipt"]) == ("Demo_set_gain", "accepted", "c-2")
    run(tmp_path, check, stages=commands())


def test_a_command_needs_a_limit_for_every_input_too(tmp_path):
    free = {**SECOND, "limits": {}, "values": {}, "when": []}

    async def check(parts, lab, model):
        await said(parts, "held-back", "no-limit")
        assert not sent(lab)
    run(tmp_path, check, stages=commands(free) | {"planning": {**LLM, "operations": [free]}},
        answer=planner(lambda found: {"operation": "o1", "inputs": [48], "purpose": "x", "uncertainty": 0.1}))


@pytest.mark.parametrize("answer, state, reason, noted", [
    ({"status": "rejected", "reason": "gain is\ntoo high" + "!" * 300, "command": {}}, "refused", "rejected", "rejected: gain is too high" + "!" * 184),
    ({"status": "rejected", "reason": None}, "refused", "rejected", "rejected"),
    ({"error": "Controller is stopping"}, "unknown", "controller-error", "controller-error"),
    ({"status": "odd"}, "unknown", "invalid", "invalid"), ({}, "unknown", "invalid", "invalid"), ("sent", "unknown", "invalid", "invalid")])
def test_the_answer_to_a_command_is_read_as_the_controller_means_it(tmp_path, answer, state, reason, noted):
    async def check(parts, lab, model):
        await said(parts, state, reason)
        await later(parts)
        assert len(sent(lab)) == 1
        found = await ask(parts, "executions")
        assert (found["executions"][0]["state"], found["executions"][0]["reason"]) == (state, noted)
        assert found["stopped"] == ("unknown-answer" if state == "unknown" else "failures")
    run(tmp_path, check, stages=commands(), reply=lambda *_: {"success": True, "result": answer})


def test_a_command_with_an_input_that_only_an_operation_may_have_filled_is_not_sent(tmp_path):
    class Odd(Acting):
        def tools(self, app):
            found = super().tools(app)
            kind, schema = found[f"{app}_set_gain"]
            found[f"{app}_set_gain"] = kind, {**schema, "properties": {**schema["properties"], "action": {"type": "string"}}}
            return found

    async def check(parts, lab, model):
        await said(parts, "held-back", "no-limit")
        assert not sent(lab)
    run(tmp_path, check, stages=commands(), lab=Odd())


def test_an_input_without_a_limit_in_the_file_is_not_sent(tmp_path):
    free = {**TUNE, "limits": {}, "values": {}, "when": []}

    def plan(found):
        return {"operation": found["operations"][0]["id"], "inputs": [77], "purpose": "x", "uncertainty": 0.1}

    async def check(parts, lab, model):
        await said(parts, "held-back", "no-limit")
        assert not sent(lab)
    run(tmp_path, check, stages=direct(operations=[free], stages={}) | {"planning": {**LLM, "operations": [free]}}, answer=planner(plan))


@pytest.mark.parametrize("inputs", [[99], ["50"], [None], [50, 1]])
def test_a_model_cannot_leave_the_limits(tmp_path, inputs):
    async def check(parts, lab, model):
        await until(lambda: any(is_plan(m) for m in model.seen))
        await later(parts)
        assert not sent(lab)
    run(tmp_path, check, stages=direct() | {"planning": {**LLM, "operations": [TUNE]}},
        answer=planner(lambda found: {"operation": "o1", "inputs": inputs, "purpose": "x", "uncertainty": 0.1}))


def test_the_model_is_told_that_its_choice_may_be_carried_out(tmp_path):
    async def check(parts, lab, model):
        text = (await until(lambda: [m for m in model.seen if is_plan(m)]))[0]["messages"][0]["content"]
        assert "carried out without" in text and "a person looks at" not in text
    run(tmp_path, check, stages=direct() | {"planning": {**LLM, "operations": [TUNE]}},
        answer=planner(lambda found: {"operation": None, "inputs": [], "purpose": "x", "uncertainty": 0.1}))


# Reviews that are on come first

def test_a_policy_that_says_no_keeps_it_from_being_sent(tmp_path):
    policy = {"enabled": True, "mode": "deterministic", "policies": [{"name": "p", "needs": ["assurance"]}]}

    async def check(parts, lab, model):
        await until(lambda: any(c.get("withheld") for c in cycles(parts)))
        await later(parts)
        assert not sent(lab)
    run(tmp_path, check, stages=direct(stages={"governance": policy}))


def test_with_manual_governance_it_waits_for_the_person(tmp_path):
    async def check(parts, lab, model):
        waiting = await until(lambda: next((c["withheld"]["candidate"] for c in cycles(parts) if c.get("withheld")), None))
        assert not sent(lab)
        assert (await ask(parts, "approve", candidate=waiting))["ok"]
        await until(lambda: sent(lab))
        assert (await judged(parts))[0]["candidate"]["id"] == waiting and len(sent(lab)) == 1
    run(tmp_path, check, stages=direct(stages={"governance": {"enabled": True, "mode": "manual"}}))


def test_a_refusal_that_is_only_marked_for_a_person_still_stops_it(tmp_path):
    marking = {"enabled": True, "mode": "deterministic", "refusal": "mark", "rules": [{"name": "r", "limits": {"gain": {"low": 0, "high": 1}}}]}

    async def check(parts, lab, model):
        await said(parts, "held-back", "not-admitted")
        assert not sent(lab) and any(c.get("candidate") for c in cycles(parts))    # a person can still decide
    run(tmp_path, check, stages=direct(stages={"assurance": marking}))


def test_a_simulation_that_speaks_against_it_stops_it_although_it_is_not_needed(tmp_path):
    from test_orchestrator_twin import twin

    async def check(parts, lab, model):
        await until(lambda: any(s["stage"] == "twin" and s["status"] == "contradicts" for c in cycles(parts) for s in c["stages"]))
        await later(parts)
        assert not sent(lab) and {status for status, _ in carried(parts)} == {"skipped"}
    run(tmp_path, check, stages=direct(operations=[{**TUNE, "values": {"gain": 60}}], stages={"twin": twin()}))


def test_what_an_operator_hands_in_goes_the_same_way(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: cycles(parts))
        assert not (await ask(parts, "suggest", goal="g1", app="Demo", operation="tune_once", values={"gain": 99}))["ok"]
        said = await ask(parts, "suggest", goal="g1", app="Demo", operation="tune_once", values={"gain": 52})
        found, = await judged(parts)
        assert found["candidate"]["id"] == said["candidate"] and sent(lab) == [("Demo_tune_once", {"node_id": 3, "gain": 52})]
    run(tmp_path, check, stages=direct() | {"planning": {"enabled": True, "mode": "manual", "operations": [TUNE]}})


# At most once

@pytest.mark.parametrize("reply", [
    "no JSON", {"success": False, "error": "x"}, {"success": True, "result": {"error": "Timeout waiting for operation"}}, {"success": True, "result": {"unexpected": 1}}])
def test_an_unclear_answer_stops_everything_until_an_operator_has_looked(tmp_path, reply):
    def unclear(lab, name, arguments):
        lab.values[3] = {"gain": 50.0}
        return reply

    async def check(parts, lab, model):
        await until(lambda: [c for c in cycles(parts) if c["execution"] == "unknown"])
        await judged(parts)    # it may have worked, so the readings are looked at all the same
        lab.values[3] = {"gain": 41.0}
        await said(parts, "held-back", "unknown-answer")
        assert len(sent(lab)) == 1 and (await ask(parts, "executions"))["stopped"] == "unknown-answer"
        lab.reply = None
        assert (await ask(parts, "resume"))["ok"]
        await until(lambda: len(sent(lab)) == 2)
    run(tmp_path, check, reply=unclear)


def test_a_lost_connection_is_not_tried_again(tmp_path):
    class Breaking(Acting):
        async def post(self, writer, path, body):
            if json.loads(body)["method"] == "tools/call":
                self.used.append((json.loads(body)["params"]["name"], {}))
                return    # closes without an answer
            await super().post(writer, path, body)

    async def check(parts, lab, model):
        await until(lambda: [c for c in cycles(parts) if c["execution"] == "unknown"])
        await later(parts, 3)
        assert len(sent(lab)) == 1
    run(tmp_path, check, lab=Breaking())


def test_a_slow_answer_counts_as_lost(tmp_path):
    async def slow():
        await asyncio.sleep(2)
        return ACCEPTED

    async def check(parts, lab, model):
        await until(lambda: [c for c in cycles(parts) if c["execution"] == "unknown"])
        await later(parts)
        assert len(sent(lab)) == 1
    run(tmp_path, check, reply=lambda *_: slow(), stages=direct(timeout=0.5))


def test_a_restart_during_a_call_does_not_send_again(tmp_path):
    async def never():
        await asyncio.sleep(60)

    async def first(parts, lab, model):
        await until(lambda: sent(lab))
    run(tmp_path, first, reply=lambda *_: never())

    async def second(parts, lab, model):
        await said(parts, "held-back", "unknown-answer")
        assert not sent(lab) and (await ask(parts, "executions"))["executions"][0]["state"] == "unknown"
    run(tmp_path, second)


def test_a_file_of_a_killed_service_stops_the_next_one(tmp_path):
    """Killed between the note and the answer: the file still says that it is being sent."""
    from agentic_orchestrator.goal_lifecycle.storage import FileStore
    from agentic_orchestrator.runtime.execution import NAMESPACE

    async def first(parts, lab, model):
        await judged(parts)
    run(tmp_path, first)
    store = FileStore(kept(tmp_path)["execution"], name="execution.json", namespace=NAMESPACE)
    with store.transaction():
        doc, = store.read(NAMESPACE)
        doc["entries"][0]["state"] = "sending"
        store.write(NAMESPACE, doc)

    async def second(parts, lab, model):
        await said(parts, "held-back", "unknown-answer")
        assert not sent(lab) and (await ask(parts, "resume"))["ok"]
        await until(lambda: sent(lab))
    run(tmp_path, second)


def test_nothing_is_sent_if_it_cannot_be_written_down(tmp_path):
    async def check(parts, lab, model):
        await judged(parts)
        folder = Path(kept(tmp_path)["execution"])
        (folder / "other").touch()    # the store refuses unknown contents
        lab.values[3] = {"gain": 41.0}
        await until(lambda: ("held-back", "unrecorded") in carried(parts))
        assert len(sent(lab)) == 1
    run(tmp_path, check)


# What stops it

def test_a_failure_stops_it_and_an_operator_resumes(tmp_path):
    def nothing(lab, name, arguments):
        return ACCEPTED

    async def check(parts, lab, model):
        assert (await judged(parts))[0]["outcome"] == "failure"
        await said(parts, "held-back", "failures")
        assert len(sent(lab)) == 1
        lab.reply = None
        assert (await ask(parts, "resume"))["ok"]
        await until(lambda: len(sent(lab)) == 2)
    both = [TUNE, {**TUNE, "values": {"gain": 48}, "purpose": "Another value"}]
    # The rule does not repeat what failed, so a second value is listed.
    run(tmp_path, check, reply=nothing, stages=direct() | {"planning": {**LLM, "operations": both[:1]}},
        answer=planner(lambda found: {"operation": "o1", "inputs": [48], "purpose": "x", "uncertainty": 0.1}))


def test_a_refusal_by_the_app_counts_as_a_failure_and_starts_no_observation(tmp_path):
    async def check(parts, lab, model):
        await said(parts, "refused", "app")
        await said(parts, "held-back", "failures")
        assert len(sent(lab)) == 1 and [o["state"] for o in await outcomes(parts)] == ["cancelled"]
    run(tmp_path, check, reply=lambda *_: {"success": True, "result": {"result": {"status": "refused", "reason": "x"}, "request_id": "r"}})


def test_the_limit_per_hour_holds_also_after_a_restart(tmp_path):
    async def first(parts, lab, model):
        await judged(parts)
        lab.values[3] = {"gain": 41.0}
        await said(parts, "held-back", "too-often")
    run(tmp_path, first, stages=direct(per_hour=1))

    async def second(parts, lab, model):
        await said(parts, "held-back", "too-often")
        assert (await ask(parts, "resume"))["ok"]    # does not lift the limit
        await later(parts)
        assert not sent(lab)
    run(tmp_path, second, stages=direct(per_hour=1))


def test_an_operator_can_stop_it_at_any_time_and_it_stays_stopped(tmp_path):
    async def first(parts, lab, model):
        assert (await ask(parts, "stop"))["stopped"] == "operator:alice"
        await said(parts, "held-back", "stopped")
        assert not sent(lab)
    run(tmp_path, first)

    async def second(parts, lab, model):
        await said(parts, "held-back", "stopped")
        assert not sent(lab)
    run(tmp_path, second)


def test_stop_with_a_suggestion_still_ends_its_observation(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: sent(lab))
        one = await until(lambda: next((c["candidate"]["id"] for c in cycles(parts) if c["execution"] == "accepted"), None))
        assert (await ask(parts, "stop", candidate=one))["state"] == "cancelled"
        assert (await ask(parts, "executions"))["stopped"] is None
    run(tmp_path, check, stages=direct(window=30))


def test_a_goal_that_is_withdrawn_during_the_checks_ends_it(tmp_path):
    class Withdrawing(Acting):
        async def post(self, writer, path, body):
            if json.loads(body)["method"] == "tools/list" and self.parts:
                await ask(self.parts, "cancel", goal="g1", revision=2, request_id="r9")
            await super().post(writer, path, body)
    lab = Withdrawing()
    lab.parts = None

    async def check(parts, lab, model):
        lab.parts = parts
        await until(lambda: any(s["stage"] == "execution" for c in cycles(parts) for s in c["stages"]))
        assert not sent(lab)
    run(tmp_path, check, lab=lab)


def test_a_tool_that_changed_meanwhile_is_not_called(tmp_path):
    class Changing(Acting):
        async def post(self, writer, path, body):
            message = json.loads(body)
            if message["method"] == "tools/list":
                found = {n: dict(s) for n, (_, s) in self.tools("Demo").items()}
                found["Demo_tune_once"]["description"] = "now something else"
                return await self._reply(writer, {"jsonrpc": "2.0", "id": message["id"], "result": {
                    "tools": [{"name": n, "description": "", "inputSchema": s} for n, s in found.items()]}})
            await super().post(writer, path, body)

    async def check(parts, lab, model):
        await said(parts, "held-back", "changed-tool")
        assert not sent(lab)
    run(tmp_path, check, lab=Changing())


# Several rounds

def test_it_goes_on_by_itself_and_learns_from_what_was_measured(tmp_path):
    """The DUMMY model halves the distance: every choice uses the outcome of the last one."""
    told = []

    def plan(found):
        told.append([(o["values"]["gain"], o["outcome"]) for o in found.get("outcomes", [])])
        last = found["outcomes"][0]["values"]["gain"] if found.get("outcomes") else 12
        return {"operation": "o1", "inputs": [min(60, last + 14)], "purpose": "x", "uncertainty": 0.2}

    async def check(parts, lab, model):
        rows = await judged(parts, 3)
        assert [a["gain"] for _, a in sent(lab)] == [26, 40, 54]
        assert [o["outcome"] for o in rows] == ["success", "failure", "failure"] and {o["applied"]["by"] for o in rows} == {"orchestrator"}
        assert told[2] == [(40, "failure"), (26, "failure")]
        await until(lambda: "achieved" in parts["loop"].status()["resting"].values())
        assert len(sent(lab)) == 3
    run(tmp_path, check, stages=direct(stop_after_failures=3) | {"planning": {**LLM, "operations": [TUNE]}},
        answer=planner(plan), limits=["gain >= 45"])


def test_what_worked_is_not_repeated_while_it_holds(tmp_path):
    async def check(parts, lab, model):
        await judged(parts)
        await said(parts, "held-back", "still-holds")
        assert len(sent(lab)) == 1
        lab.values[3] = {"gain": 41.0}
        await until(lambda: len(sent(lab)) == 2)
    run(tmp_path, check, stages=direct() | {"planning": {**LLM, "operations": [TUNE]}},
        answer=planner(lambda found: {"operation": "o1", "inputs": [50], "purpose": "x", "uncertainty": 0.1}))


def test_one_time_fields_of_an_app_are_filled(tmp_path):
    class OneShot(Acting):
        def tools(self, app):
            found = super().tools(app)
            kind, schema = found[f"{app}_tune_once"]
            more = {"action": {"type": "string"}, "expires_at": {"type": "number"}}
            found[f"{app}_tune_once"] = kind, {**schema, "properties": schema["properties"] | more, "required": schema["required"] + list(more)}
            return found

    async def check(parts, lab, model):
        found, = await judged(parts)
        (_, used), = sent(lab)
        assert used["action"] == found["candidate"]["id"]
        assert found["applied"]["at"] < used["expires_at"] <= found["candidate"]["valid_until"]
    run(tmp_path, check, lab=OneShot())


# The file

def settings(tmp_path, stages, **more):
    lab = McpLab()
    lab.origin = "http://127.0.0.1:1"
    doc = lab_settings(lab, tmp_path) | {"persistence": kept(tmp_path), **more}
    doc["controllers"][0]["metrics"] = [GAIN]
    return doc | {"stages": {"reasoner": RULE, **stages}}


@pytest.mark.parametrize("change, wrong", [
    (lambda d: d["stages"].pop("evaluation"), "stages.execution.mode"),
    (lambda d: d["stages"].pop("planning"), "needs stages.planning"),
    (lambda d: d["persistence"].pop("execution"), "persistence.execution"),
    (lambda d: d["persistence"].pop("outcomes"), "persistence.outcomes"),
    (lambda d: d["stages"].pop("execution"), "persistence.execution"),
    (lambda d: d["stages"]["execution"].update(mode="llm"), "stages.execution.mode"),
    (lambda d: d["stages"]["execution"].update(socket="/run/x.sock"), "stages.execution.socket"),
    (lambda d: d["stages"].update(intent={"enabled": True, "mode": "deterministic", "activation": "automatic"}), "stages.intent.activation")])
def test_a_file_that_cannot_work_is_refused(tmp_path, change, wrong):
    doc = settings(tmp_path, direct())
    Experiment(resolve.settings(doc))
    change(doc)
    with pytest.raises(Invalid) as found:
        Experiment(resolve.settings(doc))
    assert wrong in str(found.value)


def test_the_check_and_the_status_show_what_may_be_carried_out(tmp_path):
    doc = settings(tmp_path, direct(per_hour=4))
    plan = Experiment(resolve.settings(doc)).plan()
    assert plan["execution"] == {"mode": "direct", "per_hour": 4, "stop_after_failures": 1, "commands": False, "operations": [
        {"operation": "Demo_tune_once", "nodes": ["3", "8"], "limits": {"gain": [10, 60]}}]}
    experiment = Experiment(resolve.settings(doc))
    parts = experiment.build()
    assert experiment.about(parts)["execution"] == {"mode": "direct", "stopped": None, "left_this_hour": 4}


def test_a_damaged_record_stops_the_start(tmp_path):
    place = Path(kept(tmp_path)["execution"])
    (place / "execution.json").write_text("{}")
    with pytest.raises(ValueError):
        Experiment(resolve.settings(settings(tmp_path, direct()))).build()


# The guard

def test_with_the_guard_the_orchestrator_only_hands_over(tmp_path):
    """The real guard takes the request, an operator approves it, and only the guard calls the app."""
    import hashlib
    import tempfile
    import time
    sys.path.insert(0, str(ROOT / "agentic_orchestrator/guarded"))
    import guard as g
    sockets = Path(tempfile.mkdtemp(prefix="aic"))
    lab = type("OneShot", (Acting,), {})()
    base = McpLab.tools

    def tools(app):
        found = base(lab, app)
        kind, schema = found[f"{app}_tune_once"]
        more = {"action": {"type": "string"}, "expires_at": {"type": "number"}}
        found[f"{app}_tune_once"] = kind, {**schema, "properties": schema["properties"] | more, "required": schema["required"] + list(more)}
        return found
    lab.tools = tools
    guarding = {"enabled": True, "mode": "guard", "socket": str(sockets / "actions.sock"),
                "actions": [{"name": "tune-3", "operation": "Demo_tune_once", "node": 3}]}

    async def check(parts, lab, model):
        row = await until(lambda: next((s for c in cycles(parts) for s in c["stages"] if s["stage"] == "execution" and s["status"] == "handed-over"), None))
        request = row["request"]
        config = g.Config({
            "version": 1, "environment": {"type": "synthetic", "id": "experiment"}, "controller": lab.origin,
            "orchestrator": guarding["socket"], "assurance": str(sockets / "none.sock"), "window": 3,
            "approvers": [{"name": "bob", "token_sha256": hashlib.sha256(b"b" * 40).hexdigest(), "actions": ["tune-3"]}],
            "actions": [{"name": "tune-3", "app": "Demo", "operation": "tune_once", "node": 3, "resource": "node:lab:3",
                         "parameters": {"gain": {"low": 0, "high": 60}}, "readings": {"gain": {"field": "gain", "unit": "dB"}}}]})
        (tmp_path / "ledger").mkdir()
        g.Ledger.create(tmp_path / "ledger")

        def reviewer(path, message, timeout=2):
            if path != str(sockets / "none.sock"):
                return g.ask(path, message, timeout)
            return {"schema": "assurance-verdict/1", "candidate": message["candidate"]["id"], "verdict": "admit"}
        guard = g.Guard(config, g.Ledger(tmp_path / "ledger"), asking=reviewer, log=lambda line: None)

        async def tell(**request):
            line = json.dumps({"version": 1, "token": "b" * 40, "request": request}).encode()
            return (await asyncio.to_thread(guard.handle, line))[0]
        target = (await tell(action="resolve", name="tune-3"))["target"]
        assert (await tell(action="approve", request=request, target=target, expires_at=time.time() + 60))["ok"]
        assert not sent(lab)
        await later(parts)    # the request stays valid while the same is suggested
        # The guard sends over REST, so its own way of asking the controller is watched here.
        calls = []
        guard._controller.operation = lambda app, tool, parameters: True
        guard._controller.observations = lambda app, node, after=0: {"instance": "i", "now": time.time(), "next": 1, "rows": [
            {"seq": 1, "node": 3, "values": {"gain": 41.0}, "sent_at": time.time(), "received_at": time.time(), "stale": False}]}
        guard._controller.submit = lambda tool, arguments: calls.append((tool, arguments)) or {"result": {"result": {"status": "queued", "command": "c-1"}}}
        guard._controller.receipt = lambda app, command: None
        assert (await tell(action="run", id=request["id"]))["ok"]
        await until(lambda: calls)
        assert calls[0][0] == "Demo_tune_once" and calls[0][1]["gain"] == 50 and not sent(lab)
        assert (await ask(parts, "applied", candidate=row["candidate"], receipt="c-1"))["ok"]
        guard.close()
        assert {c["execution"] for c in cycles(parts)} == {"none"} and not (await ask(parts, "executions"))["ok"]
        assert (await ask(parts, "cancel", goal="g1", revision=2, request_id="r9"))["ok"]
        assert await asyncio.to_thread(g.ask, guarding["socket"], {"schema": "action-confirm/1", "id": request["id"]}) is None
    session(tmp_path, check, stages=on(operations=[TUNE], window=5, execution=guarding), lab=lab)


@pytest.mark.parametrize("change, wrong", [
    ({"commands": True}, "stages.execution.commands"), ({"socket": None}, "stages.execution.socket"), ({"actions": []}, "stages.execution.actions"),
    ({"actions": [{"name": "a", "operation": "Demo_other", "node": 3}]}, "stages.execution.actions[0].operation"),
    ({"actions": [{"name": "a", "operation": "Demo_tune_once", "node": 5}]}, "stages.execution.actions[0].node")])
def test_the_guard_needs_its_socket_and_the_names_of_its_actions(tmp_path, change, wrong):
    guarding = {"enabled": True, "mode": "guard", "socket": "/run/actions/actions.sock", "actions": [{"name": "a", "operation": "Demo_tune_once", "node": 3}]}
    doc = settings(tmp_path, on(operations=[TUNE], execution=guarding))
    del doc["persistence"]["execution"]
    Experiment(resolve.settings(doc))
    doc["stages"]["execution"] |= change
    with pytest.raises(Invalid) as found:
        Experiment(resolve.settings(doc))
    assert wrong in str(found.value)


def test_a_guard_that_is_missing_never_makes_the_orchestrator_act(tmp_path):
    import tempfile
    guarding = {"enabled": True, "mode": "guard", "socket": tempfile.mkdtemp(prefix="aic") + "/a.sock",
                "actions": [{"name": "tune-3", "operation": "Demo_tune_once", "node": 3}]}

    async def check(parts, lab, model):
        await said(parts, "held-back", "not-an-operation")    # this one does not check actions itself, as the guard needs
        await later(parts, 3)
        assert not sent(lab)
    session(tmp_path, check, stages=on(operations=[TUNE], execution=guarding), lab=Acting())
