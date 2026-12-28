"""The complete read-only and shadow workflow, from an operator's draft to a recorded outcome. DUMMY data only."""

import asyncio
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from itertools import count, product
import json
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import uuid

import pytest

from agentic_orchestrator.assurance import shadow_review
from agentic_orchestrator.dummy_twin import server as twin_server
from agentic_orchestrator.goal_lifecycle.goals import GoalBook, Proposal
from agentic_orchestrator.goal_lifecycle.storage import FileStore
from agentic_orchestrator.reasoning.reasoner import Provider, ProviderRegistry
from agentic_orchestrator.retrieval.journal import NAMESPACE, Journal
from agentic_orchestrator.runtime.coordinator import configure
from agentic_orchestrator.shadow_example.prepare import coordinator, prepare
from test_chat_completions import later
from test_consultants import Fake, sims, skill
from test_coordinator import Controller, eventually, inspect
from test_decision_records import POLICY, Local
from test_operator_intake import client, launch
from test_reasoning import START

ROOT = Path(__file__).resolve().parents[2]
GUIDE = (ROOT / "agentic_orchestrator/SHADOW.md").read_text()
FEEDBACK = ROOT / "agentic_orchestrator/shadow_example/feedback.py"
GOAL = {"action": "draft", "goal": "goal-1", "request_id": "r1", "environment": "lab", "resource": "node:3",
        "text": "Keep the gain steady", "constraints": [], "priority": 10, "budget": 50, "freshness_seconds": 60}
ACTIVATE = {"action": "activate", "goal": "goal-1", "request_id": "r2", "revision": 1}
PARTS = {"reasoning": "advice", "twins": "notes", "assurance": "decision", "journal": "run"}
FAST = {"pause": 0.1, "gap": 0.05, "poll": 0.1, "retry": 0.1}


class Stack:
    """The files from prepare.py and the three parts as separate processes."""

    def __init__(self, tmp, origin=None, change=None, helpers=("twin", "reviewer")):
        self.tmp, self.root, self.helpers, self.logs = tmp, tmp / "shadow", {}, []
        prepare(self.root, origin)
        self.token = (self.root / "alice.token").read_text().strip()
        for name in ("state", "journal"):
            (tmp / name).mkdir()
        self.paths = {"twin": tmp / "t.sock", "reviewer": tmp / "a.sock"}
        document = json.loads((self.root / "config/coordinator.json").read_text())
        document["limits"] = FAST
        document["policies"]["trigger"]["options"]["every"] = 0.3
        document["twins"][0]["options"]["path"] = str(self.paths["twin"])
        document["assurance"]["options"]["path"] = str(self.paths["reviewer"])
        document["journal"]["path"] = str(tmp / "journal")
        self.document = document
        if change:
            change(document)
        for name in helpers:
            self.help(name)
        self.start()

    def help(self, name):
        script, first = {"twin": (twin_server, []), "reviewer": (shadow_review, [self.root / "rules/rules.json"])}[name]
        self.helpers[name] = subprocess.Popen(
            [sys.executable, "-I", "-S", script.__file__, *first, self.paths[name], "--any-network"],
            stdout=subprocess.PIPE, text=True)
        assert "ready" in self.helpers[name].stdout.readline()

    def lose(self, name, how=signal.SIGKILL):
        process = self.helpers.pop(name)
        process.send_signal(how)
        code = process.wait(5)
        process.stdout.close()
        return code

    def start(self):
        path = self.root / "config/coordinator.json"
        path.write_text(json.dumps(self.document))
        self.service = launch(self.tmp, AGENTIC_INSPECTION="true", AGENTIC_COORDINATOR=str(path),
                              AGENTIC_GOAL_INTAKE=str(self.root / "config/operators.json"),
                              AGENTIC_ORCHESTRATOR_STORE=str(self.tmp / "state"))

    def stop(self):
        began = time.monotonic()
        self.service.terminate()
        out, err = self.service.communicate(timeout=10)
        assert (self.service.returncode, err) == (0, "") and time.monotonic() - began < 5
        self.logs += [json.loads(line) for line in out.splitlines() if line.startswith("{")]
        assert GOAL["text"] not in out and self.token not in out
        return out

    def ask(self, request):
        code, reply = client(self.service, request, self.token)
        assert code == 0, reply
        return reply

    def goal(self):
        assert self.ask({**GOAL, "expires_at": later()})["state"] == "draft"
        assert self.ask(ACTIVATE)["state"] == "active"

    @property
    def reviews(self):
        return inspect(self.service)["reviews"]

    def result(self, check=lambda r: True, reason="proposed", after=0):
        return eventually(lambda: [r for r in self.reviews["results"]
                                   if r["reason"] == reason and r["at"] > after and check(r)], 10)[-1]

    def feedback(self):
        done = subprocess.run([sys.executable, FEEDBACK, self.root / "config/coordinator.json"], capture_output=True,
                              text=True, timeout=20, env={"PYTHONPATH": str(ROOT)})
        assert (done.returncode, done.stderr) == (0, "")
        return [tuple(line.split()) for line in done.stdout.splitlines()]

    def runs(self):
        store = FileStore(self.tmp / "journal", name="journal.json", namespace=NAMESPACE)
        return {r["run"]["run"]: r for r in json.loads(Journal(store).export())["runs"]}


@pytest.fixture
def stack(tmp_path):
    made = []

    def make(**options):
        made.append(Stack(tmp_path, **options))
        return made[-1]
    yield make
    for item in made:
        if item.service.poll() is None:
            item.stop()
        for name in list(item.helpers):
            assert item.lose(name, signal.SIGTERM) == 0


def test_one_review_can_be_followed_from_the_draft_to_the_outcome(stack):
    s = stack()
    assert s.ask({**GOAL, "expires_at": later()})["state"] == "draft"
    time.sleep(0.4)
    assert s.reviews["results"] == []  # a draft is never reviewed
    assert s.ask(ACTIVATE)["state"] == "active"
    row = s.result()
    record = row["decision"]
    candidate = record["candidate"]
    assert (row["goal"], row["revision"]) == ("goal-1", 2) == (candidate["goal"], candidate["revision"])
    assert len(row["evidence"]) == 1 and [e[0] for e in candidate["evidence"]] == row["evidence"]
    assert (row["advice"]["provider"], row["advice"]["cited"]) == ("mock", row["evidence"])
    note, = row["notes"]
    assert (note["reason"], note["authorized"]) == ("noted", False)
    assert note["details"]["simulated"] is True and note["details"]["evidence"] == row["evidence"]
    assert note["details"]["predicted"]["score"]["value"] == 10
    assert (record["verdict"], record["reason"], record["authorized"]) == ("admit", "shadow-only", False)
    assert row["run"] == candidate["id"]
    entry = s.runs()[row["run"]]
    assert entry["state"] == "unknown" and entry["receipt"] is None  # admission is no outcome
    assert (entry["run"]["goal"], entry["run"]["verdict"], entry["run"]["evidence"]) == ("goal-1", "admit", row["evidence"])
    given = {run: (ref, reason) for run, ref, reason in s.feedback()}
    assert given[row["run"]][1] == "accepted"
    entry = s.runs()[row["run"]]
    assert entry["state"] == "satisfied" and entry["seen"][0]["ref"] == given[row["run"]][0] not in row["evidence"]
    assert s.reviews["journal"]["states"]["satisfied"] >= 1  # the running service sees it too
    snapshot = inspect(s.service)
    assert snapshot["mode"] == "observe-only" and snapshot["recommendation"] is None
    s.stop()
    logged, = [r for r in s.logs if r.get("run") == row["run"]]
    assert logged["evidence"] == row["evidence"] and logged["decision"]["candidate"]["id"] == row["run"]
    intake = [(r["action"], r["goal"]) for r in s.logs if r["audit"] != "review"]
    assert intake == [("draft", "goal-1"), ("activate", "goal-1")]


@pytest.mark.parametrize("on", list(product((False, True), repeat=4)), ids=lambda on: "".join("01"[x] for x in on))
def test_every_combination_of_parts_works(stack, on):
    chosen = {name for name, used in zip(PARTS, on) if used}

    def change(document):
        for name in PARTS.keys() - chosen:
            del document[name]
    s = stack(change=change, helpers=[h for h, part in (("twin", "twins"), ("reviewer", "assurance")) if part in chosen])
    s.goal()
    row = s.result()
    assert {name for name, field in PARTS.items() if field in row} == chosen
    if "assurance" in chosen:
        assert row["decision"]["verdict"] == "admit"
    if "twins" in chosen:
        assert row["notes"][0]["reason"] == "noted"
    assert bool(list((s.tmp / "journal").iterdir())) == ("journal" in chosen)


def test_lost_parts_are_reported_and_come_back_without_a_restart(stack):
    s = stack()
    s.goal()
    s.result()
    assert s.lose("twin") == -signal.SIGKILL
    row = s.result(after=time.time() + 0.2)
    assert row["notes"][0]["reason"] == "unavailable" and row["decision"]["verdict"] == "admit"
    s.lose("reviewer")
    row = s.result(after=time.time() + 0.2)
    assert (row["decision"]["verdict"], row["decision"]["authorized"]) == ("abstain", False)
    assert s.runs()[row["run"]]["run"]["verdict"] == "abstain"
    s.help("twin")
    s.help("reviewer")
    row = s.result(lambda r: r["decision"]["verdict"] == "admit", after=time.time())
    assert row["notes"][0]["reason"] == "noted"


def test_off_on_and_restart_keep_goals_and_history_but_no_result(stack):
    s = stack()
    s.goal()
    first = s.result()["run"]
    s.stop()
    s.start()  # a plain restart
    assert s.result()["run"] != first and first in s.runs()
    s.stop()
    document = s.document
    s.document = {k: v for k, v in document.items() if k not in PARTS}
    kept = len(s.runs())
    s.start()  # everything optional is off
    assert not PARTS.values() & s.result().keys()
    s.stop()
    assert len(s.runs()) == kept
    s.document = document
    s.start()  # and on again
    assert s.result()["decision"]["verdict"] == "admit" and len(s.runs()) > kept
    s.ask({"action": "revoke", "goal": "goal-1", "request_id": "r3", "revision": 2})
    s.stop()
    s.start()
    time.sleep(0.5)
    assert s.reviews["results"] == []  # a restart brings no withdrawn goal back


def test_missing_data_asks_for_a_reading_and_records_no_decision(stack):
    def change(document):
        document["sources"][0]["options"]["values"] = [{"metric": "gain", "node": "3", "absent": "unavailable"}]
    s = stack(change=change)
    s.goal()
    row = s.result(reason="observe")
    assert row["evidence"] == [] and row["missing"] and not PARTS.values() & row.keys()
    assert s.runs() == {} and s.feedback() == []


def test_a_value_outside_the_reviewers_limits_is_denied(stack):
    def change(document):
        document["sources"][0]["options"]["values"][0]["value"] = 51
    s = stack(change=change)
    s.goal()
    row = s.result()
    assert (row["decision"]["verdict"], row["decision"]["reason"]) == ("deny", "outside-limits")
    assert row["notes"][0]["reason"] != "noted"  # also outside the twin's range
    s.feedback()
    assert s.runs()[row["run"]]["state"] == "failed"


def test_with_a_controller_it_only_reads(stack, monkeypatch):
    class Export(Controller):
        requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Export)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def change(document):
        document["sources"][0]["options"]["fields"]["gain"] = "gain"
        document["sources"][0]["source"]["resources"][0]["app"] = "A"
    try:
        s = stack(origin=f"http://127.0.0.1:{server.server_port}", change=change)
        s.goal()
        row = s.result()
        assert row["decision"]["verdict"] == "admit" and row["notes"][0]["reason"] == "noted"
        assert "accepted" in {reason for *_, reason in s.feedback()}
        assert s.runs()[row["run"]]["state"] == "satisfied"
        s.stop()
    finally:
        server.shutdown()
        server.server_close()
    assert set(Export.requests) == {("GET", "/observations")}


# In one process, with a fixed clock

class Fails(Provider):
    async def complete(self, request):
        raise OSError("down")


def replay(tmp_path, monkeypatch, provider="mock", value=8):
    """One review with fixed time and IDs, a skill beside the twin and the real reviewer. Return all that it recorded."""
    ids, lines, clock, now = count(1), [], [START], lambda: clock[0]
    monkeypatch.setattr(uuid, "uuid4", lambda: SimpleNamespace(hex=f"id{next(ids)}"))
    document = json.loads(json.dumps(coordinator()).replace("node:3", "x"))
    document["limits"] = {**FAST, "poll": 30}  # one reading
    document["sources"][0]["options"]["values"][0]["value"] = value
    document["reasoning"]["provider"]["name"] = provider
    document["assurance"] = {"type": "local"}
    del document["journal"]["path"], document["twins"]
    providers = ProviderRegistry()
    providers.register("fails", Fails)
    date = lambda: datetime.fromtimestamp(clock[0], timezone.utc)  # noqa: E731
    book = GoalBook(date, {"alice": ("operator", {("lab", "x")})})
    book.create("alice", Proposal("g", "alice", "operator", "lab", "x", "Private words", (), 1, 5, 60, date(),
                                  date() + timedelta(hours=1), POLICY, "c", "l", "active"), "create")
    loop = configure(document, book, clock=now, log=lines.append, providers=providers,
                     consultants={"skill": skill(tmp_path)[0], **sims(Fake(), environment_id="lab")},
                     assurance={"local": lambda: Local(clock=now)})

    async def once():
        task = asyncio.create_task(loop.run())
        try:
            while not any(r["reason"] == "proposed" for r in loop.status()["results"]):
                assert not task.done()
                await asyncio.sleep(0.01)
        finally:
            task.cancel()
            await asyncio.wait({task}, timeout=3)
    asyncio.run(asyncio.wait_for(once(), 10))
    return loop.status()["results"], lines


def test_a_replay_with_the_same_input_records_the_same(tmp_path, monkeypatch):
    results, lines = replay(tmp_path, monkeypatch)
    assert (results, lines) == replay(tmp_path, monkeypatch)
    row = results[-1]
    notes = {n["name"]: n for n in row["notes"]}
    assert notes["skill"]["details"]["outputs"] == [{"review": True}] and notes["skill"]["details"]["approval"] == "pending"
    assert notes["sim"]["details"]["predicted"]["score"]["value"] == 16
    assert all(n["details"]["evidence"] == row["evidence"] for n in notes.values())
    assert len(row["evidence"]) == 1 and row["evidence"][0].startswith("id")
    assert row["decision"]["verdict"] == "admit" and row["run"] == row["decision"]["candidate"]["id"]
    other = replay(tmp_path, monkeypatch, value=9)[0][-1]
    assert other["run"] != row["run"]  # the ID covers the reading, not only its name
    assert "Private" not in "".join(lines)


def test_a_failed_provider_leads_to_the_fallback(tmp_path, monkeypatch):
    row = replay(tmp_path, monkeypatch, provider="fails")[0][-1]
    assert (row["advice"]["provider"], [name for name, _ in row["advice"]["tried"]]) == (
        "deterministic", ["fails", "deterministic"])
    assert row["decision"]["verdict"] == "admit" and row["decision"]["authorized"] is False


# The files, the guide and the defaults

def test_prepare_writes_new_files_only_and_protects_the_token(tmp_path):
    root = tmp_path / "shadow"
    prepare(root)
    token = root / "alice.token"
    modes = {str(p.relative_to(root)): stat.S_IMODE(p.stat().st_mode) for p in root.rglob("*")}
    assert modes == {"config": 0o755, "rules": 0o755, "alice.token": 0o600, "config/coordinator.json": 0o644,
                     "config/operators.json": 0o644, "rules/rules.json": 0o644}
    assert not any(token.read_text().strip() in p.read_text() for p in root.rglob("*.json"))
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    with pytest.raises(FileExistsError):
        prepare(root)
    assert before == {p: p.read_bytes() for p in before}
    prepare(tmp_path / "other")
    assert (tmp_path / "other/alice.token").read_text() != token.read_text()


def test_feedback_keeps_the_limits_of_the_service(stack):
    def change(document):
        document["journal"]["runs"] = 2
    s = stack(change=change)
    s.goal()
    eventually(lambda: s.reviews["counts"].get("proposed", 0) >= 3, 10)
    s.stop()
    s.document["journal"]["runs"] = 300
    s.start()
    eventually(lambda: s.reviews["counts"].get("proposed", 0) >= 1, 10)
    s.stop()
    s.feedback()
    store = FileStore(s.tmp / "journal", name="journal.json", namespace=NAMESPACE)
    payload, = store.read(NAMESPACE)
    first = next(r for r in payload["runs"] if r["seen"])
    payload["runs"] = [{**first, "run": {**first["run"], "run": f"r{n}"}} for n in range(300)]
    store.write(NAMESPACE, payload)
    s.feedback()
    assert len(json.loads(store.path.read_text())["payload"]["runs"]) == 300


def test_feedback_waits_without_a_reading_and_judges_a_run_once(stack):
    s = stack()
    s.goal()
    s.result()
    s.stop()
    path = s.root / "config/coordinator.json"
    absent = json.loads(path.read_text())
    good = path.read_text()
    absent["sources"][0]["options"]["values"] = [{"metric": "gain", "node": "3", "absent": "unavailable"}]
    path.write_text(json.dumps(absent))
    assert s.feedback() == []
    path.write_text(good)
    assert {reason for *_, reason in s.feedback()} == {"accepted"}
    assert s.feedback() == []


def test_the_controller_variant_names_the_stock_node_and_app():
    source = coordinator("http://aic_server:8000")["sources"][0]
    assert source["type"] == "rest" and source["options"]["origin"] == "http://aic_server:8000"
    place, = source["source"]["resources"]
    app = (ROOT / "control_applications/control_application_v2_example/aic_app.py").read_text()
    assert place["app"] == "NetworkApp1" and '@aic_app(name="NetworkApp1")' in app and source["options"]["fields"]["gain"] in app
    assert place["node"] in GUIDE and place["app"] in GUIDE


def test_the_guide_matches_the_files():
    run_it = GUIDE[GUIDE.index("## Run it"):]
    named = re.search(r"COMPOSE_FILE=(\S+)", run_it)[1].split(":")
    assert len(named) == 5 and all((ROOT / name).is_file() for name in named)
    assert all((ROOT / name).is_file() for name in re.findall(r"agentic_orchestrator/shadow_example/\w+\.py", GUIDE))
    requests = [json.loads(text) for text in re.findall(r"<<'JSON'\n(.*?)JSON", run_it, re.S)]
    assert [(r["action"], r["goal"]) for r in requests] == [("draft", "goal-1"), ("activate", "goal-1")]
    document = coordinator()
    fields = re.findall(r"^\| \w+ \| `([a-z]+)` \|", GUIDE, re.M)
    assert set(fields) == PARTS.keys() <= document.keys()
    diagram = re.search(r"```mermaid\n(.*?)```", GUIDE, re.S)[1]
    assert not re.search(r"(-->|->)\s*(export|controller)\b", diagram)  # nothing points at the controller
    readme = (ROOT / "agentic_orchestrator/README.md").read_text()
    for link in re.findall(r"README\.md#([\w-]+)", GUIDE):
        assert link in {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in re.findall(r"^#+ (.+)$", readme, re.M)}


def test_nothing_of_the_example_is_part_of_the_default_service():
    for name in ("Dockerfile", "main.py", "compose.yaml", "compose.persistence.yaml"):
        assert "shadow" not in (ROOT / "agentic_orchestrator" / name).read_text()
    stock = (ROOT / "docker-compose.yml").read_text()
    assert "agentic" not in stock.lower() and "shadow" not in stock.lower()
    code = """if 1:
        import os, sys, threading
        os.environ.clear()
        from agentic_orchestrator.runtime import service
        optional = ("shadow", "assurance", "twin", "journal", "feedback", "decisions", "coordinator", "consult",
                    "reasoning", "chat", "observation.metrics", "observation.sources", "observation.rest")
        assert not [m for m in sys.modules if m.startswith("agentic_orchestrator.") and any(o in m for o in optional)]
        assert threading.active_count() == 1
        """
    assert subprocess.run([sys.executable, "-S", "-c", code], cwd=ROOT, timeout=30).returncode == 0
