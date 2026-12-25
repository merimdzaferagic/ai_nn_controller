"""Restart contracts for the isolated advisory book."""

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_orchestrator.goals import GoalBook, Proposal

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = NOW + timedelta(hours=1)
ACCESS = {"alice": ("operator", {("lab", "node:3")})}
GOAL = Proposal("g", "alice", "operator", "lab", "node:3", "Review", ("Hold",),
                5, 1, 30, NOW, END, "v1", "request", "lineage", "active")
MAIN = Path(__file__).resolve().parents[2] / "agentic_orchestrator/main.py"


def open_book(path, now=NOW, assignments=ACCESS):
    from agentic_orchestrator.storage import FileStore, PersistentGoalBook
    return PersistentGoalBook(lambda: now, assignments, FileStore(path))


def test_disabled_and_memory_modes_ignore_storage(tmp_path):
    for enabled in (None, "false"):
        env = {"AGENTIC_ORCHESTRATOR_STORE": str(tmp_path)}
        if enabled:
            env["AGENTIC_ORCHESTRATOR_ENABLED"] = enabled
        subprocess.run([sys.executable, "-I", "-S", MAIN], env=env, check=True, timeout=5)
    assert not list(tmp_path.iterdir())
    first = open_book(tmp_path).create("alice", GOAL, "r")
    before = (tmp_path / "goals.json").read_bytes()
    with pytest.raises(KeyError):
        GoalBook(lambda: NOW, ACCESS).inspect("g")
    assert open_book(tmp_path).inspect("g") == first
    assert (tmp_path / "goals.json").read_bytes() == before


def test_recovery_rechecks_revision_identity_and_current_assignment(tmp_path):
    a = open_book(tmp_path)
    b = open_book(tmp_path)
    a.create("alice", GOAL, "r")
    change = replace(GOAL, priority=10)
    latest = b.update("alice", change, 1, "u")
    with pytest.raises(ValueError, match="revision"):
        a.update("alice", GOAL, 1, "late")
    restored = open_book(tmp_path)
    assert restored.create("alice", GOAL, "r") == latest
    assert restored.update("alice", change, 1, "u") == latest
    with pytest.raises(ValueError, match="retry"):
        restored.create("alice", change, "r")
    with pytest.raises(PermissionError):
        open_book(tmp_path, assignments={}).update("alice", GOAL, 2, "new")


@pytest.mark.parametrize("reason", ["cancelled", "revoked", "expired"])
def test_terminal_state_survives_replacement(tmp_path, reason):
    book = open_book(tmp_path)
    book.create("alice", GOAL, "r")
    if reason != "expired":
        book.cancel("alice", "g", 1, "stop", revoke=reason == "revoked")
    open_book(tmp_path, END)
    restored = open_book(tmp_path, END)
    view = restored.create("alice", GOAL, "r")
    assert (view.goal.state, view.revision, view.terminal_reason) == ("withdrawn", 2, reason)
    with pytest.raises(ValueError, match="terminal"):
        restored.update("alice", replace(GOAL, expires_at=END + timedelta(days=1)), 2, "u")


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_commit(tmp_path, committed):
    open_book(tmp_path).create("alice", GOAL, "r")
    change = replace(GOAL, priority=10)
    pid = os.fork()
    if pid == 0:
        replace_file = os.replace

        def interrupt(*args, **kwargs):
            if committed:
                replace_file(*args, **kwargs)
            os._exit(42)

        os.replace = interrupt
        try:
            open_book(tmp_path).update("alice", change, 1, "u")
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 42
    restored = open_book(tmp_path)
    assert restored.inspect("g").revision == 1 + committed
    if committed:
        assert restored.update("alice", change, 1, "u").revision == 2
    else:
        assert restored.update("alice", GOAL, 1, "u").revision == 2


@pytest.mark.parametrize("damage", ["namespace", "version", "truncated", "empty", "payload", "invalid-revision"])
def test_invalid_checkpoint_never_reinitialized(tmp_path, damage):
    open_book(tmp_path).create("alice", GOAL, "r")
    file = tmp_path / "goals.json"
    data = json.loads(file.read_bytes())
    def encode(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

    if damage == "invalid-revision":
        data["payload"]["requests"][0][4] = 2
        data["sha256"] = hashlib.sha256(encode(data["payload"])).hexdigest()
    else:
        data[damage] = "unknown"
    bad = {"empty": b"", "truncated": b"{"}.get(damage, encode(data))
    file.write_bytes(bad)
    with pytest.raises(ValueError):
        open_book(tmp_path)
    result = subprocess.run(
        [sys.executable, "-I", "-S", MAIN], capture_output=True, timeout=5,
        env={"AGENTIC_ORCHESTRATOR_ENABLED": "true",
             "AGENTIC_ORCHESTRATOR_STORE": str(tmp_path)},
    )
    assert result.returncode == 1 and b"running" not in result.stdout
    assert file.read_bytes() == bad
