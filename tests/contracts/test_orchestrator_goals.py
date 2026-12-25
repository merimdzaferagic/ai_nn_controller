"""Fixed-clock tests for the standalone, in-memory goal interface."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from ai_nn_controller.advisory_contracts import Goal, eligible_for_review

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = NOW + timedelta(hours=1)
SCOPES = {("lab", "node:3"), ("lab", "node:4")}


@pytest.fixture
def service():
    from agentic_orchestrator import goals

    clock = [NOW]
    book = goals.GoalBook(lambda: clock[0], {
        "alice": ("operator", SCOPES), "bot": ("generated", SCOPES),
    })
    goal = goals.Proposal(
        record_id="g", owner="alice", source="operator", environment="lab",
        resource_id="node:3", objective="Limit variation", constraints=("Hold",),
        priority=2, budget=10, freshness_seconds=60, created_at=NOW,
        expires_at=END, policy_version="p1", correlation_id="req", lineage_id="l",
        state="active",
    )
    return book, goal, clock


def test_advisory_round_trip_and_activation(service):
    book, goal, _ = service
    draft = book.create("alice", replace(goal, state="draft"), "create")
    assert draft.revision == 1 and draft.advisory()["state"] == "draft"
    active = book.update("alice", goal, 1, "activate")
    assert active.revision == 2 and active.terminal_reason is None
    record = Goal.model_validate(active.advisory())
    assert eligible_for_review(record, now=NOW, environment="lab", resource_id="node:3")
    with pytest.raises(ValueError):
        book.update("alice", replace(goal, state="draft"), 2, "undo")
    assert book.inspect("g") == active


@pytest.mark.parametrize("changes", [
    dict(record_id=" "), dict(record_id="../x"), dict(priority=True), dict(priority=-1),
    dict(priority=101), dict(budget=0), dict(budget=1.5), dict(freshness_seconds=False),
    dict(freshness_seconds=-1), dict(created_at=END), dict(created_at=NOW.replace(tzinfo=None)),
    dict(expires_at=NOW), dict(expires_at="later"), dict(created_at=NOW + timedelta(seconds=1)),
    dict(state="withdrawn"), dict(state="approved"), dict(constraints=[]), dict(objective=" "),
    dict(environment="prod"), dict(resource_id="*"), dict(source="unknown"),
    dict(owner="bot"), dict(source="generated"), dict(correlation_id="!"),
])
def test_bad_proposals(service, changes):
    book, goal, _ = service
    with pytest.raises((ValueError, PermissionError)):
        book.create("alice", replace(goal, **changes), "bad")
    with pytest.raises(KeyError):
        book.inspect("g")


@pytest.mark.parametrize("changes", [dict(resource_id="node:4"), dict(policy_version="v2"),
                                     dict(lineage_id="other"), dict(budget=-1),
                                     dict(created_at=NOW - timedelta(seconds=1))])
def test_guard_edits(service, changes):
    book, goal, _ = service
    book.create("alice", goal, "c")
    with pytest.raises(ValueError):
        book.update("alice", replace(goal, **changes), 1, "edit")
    assert book.inspect("g").revision == 1


def test_retries_and_duplicates(service):
    book, goal, _ = service
    first = book.create("alice", goal, "c")
    assert first == book.create("alice", goal, "c")
    for proposal, retry in [(goal, "different"), (replace(goal, budget=12), "c")]:
        with pytest.raises(ValueError):
            book.create("alice", proposal, retry)
    edit = replace(goal, priority=3)
    assert book.update("alice", edit, 1, "u").revision == 2
    assert book.update("alice", edit, 1, "u").revision == 2
    cancelled = book.cancel("alice", "g", 2, "x")
    assert book.create("alice", goal, "c") == book.update("alice", edit, 1, "u") == cancelled
    assert book.cancel("alice", "g", 2, "x") == cancelled
    assert cancelled.revision == 3 and cancelled.terminal_reason == "cancelled"


@pytest.mark.parametrize("revoke", [False, True])
def test_terminal_wins(service, revoke):
    book, goal, _ = service
    book.create("alice", goal, "c")
    result = book.cancel("alice", "g", 1, "x", revoke=revoke)
    assert result.terminal_reason == ("revoked" if revoke else "cancelled")
    assert Goal.model_validate(result.advisory()).state == "withdrawn"
    for rev in (1, 2):
        with pytest.raises(ValueError):
            book.update("alice", goal, rev, "u")
        with pytest.raises(ValueError):
            book.cancel("alice", "g", rev, "again")
    assert book.inspect("g") == result


def test_edit_wins(service):
    book, goal, _ = service
    book.create("alice", goal, "c")
    book.update("alice", replace(goal, budget=20), 1, "u")
    with pytest.raises(ValueError, match="revision"):
        book.cancel("alice", "g", 1, "x")
    assert book.inspect("g").terminal_reason is None
    assert book.cancel("alice", "g", 2, "x").terminal_reason == "cancelled"


def test_concurrent_mutations(service):
    book, goal, _ = service
    book.create("alice", goal, "c")
    barrier = Barrier(2)

    def attempt(operation):
        barrier.wait(timeout=5)
        try:
            return operation().revision
        except ValueError:
            return 0

    with ThreadPoolExecutor(2) as pool:
        results = pool.map(attempt, [lambda: book.cancel("alice", "g", 1, "x"),
                                     lambda: book.update("alice", replace(goal, budget=3), 1, "u")])
        assert sorted(results) == [0, 2]
    assert book.inspect("g").revision == 2


@pytest.mark.parametrize("first", ["inspect", "edit", "retry", "expire"])
def test_expiry_is_immediate_and_final(service, first):
    book, goal, clock = service
    book.create("alice", goal, "c")
    edit = replace(goal, expires_at=END + timedelta(days=1))
    with pytest.raises(ValueError):
        book.expire("g")
    clock[0] = END
    if first == "edit":
        with pytest.raises(ValueError):
            book.update("alice", edit, 1, "u")
    elif first == "retry":
        assert book.create("alice", goal, "c").terminal_reason == "expired"
    elif first == "expire":
        assert book.expire("g").terminal_reason == "expired"
    expired = book.inspect("g")
    assert expired.terminal_reason == "expired" and expired.revision == 2
    clock[0] = NOW
    with pytest.raises(ValueError):
        book.update("alice", edit, 2, "late")
    assert book.inspect("g") == expired


@pytest.mark.parametrize("reverse", [True, False])
def test_conflicts_and_source_boundary(service, reverse):
    book, goal, clock = service
    suggestion = replace(goal, record_id="s", owner="bot", source="generated",
                         priority=100, state="draft", expires_at=END + timedelta(hours=1))
    with pytest.raises(PermissionError):
        book.create("bot", replace(suggestion, state="active"), "bad")
    records = [goal, suggestion, replace(goal, record_id="a"),
               replace(goal, record_id="z", priority=3),
               replace(goal, record_id="b", resource_id="node:4")]
    for item in records[::-1] if reverse else records:
        book.create(item.owner, item, item.record_id)
    with pytest.raises(PermissionError):
        book.update("bot", replace(suggestion, state="active"), 1, "activate")
    for actor in ("bot", "unknown"):
        with pytest.raises(PermissionError):
            book.cancel(actor, "g", 1, "x")
    assert book.inspect("s").conflicts == ("z", "a", "g")
    assert book.inspect("b").conflicts == ()
    assert book.inspect("g").preferred_id == "z"
    book.cancel("alice", "z", 1, "x")
    assert book.inspect("g").preferred_id == "a"
    clock[0] = END
    assert book.inspect("s").conflicts == ()
    assert book.inspect("s").preferred_id is None


def test_identity_and_retry_validation(service):
    book, goal, _ = service
    for actor in ("unknown", "bot"):
        with pytest.raises(PermissionError):
            book.create(actor, goal, "c")
    with pytest.raises(ValueError):
        book.create("alice", goal, "")
    book.create("alice", goal, "c")
    with pytest.raises(ValueError):
        book.update("alice", goal, True, "u")
    with pytest.raises(ValueError):
        book.cancel("alice", "g", 1, "c")
    with pytest.raises(PermissionError):
        book.update("bot", replace(goal, owner="bot", source="generated", state="draft"), 1, "u")
    assert book.inspect("g").revision == 1


def test_isolated_import_and_fresh_instance():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, "-S", "-c", """
import sys
from agentic_orchestrator.goals import GoalBook
from datetime import datetime, timezone
assert not any(k.startswith(('ai_nn_controller', 'pydantic')) for k in sys.modules)
book = GoalBook(lambda: datetime(2026, 1, 1, tzinfo=timezone.utc), {})
try:
    book.inspect('g')
except KeyError:
    pass
else:
    raise AssertionError("unexpected state")
"""], cwd=root, check=True, timeout=5)
