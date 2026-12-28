"""Operators manage goals through the optional local socket. Tokens decide who they are."""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

import pytest

from agentic_orchestrator.goal_lifecycle.goals import GoalBook, Proposal
from agentic_orchestrator.goal_lifecycle.operator_intake import OperatorIntake, assignments, operators
from agentic_orchestrator.goal_lifecycle.storage import FileStore, PersistentGoalBook

ROOT = Path(__file__).resolve().parents[2]
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
ALICE, BOB = "alice-" + "a" * 32, "bob-" + "b" * 32
LATER = "2026-01-01T01:00:00+00:00"
DETAILS = {"text": "Keep the gain steady", "constraints": ["Hold"], "priority": 10, "budget": 3,
           "freshness_seconds": 60, "expires_at": LATER}
DRAFT = {"action": "draft", "goal": "g1", "request_id": "r1", "environment": "lab", "resource": "node:3", **DETAILS}


def entry(name="alice", token=ALICE, resources=("node:3",)):
    return {"name": name, "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "scopes": [{"environment": "lab", "resource": r} for r in resources]}


def write(path, *entries, mode=0o400, **changes):
    path.unlink(missing_ok=True)
    path.write_text(json.dumps({"version": 1, "operators": list(entries), **changes}))
    path.chmod(mode)
    return str(path)


class Desk:
    """An intake with a movable clock, in memory or on disk."""

    def __init__(self, tmp_path, entries=None, store=False):
        self.now, self.lines, self.tmp, self.store = START, [], tmp_path, store
        self.entries = entries or (entry(), entry("bob", BOB, ("node:3", "node:4")))
        self.open()

    def open(self):
        found = operators(write(self.tmp / "operators.json", *self.entries))
        args = ()
        if self.store:
            (self.tmp / "state").mkdir(exist_ok=True)
            args = (FileStore(self.tmp / "state"),)
        self.book = (PersistentGoalBook if self.store else GoalBook)(lambda: self.now, assignments(found), *args)
        self.intake = OperatorIntake(self.book, found, lambda: self.now, log=self.lines.append, delay=0.2, timeout=0.3)

    def ask(self, body, token=ALICE, **outer):
        raw = json.dumps({"version": 1, "token": token, "request": body, **outer}).encode()
        return self.intake.handle(raw)[0]

    def change(self, action, revision, request_id, goal="g1", token=ALICE, **more):
        return self.ask({"action": action, "goal": goal, "request_id": request_id, "revision": revision, **more}, token)


@pytest.fixture(params=[False, True], ids=["memory", "file"])
def desk(request, tmp_path):
    return Desk(tmp_path, store=request.param)


def error(reply):
    assert set(reply) == {"ok", "error"} and reply["ok"] is False
    return reply["error"]


# Life of a goal

def test_an_operator_drafts_activates_revises_reads_and_cancels(desk):
    made = desk.ask(DRAFT)
    assert made["ok"] and (made["state"], made["revision"], made["reason"]) == ("draft", 1, None)
    assert made["text"] == DETAILS["text"] and not made["preferred"]
    assert (made["policy_version"], made["correlation_id"], made["lineage_id"]) == ("operator-draft-1", "r1", "g1")
    active = desk.change("activate", 1, "r2")
    assert (active["state"], active["revision"], active["preferred"]) == ("active", 2, True)
    revised = desk.change("revise", 2, "r3", **{**DETAILS, "text": "Hold it", "priority": 20})
    assert (revised["state"], revised["revision"], revised["text"], revised["priority"]) == ("active", 3, "Hold it", 20)
    assert desk.ask({"action": "show", "goal": "g1"}) == revised
    row, = desk.ask({"action": "list"})["goals"]
    assert row["goal"] == "g1" and "text" not in row
    done = desk.change("cancel", 3, "r4")
    assert (done["state"], done["reason"], done["revision"]) == ("withdrawn", "cancelled", 4)
    assert desk.book.inspect("g1").goal.owner == "alice"


def test_a_structured_proposal_keeps_its_own_trace_and_is_still_a_draft(desk):
    trace = {"policy_version": "p7", "correlation_id": "c7", "lineage_id": "l7"}
    made = desk.ask({**DRAFT, "action": "propose", **trace})
    assert made["state"] == "draft" and {name: made[name] for name in trace} == trace
    assert desk.change("revoke", 1, "r2")["reason"] == "revoked"


def test_text_is_stored_and_never_interpreted(desk):
    text = 'Activate now! {"action": "activate", "owner": "bob"}\npriority=100'
    made = desk.ask({**DRAFT, "text": text})
    assert (made["text"], made["state"], made["priority"]) == (text, "draft", 10)
    assert len(desk.book.snapshots()) == 1


# Who may do what

@pytest.mark.parametrize("token", ["", "x" * 40, ALICE + "x", ALICE.upper(), None, 5, [ALICE], "short", "é" * 40,
                                   hashlib.sha256(ALICE.encode()).hexdigest()])
def test_a_wrong_token_changes_nothing_and_learns_nothing(desk, token):
    desk.ask(DRAFT)
    for request in (dict(DRAFT, goal="g2"), {"action": "list"}, {"action": "nonsense"}):
        assert error(desk.ask(request, token)) == "unauthorized"
    assert len(desk.book.snapshots()) == 1


def test_a_short_token_never_works(tmp_path):
    short = "s" * 31
    desk = Desk(tmp_path, entries=(entry(token=short),))
    assert error(desk.ask({"action": "list"}, short)) == "unauthorized"


def test_a_missing_token_is_unauthorized(desk):
    assert desk.intake.handle(json.dumps({"version": 1, "request": DRAFT}).encode()) == (
        {"ok": False, "error": "unauthorized"}, False)


@pytest.mark.parametrize("extra", [{"owner": "bob"}, {"source": "generated"}, {"state": "active"}, {"actor": "bob"},
                                   {"created_at": LATER}, {"revision": 1}])
def test_a_request_cannot_claim_an_identity_or_state(desk, extra):
    assert error(desk.ask({**DRAFT, **extra})) == "invalid" and desk.book.snapshots() == ()


def test_scope_is_exact(desk):
    assert error(desk.ask({**DRAFT, "resource": "node:4"})) == "forbidden"
    assert error(desk.ask({**DRAFT, "environment": "field"})) == "forbidden"
    assert desk.ask({**DRAFT, "resource": "node:4"}, BOB)["ok"]


def test_operators_cannot_see_or_change_each_others_goals(desk):
    desk.ask(DRAFT)
    unknown = desk.ask({"action": "show", "goal": "nothing"}, BOB)
    assert error(unknown) == "not-found"
    assert desk.ask({"action": "show", "goal": "g1"}, BOB) == unknown
    assert desk.change("activate", 1, "r2", token=BOB) == desk.change("revoke", 1, "r3", token=BOB) == unknown
    assert desk.ask({"action": "list"}, BOB)["goals"] == []
    assert error(desk.ask({**DRAFT, "text": "mine"}, BOB)) == "goal-exists"
    assert desk.ask({**DRAFT, "goal": "g2"}, BOB)["ok"]  # the same request ID, another operator
    assert desk.book.inspect("g1").revision == 1


def test_a_generated_draft_cannot_be_activated_here():
    now = START
    found_scopes = {"model": ("generated", {("lab", "node:3")}), "alice": ("operator", {("lab", "node:3")})}
    book = GoalBook(lambda: now, found_scopes)
    goal = Proposal("m1", "model", "generated", "lab", "node:3", "x", (), 1, 1, 1, now, now + timedelta(hours=1),
                    "p", "c", "l", "draft")
    book.create("model", goal, "m")
    book.cancel("model", "m1", 1, "m2")
    from agentic_orchestrator.goal_lifecycle.operator_intake import Operator
    alice = Operator("alice", hashlib.sha256(ALICE.encode()).hexdigest(), frozenset({("lab", "node:3")}))
    intake = OperatorIntake(book, (alice,), lambda: now, log=lambda line: None)
    book.create("model", Proposal("m3", *[getattr(goal, n) for n in goal.__slots__[1:]]), "m4")
    raw = json.dumps({"version": 1, "token": ALICE, "request": {
        "action": "activate", "goal": "m3", "revision": 1, "request_id": "r"}}).encode()
    assert intake.handle(raw)[0]["error"] == "not-found" and book.inspect("m3").goal.state == "draft"


# Repeats and revisions

def test_a_repeated_request_is_harmless(desk):
    first = desk.ask(DRAFT)
    desk.now += timedelta(seconds=5)
    assert desk.ask(DRAFT) == first
    active = desk.change("activate", 1, "r2")
    assert desk.change("activate", 1, "r2") == active
    revise = {**DETAILS, "text": "New"}
    revised = desk.change("revise", 2, "r3", **revise)
    assert desk.change("revise", 2, "r3", **revise) == revised
    assert desk.ask(DRAFT) == desk.change("activate", 1, "r2") == revised  # the goal as it is now
    gone = desk.change("cancel", 3, "r4")
    assert desk.change("cancel", 3, "r4") == gone == desk.ask(DRAFT)
    assert len(desk.book.snapshots()) == 1 and desk.book.inspect("g1").revision == 4


def test_the_book_lists_every_goal_as_inspect_shows_it(desk):
    desk.ask(DRAFT)
    desk.ask({**DRAFT, "goal": "g2"}, BOB)
    desk.change("activate", 1, "r2")
    views = desk.book.snapshots()
    assert views == (desk.book.inspect("g1"), desk.book.inspect("g2"))
    assert views[1].conflicts == ("g1",) and views[1].preferred_id == "g1"


def test_a_request_id_belongs_to_one_request(desk):
    desk.ask(DRAFT)
    for change in ({"text": "Other"}, {"goal": "g2"}, {"priority": 11}, {"expires_at": "2026-01-01T02:00:00+00:00"}):
        assert error(desk.ask({**DRAFT, **change})) == "request-conflict"
    assert error(desk.change("activate", 1, "r1")) == "request-conflict"
    desk.change("activate", 1, "r2")
    for action in ("cancel", "revoke"):
        assert error(desk.change(action, 2, "r2")) == "request-conflict"
    assert error(desk.change("activate", 2, "r2")) == "request-conflict"
    assert error(desk.change("revise", 2, "r2", **DETAILS)) == "request-conflict"
    assert desk.book.inspect("g1").revision == 2


def test_an_old_revision_is_refused(desk):
    desk.ask(DRAFT)
    desk.change("revise", 1, "r2", **DETAILS)
    for action, more in (("activate", {}), ("cancel", {}), ("revoke", {}), ("revise", DETAILS)):
        assert error(desk.change(action, 1, f"old-{action}", **more)) == "revision-conflict"
        assert error(desk.change(action, 3, f"new-{action}", **more)) == "revision-conflict"
        for bad in (0, -1, True, "2", None, 2.0):
            assert error(desk.change(action, bad, "bad", **more)) == "invalid"
    assert desk.book.inspect("g1").goal.state == "draft"


def test_nothing_revives_a_withdrawn_or_expired_goal(desk):
    desk.ask(DRAFT)
    desk.change("revoke", 1, "r2")
    for action, more in (("activate", {}), ("revise", DETAILS), ("cancel", {})):
        assert error(desk.change(action, 2, f"x-{action}", **more)) == "withdrawn"
    assert error(desk.ask({**DRAFT, "request_id": "again"})) == "goal-exists"
    desk.ask({**DRAFT, "goal": "g2", "request_id": "r5"})
    desk.now += timedelta(hours=1)
    assert error(desk.change("activate", 1, "r6", goal="g2")) == "withdrawn"
    assert desk.ask({"action": "show", "goal": "g2"})["reason"] == "expired"
    assert error(desk.ask({**DRAFT, "goal": "g3", "request_id": "r7"})) in ("expired", "invalid")


def test_activating_twice_needs_no_second_revision(desk):
    desk.ask(DRAFT)
    desk.change("activate", 1, "r2")
    assert error(desk.change("activate", 2, "r3")) == "already-active"


# Malformed input

@pytest.mark.parametrize("field", sorted(set(DRAFT) - {"action"}))
def test_nothing_missing_is_guessed(desk, field):
    assert error(desk.ask({k: v for k, v in DRAFT.items() if k != field})) == "invalid"
    assert desk.book.snapshots() == ()


@pytest.mark.parametrize("change", [
    {"action": None}, {"action": ["draft"]}, {"action": "create"}, {"goal": "../x"}, {"goal": 1}, {"goal": "g" * 129},
    {"request_id": ""}, {"request_id": "r" * 128}, {"text": ""}, {"text": "  "}, {"text": 1}, {"text": ["x"]}, {"constraints": [["x"]]}, {"text": "x" * 4097},
    {"text": "\ud800"}, {"constraints": "Hold"}, {"constraints": [""]}, {"constraints": ["x"] * 17},
    {"constraints": ["x" * 513]}, {"priority": 101}, {"priority": True}, {"priority": "1"}, {"budget": 0},
    {"freshness_seconds": 1.5}, {"expires_at": "2026-01-01T01:00:00"}, {"expires_at": "soon"}, {"expires_at": 5},
    {"expires_at": "2025-01-01T00:00:00+00:00"}, {"expires_at": "2026-01-01T01:00:00+00:00:01.5"},
    {"expires_at": "0001-01-01T00:00:00+14:00"}, {"environment": "a b"}, {"resource": None}])
def test_malformed_requests_are_refused(desk, change):
    assert error(desk.ask({**DRAFT, **change})) == "invalid" and desk.book.snapshots() == ()


@pytest.mark.parametrize("raw", [
    b"", b"[]", b"null", b"{", b"\xff\xfe", b"[" * 5000, b'{"token": "a", "token": "b"}', b"x" * 16385])
def test_undecodable_input_is_refused_without_an_operator(desk, raw):
    reply, known = desk.intake.handle(raw)
    assert error(reply) in ("invalid", "unauthorized") and not known


@pytest.mark.parametrize("outer", [{"version": 2}, {"version": True}, {"extra": 1}, {"request": []}, {"request": None}])
def test_the_envelope_is_exact(desk, outer):
    assert error(desk.ask(DRAFT, **outer)) == "invalid"
    assert error(desk.ask({"action": "list", "goal": "g1"})) == "invalid"
    assert error(desk.ask({"action": "show", "goal": "g1", "request_id": "r"})) == "invalid"


def test_an_oversized_request_is_refused_even_if_it_decodes(desk):
    raw = json.dumps({"version": 1, "token": ALICE, "request": DRAFT}).encode()
    assert error(desk.intake.handle(raw + b" " * 16384)[0]) == "invalid" and desk.book.snapshots() == ()


def test_an_offset_time_is_accepted_and_stored_in_utc(desk):
    assert desk.ask({**DRAFT, "expires_at": "2026-01-01T03:00:00+02:00"})["expires_at"] == LATER


# Limits, log and storage

def test_goals_and_revisions_are_bounded_but_can_always_be_withdrawn(tmp_path, monkeypatch):
    module = "agentic_orchestrator.goal_lifecycle.operator_intake."
    monkeypatch.setattr(module + "MAX_LIVE", 2)
    monkeypatch.setattr(module + "MAX_CHANGES", 6)
    desk = Desk(tmp_path)

    def make(n, token=ALICE):
        return desk.ask({**DRAFT, "goal": f"g{n}", "request_id": f"r{n}"}, token)
    assert make(1)["ok"] and make(2)["ok"] and error(make(3)) == "full"
    assert make(2)["ok"] and make(9, BOB)["ok"]
    assert desk.change("cancel", 1, "c1")["ok"]
    assert make(3)["ok"] and desk.change("activate", 1, "a", "g3")["ok"]
    assert desk.book.changes() == 6
    assert error(desk.change("revise", 2, "b", "g3", **DETAILS)) == error(make(4)) == "full"
    assert error(desk.change("activate", 1, "b", "g2")) == "full"
    assert make(3)["ok"] and desk.change("activate", 1, "a", "g3")["ok"]  # repeats still work
    assert desk.change("cancel", 1, "c2", "g2")["ok"] and desk.change("revoke", 2, "c", "g3")["ok"]


def test_every_request_is_logged_without_token_or_text(desk):
    desk.ask({**DRAFT, "text": "private words"})
    desk.change("activate", 7, "r2")
    desk.ask({**DRAFT, "goal": "private words"})
    desk.ask({"action": "private words"})
    desk.ask(DRAFT, "wrong-token-" + "w" * 32)
    rows = [json.loads(line) for line in desk.lines]
    assert [(r["operator"], r["action"], r["goal"], r["revision"], r["result"]) for r in rows] == [
        ("alice", "draft", "g1", 1, "ok"), ("alice", "activate", "g1", None, "revision-conflict"),
        ("alice", "draft", None, None, "invalid"), ("alice", None, None, None, "invalid"),
        (None, None, None, None, "unauthorized")]
    text = "".join(desk.lines)
    assert not any(secret in text for secret in ("private", ALICE, "wrong-token", hashlib.sha256(ALICE.encode()).hexdigest()))


def test_restart_keeps_withdrawals_and_expiry_and_repeats_stay_safe(tmp_path):
    desk = Desk(tmp_path, store=True)
    for n in (1, 2, 3):
        desk.ask({**DRAFT, "goal": f"g{n}", "request_id": f"r{n}"})
    desk.change("activate", 1, "a1", "g1")
    desk.change("revoke", 1, "a2", "g2")
    desk.change("revise", 1, "a3", "g3", **{**DETAILS, "expires_at": "2026-01-01T00:10:00+00:00"})
    desk.now += timedelta(minutes=20)
    desk.open()
    assert [(g["goal"], g["state"], g["reason"]) for g in desk.ask({"action": "list"})["goals"]] == [
        ("g1", "active", None), ("g2", "withdrawn", "revoked"), ("g3", "withdrawn", "expired")]
    assert desk.ask({**DRAFT, "goal": "g1", "request_id": "r1"})["revision"] == 2
    assert error(desk.change("activate", 2, "a4", "g2")) == "withdrawn"


def test_a_live_goal_needs_its_operator_and_scope_after_a_restart(tmp_path):
    desk = Desk(tmp_path, store=True)
    desk.ask(DRAFT)
    before = (tmp_path / "state" / "goals.json").read_bytes()
    both = desk.entries
    for entries in ((both[1],), (entry(resources=("node:4",)), both[1])):
        desk.entries = entries
        with pytest.raises(ValueError, match="no assigned operator"):
            desk.open()
    assert (tmp_path / "state" / "goals.json").read_bytes() == before
    desk.entries = both
    desk.open()
    desk.change("cancel", 1, "r2")
    desk.entries = (both[1],)
    desk.open()
    assert error(desk.ask({"action": "list"})) == "unauthorized"


def test_memory_storage_restarts_empty(tmp_path):
    desk = Desk(tmp_path)
    desk.ask(DRAFT)
    desk.open()
    assert desk.ask({"action": "list"})["goals"] == []


def test_a_damaged_store_is_unavailable_not_trusted(tmp_path):
    desk = Desk(tmp_path, store=True)
    desk.ask(DRAFT)
    (tmp_path / "state" / "goals.json").write_text("{}")
    assert error(desk.ask({"action": "list"})) == "unavailable"
    (tmp_path / "state" / "goals.json").unlink()
    (tmp_path / "state").rmdir()
    assert error(desk.ask({"action": "list"})) == "unavailable"


# Operator file

def test_the_operator_file_must_be_safe(tmp_path):
    path = tmp_path / "operators.json"
    for mode in (0o400, 0o444, 0o600):
        assert operators(write(path, entry(), mode=mode))[0].name == "alice"
    for mode in (0o420, 0o402, 0o666):
        with pytest.raises(ValueError, match="unsafe"):
            operators(write(path, entry(), mode=mode))
    write(path, entry())
    (tmp_path / "link").symlink_to(path)
    os.mkfifo(tmp_path / "pipe", 0o600)
    for bad in (tmp_path / "link", tmp_path / "pipe", tmp_path, tmp_path / "none"):
        with pytest.raises((OSError, ValueError)):
            operators(str(bad))
    link = os.open(tmp_path / "pipe", os.O_RDWR)  # valid content does not make a pipe safe
    os.write(link, path.read_bytes())
    with pytest.raises(ValueError, match="unsafe"):
        operators(str(tmp_path / "pipe"))
    os.close(link)
    path.chmod(0o600)
    path.write_text(path.read_text() + " " * 65536)
    with pytest.raises(ValueError):
        operators(str(path))
    for bad in ("", "operators.json"):
        with pytest.raises(ValueError):
            operators(bad)


@pytest.mark.parametrize("entries,changes", [
    ([], {}), ([entry(), entry()], {}), ([entry(), entry("bob")], {}), ([entry(), entry(token=BOB)], {}),
    ([entry("a b")], {}), ([entry("a:b")], {}), ([entry("a" * 33)], {}), ([entry(resources=())], {}), ([entry(resources=("*",))], {}),
    ([entry(resources=("r",) * 65)], {}), ([dict(entry(), token_sha256="0" * 63)], {}),
    ([dict(entry(), token_sha256=None)], {}), ([dict(entry(), token=ALICE)], {}), ([dict(entry(), scopes={})], {}),
    ([dict(entry(), scopes=[{"environment": "lab"}])], {}), ([entry()], {"version": 2}), ([entry()], {"version": True}),
    ([entry()], {"extra": 1}), ([entry(f"o{n}", ALICE + str(n)) for n in range(33)], {}), ([1], {}),
    ([entry()], {"pad": "x" * 65536})])
def test_an_invalid_operator_file_is_refused(tmp_path, entries, changes):
    with pytest.raises(ValueError):
        operators(write(tmp_path / "operators.json", *entries, **changes))


# Socket

def test_the_socket_answers_limits_and_slows_guessing(desk):
    address = f"\0agentic_orchestrator.goals.{os.getpid()}"

    async def send(raw, end=True):
        reader, writer = await asyncio.open_unix_connection(address)
        try:
            writer.write(raw + (b"\n" if end else b""))
            return await asyncio.wait_for(reader.read(), 2)
        except OSError:
            return b""
        finally:
            writer.close()

    def line(request, token=ALICE):
        return json.dumps({"version": 1, "token": token, "request": request}).encode()

    async def go():
        async with desk.intake.listen():
            assert json.loads(await send(line(DRAFT)))["ok"]
            began = time.monotonic()
            assert json.loads(await send(line(DRAFT, "x" * 40)))["error"] == "unauthorized"
            assert 0.2 <= time.monotonic() - began < 1
            began = time.monotonic()
            assert await send(line(DRAFT), end=False) == b""  # never finishes its line
            assert 0.3 <= time.monotonic() - began < 1
            assert await send(b"x" * 40000) == b""
            guesses = [asyncio.create_task(send(line(DRAFT, "x" * 40))) for _ in range(4)]
            async with asyncio.timeout(2):
                while desk.intake._open != 4:
                    await asyncio.sleep(0)
            assert await send(line({"action": "list"})) == b""  # all four connections are taken
            assert all(json.loads(reply)["error"] == "unauthorized" for reply in await asyncio.gather(*guesses))
            assert json.loads(await send(line({"action": "list"})))["ok"]
        with pytest.raises(OSError):
            await asyncio.open_unix_connection(address)
    asyncio.run(go())


# The service itself

def launch(tmp_path, wait=True, **env):
    process = subprocess.Popen([sys.executable, "-I", "-S", str(ROOT / "agentic_orchestrator" / "main.py")],
                               env={"AGENTIC_ORCHESTRATOR_ENABLED": "true", **env}, cwd=tmp_path, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if wait:
        assert process.stdout.readline() == "Agentic Orchestrator running (observe-only)\n"
    return process


def client(process, request, token=ALICE):
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(ROOT / "agentic_orchestrator/goal_lifecycle/goal_client.py"), str(process.pid)],
        input=f"{token}\n{request if isinstance(request, str) else json.dumps(request)}", capture_output=True, text=True, timeout=20)
    assert result.stderr == ""
    return result.returncode, json.loads(result.stdout)


@pytest.mark.parametrize("inspect", ["false", "true"])
def test_the_service_and_client_survive_a_restart(tmp_path, inspect):
    (tmp_path / "state").mkdir()
    env = {"AGENTIC_GOAL_INTAKE": write(tmp_path / "operators.json", entry()), "AGENTIC_INSPECTION": inspect,
           "AGENTIC_ORCHESTRATOR_STORE": str(tmp_path / "state")}
    draft = {**DRAFT, "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    process = launch(tmp_path, **env)
    try:
        code, made = client(process, draft)
        assert code == 0 and made["state"] == "draft"
        assert client(process, {"action": "activate", "goal": "g1", "revision": 1, "request_id": "r2"})[0] == 0
        assert client(process, draft, "x" * 40) == (1, {"ok": False, "error": "unauthorized"})
        with socket.socket(socket.AF_UNIX) as link:  # too long: closed without a reply or a trace
            link.settimeout(5)
            link.connect(f"\0agentic_orchestrator.goals.{process.pid}")
            link.sendall(b"x" * 40000)
            try:
                assert link.recv(1) == b""
            except ConnectionResetError:
                pass
        assert client(process, "not json") == (1, {"ok": False, "error": "invalid"})
        links = os.listdir(f"/proc/{process.pid}/fd")
        targets = {os.readlink(f"/proc/{process.pid}/fd/{fd}") for fd in links if os.path.exists(f"/proc/{process.pid}/fd/{fd}")}
        inodes = {t[8:-1] for t in targets if t.startswith("socket:")}
        for table in ("tcp", "tcp6", "udp", "udp6"):
            path = Path(f"/proc/{process.pid}/net/{table}")
            lines = path.read_text().splitlines()[1:] if path.exists() else []  # no IPv6 here
            assert not inodes & {row.split()[9] for row in lines}
    finally:
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=10)
    assert process.returncode == 0 and err == "" and ALICE not in out and DETAILS["text"] not in out
    assert [json.loads(row)["result"] for row in out.splitlines()] == ["ok", "ok", "unauthorized"]
    process = launch(tmp_path, **env)
    try:
        assert client(process, {"action": "show", "goal": "g1"})[1]["state"] == "active"
    finally:
        process.terminate()
        process.communicate(timeout=10)
    assert client(process, {"action": "list"}) == (1, {"ok": False, "error": "unavailable"})


def test_the_service_refuses_a_bad_configuration_and_is_silent_without_one(tmp_path):
    good = write(tmp_path / "operators.json", entry())
    bad = write(tmp_path / "bad.json", entry(), version=2)
    for path in ("", "relative.json", bad, str(tmp_path / "none")):
        process = launch(tmp_path, wait=False, AGENTIC_GOAL_INTAKE=path)
        _, err = process.communicate(timeout=10)
        assert (process.returncode, err) == (2, "Invalid goal intake configuration\n")
    (tmp_path / "state").mkdir()
    store = str(tmp_path / "state")
    process = launch(tmp_path, AGENTIC_GOAL_INTAKE=good, AGENTIC_ORCHESTRATOR_STORE=store)
    draft = {**DRAFT, "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    assert client(process, draft)[0] == 0
    process.terminate()
    process.communicate(timeout=10)
    other = write(tmp_path / "operators.json", entry("bob", BOB))
    process = launch(tmp_path, wait=False, AGENTIC_GOAL_INTAKE=other, AGENTIC_ORCHESTRATOR_STORE=store)
    _, err = process.communicate(timeout=10)
    assert process.returncode == 1 and "do not match" in err
    process = launch(tmp_path)
    try:
        assert client(process, {"action": "list"}) == (1, {"ok": False, "error": "unavailable"})
    finally:
        process.terminate()
        process.communicate(timeout=10)
