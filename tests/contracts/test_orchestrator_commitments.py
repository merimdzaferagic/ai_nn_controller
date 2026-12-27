"""Fixed-clock tests for local planning commitments and joint resource limits."""

import ast
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path
import subprocess
import sys
from threading import Barrier

import pytest

from agentic_orchestrator.commitments import (
    LIMIT, Capacity, Claim, CommitmentBook, Settlement,
)
from agentic_orchestrator.goals import GoalBook, Proposal

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
SCOPES = {("synthetic", "pool"), ("synthetic", "other"), ("twin", "pool")}


def at(minutes):
    return NOW + timedelta(minutes=minutes)


class Fixture:
    """Trusted embedding: clock, goals, app owners and independent evidence."""

    def __init__(self, *, enabled=True, qualified=True):
        self.now = NOW
        self.goals = GoalBook(lambda: self.now, {
            "alice": ("operator", SCOPES), "bob": ("operator", SCOPES)})
        self.book = CommitmentBook(
            lambda: self.now, self.goals,
            {"app-a": "alice", "app-b": "bob"}, "meter", enabled=enabled)
        self.goal("ga", "alice", 5)
        self.goal("gb", "bob", 3)
        if qualified:
            self.qualify()

    def goal(self, name, owner, priority, **changes):
        goal = Proposal(
            record_id=name, owner=owner, source="operator", environment="synthetic",
            resource_id="pool", objective="Local analysis", constraints=("Hold",),
            priority=priority, budget=1, freshness_seconds=3600, created_at=self.now,
            expires_at=at(120), policy_version="p1", correlation_id=f"req-{name}",
            lineage_id="l", state="active")
        return self.goals.create(owner, replace(goal, **changes), f"create-{name}")

    def qualify(self, **changes):
        base = Capacity("synthetic", "pool", 10, False, 1, "meter", "p1", self.now, at(120))
        self.book.qualify(replace(base, **changes))

    def commit(self, claim, version=1):
        self.book.propose(claim.owner, claim)
        return self.book.commit(claim.owner, claim.claim_id, 1, version)

    def states(self):
        return {e.claim.claim_id: e.state for e in self.book.entries()}


A = Claim("a", "ga", 1, "alice", "app-a", "synthetic", "pool", at(0), at(30), 6, "p1", "corr-a")
B = Claim("b", "gb", 1, "bob", "app-b", "synthetic", "pool", at(0), at(30), 6, "p1", "corr-b")


@pytest.fixture
def fx():
    return Fixture()


def brief(advice):
    return advice.verdict, advice.reason, advice.conflicts


OK = ("recommend", "compatible", ())


# Joint constraint

def test_each_claim_fits_alone_but_not_together():
    for claim in (A, B):
        assert brief(Fixture().commit(claim)) == OK
    fx = Fixture()
    assert brief(fx.commit(A)) == OK
    assert brief(fx.commit(B)) == ("hold", "commitment", (("a", 2),))
    assert fx.states() == {"a": "committed", "b": "proposed"}


@pytest.mark.parametrize("changes", [
    dict(units=4),                         # exactly at capacity
    dict(start=at(30), end=at(60)),        # adjacent half-open windows
])
def test_compatible_claims(fx, changes):
    assert brief(fx.commit(A)) == OK
    assert brief(fx.commit(replace(B, **changes))) == OK


@pytest.mark.parametrize("scope", [("synthetic", "other"), ("twin", "pool")])
def test_other_scope_is_independent(fx, scope):
    fields = dict(zip(("environment", "resource_id"), scope))
    fx.goal("gc", "bob", 3, **fields)
    fx.qualify(**fields)
    assert brief(fx.commit(A)) == OK
    assert brief(fx.commit(replace(B, goal_id="gc", **fields))) == OK


def test_one_instant_of_overlap_conflicts(fx):
    fx.commit(A)
    late = replace(B, start=at(30) - timedelta(microseconds=1), end=at(60))
    assert fx.commit(late).reason == "commitment"


def test_peak_demand_not_the_sum_of_every_peer(fx):
    fx.commit(A)
    fx.commit(replace(B, start=at(30), end=at(60)))
    long = replace(A, claim_id="c", correlation_id="corr-c", end=at(60), units=4)
    assert brief(fx.commit(long)) == OK
    more = replace(long, claim_id="d", correlation_id="corr-d", units=1)
    assert brief(fx.commit(more)) == ("hold", "commitment", (("a", 2), ("b", 2), ("c", 2)))


def test_three_small_claims_can_exceed_the_limit_together(fx):
    fx.commit(replace(A, units=4))
    fx.commit(replace(B, units=4))
    third = replace(A, claim_id="c", correlation_id="corr-c", units=4)
    assert fx.commit(third).conflicts == (("a", 2), ("b", 2))


def test_exclusive_resource_ignores_spare_units(fx):
    fx.qualify(version=2, exclusive=True)
    assert brief(fx.commit(replace(A, units=1), 2)) == OK
    assert fx.commit(replace(B, units=1), 2).reason == "commitment"
    assert brief(fx.commit(replace(B, claim_id="c", correlation_id="corr-c", units=1,
                                  start=at(30), end=at(60)), 2)) == OK


def test_claim_above_total_capacity(fx):
    fx.book.propose("alice", replace(A, units=11))
    assert brief(fx.book.review("a")) == ("refuse", "capacity", ())
    # An impossible higher-priority proposal does not block a feasible one.
    assert brief(fx.commit(B)) == OK


# Precedence

def test_pending_preference_ignores_arrival_order():
    c = replace(A, claim_id="c", correlation_id="corr-c", units=4)
    results = set()
    for order in permutations((A, B, c)):
        fx = Fixture()
        for claim in order:
            fx.book.propose(claim.owner, claim)
        results.add(tuple(brief(fx.book.review(k)) for k in "abc"))
        assert fx.book.commit("bob", "b", 1, 1).verdict == "hold"
        assert brief(fx.book.commit("alice", "c", 1, 1)) == OK
        assert brief(fx.book.commit("alice", "a", 1, 1)) == OK
    assert results == {(OK, ("hold", "precedence", (("a", 1), ("c", 1))), OK)}


def test_equal_priority_uses_goal_then_claim_identity(fx):
    fx.goal("g0", "bob", 5)
    fx.book.propose("alice", A)
    fx.book.propose("bob", replace(B, goal_id="g0"))
    assert fx.book.review("b").verdict == "recommend"
    assert brief(fx.book.review("a")) == ("hold", "precedence", (("b", 1),))


def test_higher_priority_never_displaces_a_commitment(fx):
    assert brief(fx.commit(B)) == OK
    assert brief(fx.commit(A)) == ("hold", "commitment", (("b", 2),))
    assert fx.states() == {"b": "committed", "a": "proposed"}
    fx.book.cancel("bob", "b", 2)
    assert brief(fx.book.commit("alice", "a", 1, 1)) == OK


def test_precedence_hold_names_every_contributor(fx):
    fx.commit(replace(B, units=4))
    fx.book.propose("alice", replace(A, units=4))
    small = replace(B, claim_id="c", correlation_id="corr-c", units=4)
    assert brief(fx.commit(small)) == ("hold", "precedence", (("a", 1), ("b", 2)))


def test_blocked_preferred_claim_does_not_block_a_fitting_one(fx):
    fx.commit(B)
    fx.book.propose("alice", A)
    small = replace(B, claim_id="c", correlation_id="corr-c", units=4)
    assert brief(fx.commit(small)) == OK


# Identity and ownership

@pytest.mark.parametrize("changes", [
    dict(claim_id=" "), dict(claim_id=1), dict(goal_id="../g"), dict(owner=None), dict(app=""),
    dict(environment="*"), dict(resource_id=""), dict(policy_version=""), dict(correlation_id="!"),
    dict(goal_revision=0), dict(goal_revision=True), dict(units=0), dict(units=-1),
    dict(units=True), dict(units=1.5), dict(units=None), dict(units="6"),
    dict(start="now"), dict(start=NOW.replace(tzinfo=None)), dict(end=None),
    dict(end=at(0)), dict(end=at(-1)),
])
def test_malformed_claims(fx, changes):
    with pytest.raises(ValueError):
        fx.book.propose("alice", replace(A, **changes))
    assert fx.book.entries() == ()


@pytest.mark.parametrize("actor,claim", [
    ("bob", A), ("mallory", A), ("alice", replace(A, app="app-b")),
    ("alice", replace(A, app="unknown")), ("bob", replace(A, owner="bob", app="app-b")),
])
def test_wrong_owner_or_app(fx, actor, claim):
    with pytest.raises(PermissionError):
        fx.book.propose(actor, claim)
    assert fx.book.entries() == ()


def test_non_records_are_rejected(fx):
    for call in (lambda: fx.book.propose("alice", {"claim_id": "a"}),
                 lambda: fx.book.qualify({"units": 10}),
                 lambda: fx.book.settle("verified")):
        with pytest.raises(ValueError):
            call()


def test_only_the_owner_changes_a_claim(fx):
    fx.commit(A)
    for call in (lambda: fx.book.commit("bob", "a", 2, 1), lambda: fx.book.cancel("bob", "a", 2),
                 lambda: fx.book.report_submitted("bob", "a", 2)):
        with pytest.raises(PermissionError):
            call()
    assert fx.states() == {"a": "committed"}


def test_replays_and_stale_revisions_do_not_count_twice(fx):
    fx.commit(A)
    for claim in (A, replace(A, claim_id="z"), replace(A, correlation_id="z")):
        with pytest.raises(ValueError):
            fx.book.propose("alice", claim)
    for revision in (1, 2, 3, True, None):  # stale, already committed, future, malformed
        with pytest.raises(ValueError):
            fx.book.commit("alice", "a", revision, 1)
    with pytest.raises(ValueError):
        fx.book.cancel("alice", "a", 1)
    assert brief(fx.commit(replace(B, units=4))) == OK
    with pytest.raises(KeyError):
        fx.book.inspect("missing")


# Goal qualification

@pytest.mark.parametrize("changes", [
    dict(goal_id="missing"), dict(goal_revision=2), dict(resource_id="other"),
    dict(environment="twin"), dict(policy_version="p2"),
])
def test_unqualified_goal_is_not_recorded(fx, changes):
    advice = fx.book.propose("alice", replace(A, **changes))
    assert advice.verdict in ("hold", "refuse") and advice.reason == "goal"
    assert fx.book.entries() == ()


@pytest.mark.parametrize("changes", [dict(end=at(121)), dict(start=at(-9), end=at(0))])
def test_window_must_be_live_and_inside_the_goal(fx, changes):
    assert brief(fx.book.propose("alice", replace(A, **changes))) == ("refuse", "window", ())


def test_draft_goal_cannot_support_a_claim(fx):
    fx.goal("draft", "alice", 5, state="draft")
    assert fx.book.propose("alice", replace(A, goal_id="draft")).reason == "goal"


@pytest.mark.parametrize("change", ["cancel", "revoke", "update"])
def test_goal_change_releases_its_plan(fx, change):
    fx.commit(A)
    fx.book.propose("bob", B)
    if change == "update":
        goal = fx.goals.inspect("ga").goal
        fx.goals.update("alice", replace(goal, priority=99), 1, "edit")
    else:
        fx.goals.cancel("alice", "ga", 1, "stop", revoke=change == "revoke")
    assert brief(fx.book.commit("bob", "b", 1, 1)) == OK
    entry = fx.book.inspect("a")
    assert (entry.state, entry.reason, entry.revision) == ("closed", "goal", 3)
    assert brief(fx.book.review("a")) == ("refuse", "goal", ())


def test_unreadable_goal_holds_and_keeps_its_capacity(fx, monkeypatch):
    fx.commit(A)
    fx.book.propose("bob", B)
    inspect = fx.goals.inspect

    def broken(key):
        if key == "ga":
            raise OSError("store unavailable")
        return inspect(key)

    monkeypatch.setattr(fx.goals, "inspect", broken)
    assert brief(fx.book.review("a")) == ("hold", "goal", ())
    assert brief(fx.book.commit("bob", "b", 1, 1)) == ("hold", "commitment", (("a", 2),))
    late = replace(A, claim_id="c", correlation_id="corr-c")
    assert fx.book.propose("alice", late).reason == "goal"


# Independent evidence

def test_missing_evidence_holds():
    fx = Fixture(qualified=False)
    assert brief(fx.commit(A)) == ("hold", "evidence", ())
    fx.qualify()
    assert brief(fx.book.commit("alice", "a", 1, 1)) == OK


@pytest.mark.parametrize("changes", [
    dict(units=None), dict(exclusive=None), dict(policy_version="p2"),
    dict(observed_at=at(1)), dict(observed_at=at(-9), valid_until=at(0)),
    dict(observed_at=at(-60)),  # goal accepts evidence younger than one hour
])
def test_unknown_stale_or_mismatched_evidence_holds(changes):
    fx = Fixture(qualified=False)
    fx.qualify(**changes)
    assert brief(fx.commit(A)) == ("hold", "evidence", ())
    assert fx.states() == {"a": "proposed"}


@pytest.mark.parametrize("changes", [
    dict(units=-1), dict(units=True), dict(units=10.0), dict(exclusive=1), dict(exclusive="no"),
    dict(version=0), dict(version=True), dict(source="alice"), dict(source="app-a"),
    dict(source=" "), dict(observed_at=at(120)), dict(valid_until="later"), dict(resource_id="*"),
])
def test_bad_evidence_is_rejected(changes):
    fx = Fixture(qualified=False)
    with pytest.raises((ValueError, PermissionError)):
        fx.qualify(**changes)
    assert fx.commit(A).reason == "evidence"


def test_evidence_versions_only_move_forward(fx):
    fx.qualify(version=3, units=5)
    for changes in (dict(version=3), dict(version=2), dict(version=4, observed_at=at(-1))):
        with pytest.raises(ValueError):
            fx.qualify(**changes)
    fx.book.propose("alice", replace(A, units=5))
    for version in (1, 2, 4):
        assert brief(fx.book.commit("alice", "a", 1, version)) == ("hold", "evidence", ())
    with pytest.raises(ValueError):
        fx.book.commit("alice", "a", 1, True)
    advice = fx.book.commit("alice", "a", 1, 3)
    assert brief(advice) == OK and advice.evidence.version == 3
    assert fx.book.inspect("a").evidence == advice.evidence


def test_reduced_capacity_flags_commitments_without_evicting(fx):
    fx.commit(A)
    fx.commit(replace(B, units=4))
    fx.qualify(version=2, units=9)
    assert brief(fx.book.review("a")) == ("hold", "commitment", (("b", 2),))
    assert brief(fx.book.review("b")) == ("hold", "commitment", (("a", 2),))
    assert fx.states() == {"a": "committed", "b": "committed"}


@pytest.mark.parametrize("verifier", ["alice", "app-a", "", None])
def test_verifier_is_separate_from_claimants(verifier):
    with pytest.raises(ValueError):
        CommitmentBook(lambda: NOW, None, {"app-a": "alice"}, verifier)


# Expiry, cancellation and restart

@pytest.mark.parametrize("minute,state", [(30 - 1 / 60, "committed"), (30, "closed")])
def test_expiry_at_the_exact_boundary(fx, minute, state):
    fx.commit(A)
    fx.now = at(minute)
    assert fx.book.inspect("a").state == state
    if state == "closed":
        assert fx.book.inspect("a").reason == "expired"
        with pytest.raises(ValueError):
            fx.book.cancel("alice", "a", 3)
    claim = replace(B, end=at(60))  # starts in the past, only its future matters
    assert fx.commit(claim).verdict == ("hold" if state == "committed" else "recommend")


@pytest.mark.parametrize("revoke", [False, True])
def test_cancel_releases_once(fx, revoke):
    fx.commit(A)
    fx.book.propose("bob", B)
    entry = fx.book.cancel("alice", "a", 2, revoke=revoke)
    assert (entry.state, entry.reason) == ("closed", "revoked" if revoke else "cancelled")
    for call in (lambda: fx.book.commit("alice", "a", 3, 1),
                 lambda: fx.book.cancel("alice", "a", 3), lambda: fx.book.propose("alice", A)):
        with pytest.raises(ValueError):
            call()
    assert brief(fx.book.commit("bob", "b", 1, 1)) == OK


def test_clock_cannot_go_back(fx):
    fx.now = at(5)
    fx.commit(A)
    fx.now = at(4)
    with pytest.raises(ValueError):
        fx.book.review("a")
    fx.book.set_enabled(False)  # stopping never depends on the clock
    fx.now = at(5)
    assert fx.book.inspect("a").reason == "disabled"


def test_default_is_off():
    book = CommitmentBook(lambda: NOW, None, {"app-a": "alice"}, "meter")
    assert brief(book.propose("alice", A)) == ("hold", "off", ())
    assert book.entries() == () and book.enabled is False


def test_off_on_off_on_never_revives(fx):
    fx.commit(A)
    fx.book.propose("bob", B)
    fx.book.set_enabled(False)
    assert {(e.state, e.reason) for e in fx.book.entries()} == {("closed", "disabled")}
    fresh = replace(A, claim_id="c", correlation_id="corr-c")
    assert fx.book.propose("alice", fresh).reason == "off"
    fx.qualify(version=2)  # evidence from the off period is not carried over
    fx.book.set_enabled(True)
    assert fx.book.review("a").verdict == "refuse"
    assert brief(fx.commit(fresh, 2)) == ("hold", "evidence", ())
    fx.qualify(version=3)
    assert brief(fx.book.commit("alice", "c", 1, 3)) == OK
    fx.book.set_enabled(True)  # a repeated switch also starts clean
    assert fx.book.inspect("c").state == "closed"


@pytest.mark.parametrize("value", [1, "true", None])
def test_malformed_switch_turns_off(fx, value):
    fx.commit(A)
    with pytest.raises(ValueError):
        fx.book.set_enabled(value)
    assert fx.book.enabled is False and fx.book.inspect("a").reason == "disabled"
    with pytest.raises(ValueError):
        CommitmentBook(lambda: NOW, None, {}, "meter", enabled=value)


# Unresolved outcomes

STOPS = {
    "none": lambda fx: None,
    "cancel": lambda fx: fx.book.cancel("alice", "a", 3),
    "goal": lambda fx: fx.goals.cancel("alice", "ga", 1, "stop"),
    "expiry": lambda fx: setattr(fx, "now", at(31)),
    "restart": lambda fx: (fx.book.set_enabled(False), fx.book.set_enabled(True),
                           fx.qualify(version=2)),
}


def settlement(fx, state="verified", **changes):
    return replace(Settlement("a", "corr-a", "meter", state, fx.now), **changes)


@pytest.mark.parametrize("stop", STOPS)
def test_unresolved_submission_holds_its_resource(fx, stop):
    fx.commit(A)
    fx.book.report_submitted("alice", "a", 2)
    STOPS[stop](fx)
    version = 2 if stop == "restart" else 1
    later = replace(B, units=1, start=at(60), end=at(90))
    advice = fx.commit(later, version)
    assert (advice.verdict, advice.reason) == ("hold", "unresolved")
    assert [key for key, _ in advice.conflicts] == ["a"]
    assert brief(fx.book.review("a")) == ("hold", "unresolved", ())

    fx.now += timedelta(seconds=1)
    for state in ("unknown", "delivered", "partial"):
        assert fx.book.settle(settlement(fx, state)).outcome == "unresolved"
    assert fx.book.settle(settlement(fx, "no-delivery")).outcome == "no-delivery"
    assert brief(fx.book.commit("bob", "b", 1, version)) == OK


def test_cancel_does_not_undo_a_verified_effect(fx):
    fx.commit(A)
    fx.book.report_submitted("alice", "a", 2)
    fx.book.cancel("alice", "a", 3)
    fx.now = at(1)
    fx.book.settle(settlement(fx))
    assert fx.commit(B).conflicts == (("a", 5),)  # occupied until its window ends
    fx.now = at(30)
    assert brief(fx.commit(replace(B, claim_id="c", correlation_id="corr-c", end=at(60)))) == OK


@pytest.mark.parametrize("state,next_verdict", [("verified", "hold"), ("no-delivery", "recommend")])
def test_settled_claim_is_spent(fx, state, next_verdict):
    fx.commit(A)
    fx.book.report_submitted("alice", "a", 2)
    fx.now = at(1)
    entry = fx.book.settle(settlement(fx, state))
    assert (entry.state, entry.reason, entry.outcome) == ("closed", "settled", state)
    assert brief(fx.book.review("a")) == ("refuse", "settled", ())
    with pytest.raises(ValueError):
        fx.book.settle(settlement(fx, state))
    assert fx.commit(B).verdict == next_verdict


def test_late_submission_report_reinstates_the_hold(fx):
    fx.commit(A)
    fx.book.cancel("alice", "a", 2)
    fx.book.report_submitted("alice", "a", 3)
    assert fx.commit(B).reason == "unresolved"
    with pytest.raises(ValueError):
        fx.book.report_submitted("alice", "a", 4)


def test_submission_can_be_recorded_while_off(fx):
    fx.commit(A)
    fx.book.set_enabled(False)
    assert fx.book.report_submitted("alice", "a", 3).outcome == "unresolved"


@pytest.mark.parametrize("changes", [
    dict(source="alice"), dict(correlation_id="corr-b"), dict(state="done"), dict(state=True),
    dict(observed_at=at(0)), dict(observed_at=at(9)), dict(observed_at="now"),
])
def test_unusable_settlement_changes_nothing(fx, changes):
    fx.commit(A)
    fx.book.report_submitted("alice", "a", 2)
    fx.now = at(1)
    before = fx.book.inspect("a")
    with pytest.raises((ValueError, PermissionError)):
        fx.book.settle(settlement(fx, **changes))
    assert fx.book.inspect("a") == before


def test_settlement_needs_an_open_outcome(fx):
    fx.commit(A)
    with pytest.raises(ValueError):
        fx.book.settle(settlement(fx))


# Bounds, concurrency and isolation

def test_full_journal_keeps_every_record(fx):
    fx.commit(A)
    fx.book.report_submitted("alice", "a", 2)
    for n in range(LIMIT - 1):
        fx.book.propose("bob", replace(B, claim_id=f"n{n}", correlation_id=f"n{n}"))
        fx.book.cancel("bob", f"n{n}", 1)
    assert brief(fx.book.propose("bob", B)) == ("hold", "full", ())
    assert len(fx.book.entries()) == LIMIT
    assert fx.book.inspect("a").outcome == "unresolved"


def test_evidence_scopes_are_bounded(fx):
    for n in range(LIMIT - 1):
        fx.qualify(resource_id=f"r{n}")
    with pytest.raises(ValueError):
        fx.qualify(resource_id="extra")
    fx.qualify(version=2)


def test_simultaneous_proposals_never_overcommit():
    for _ in range(25):
        fx, gate = Fixture(), Barrier(2)

        def run(claim):
            gate.wait(5)
            return fx.commit(claim).verdict

        with ThreadPoolExecutor(2) as pool:
            verdicts = list(pool.map(run, (A, B), timeout=10))
        assert sorted(verdicts) == ["hold", "recommend"]
        assert sorted(fx.states().values()) == ["committed", "proposed"]


def test_simultaneous_commits_of_one_claim(fx):
    fx.book.propose("alice", A)
    gate = Barrier(2)

    def run(_):
        gate.wait(5)
        try:
            return fx.book.commit("alice", "a", 1, 1).verdict
        except ValueError:
            return "stale"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(run, range(2), timeout=10)) == ["recommend", "stale"]
    assert fx.book.inspect("a").revision == 2


def test_results_are_detached_and_never_authorize(fx):
    advice, entry, entries = fx.commit(A), fx.book.inspect("a"), fx.book.entries()
    assert advice.authorized is False
    with pytest.raises((TypeError, ValueError)):
        replace(advice, authorized=True)
    for record, name in ((advice, "authorized"), (entry, "state"), (entry.claim, "units")):
        with pytest.raises(FrozenInstanceError):
            setattr(record, name, True)
    fx.book.cancel("alice", "a", 2)
    assert entry.state == "committed" and entries == (entry,)


def test_goal_records_are_only_read(fx):
    before = fx.goals.inspect("ga"), fx.goals.inspect("gb")
    fx.commit(A)
    fx.commit(B)
    fx.book.cancel("alice", "a", 2)
    fx.book.set_enabled(False)
    assert (fx.goals.inspect("ga"), fx.goals.inspect("gb")) == before


def test_advice_cannot_replace_admission_or_change_the_toy_score(fx):
    from guarded_dummy import DummyFixture
    from shadow_admission import Assessment, Intent, ShadowAdmission

    intent = Intent(1, "ga", "synthetic", "node:3", "raise-score", "p1")
    advice = fx.commit(A)
    for conflict in (advice, True, None):
        checks = Assessment(1, intent, "validated-app", True, 130, "dummy:3", 100,
                            8, "hold", True, True, conflict)
        verdict = ShadowAdmission(assessment=checks, mode="shadow").evaluate(
            {name: getattr(intent, name) for name in intent.__slots__}, now=101)
        assert verdict.verdict == "deny" and not verdict.authorized
    assert DummyFixture().score == 7


def test_module_is_local_and_not_wired_in():
    service = ROOT / "agentic_orchestrator"
    path = service / "coordination" / "commitments.py"
    imports = {name.name if isinstance(node, ast.Import) else node.module
               for node in ast.walk(ast.parse(path.read_text()))
               if isinstance(node, (ast.Import, ast.ImportFrom)) for name in node.names}
    assert imports == {"contextlib", "dataclasses", "datetime", "threading", "typing",
                       "goal_lifecycle.goals"}
    for name in ("main.py", "Dockerfile", "compose.yaml", "reasoning/scheduler.py",
                 "observation/mcp.py", "runtime/service.py", "runtime/composition.py"):
        assert "commitments" not in (service / name).read_text()
    code = ("import sys; import agentic_orchestrator.commitments; "
            "assert not {'socket', 'asyncio', 'ai_nn_controller', 'zmq'} & set(sys.modules)")
    subprocess.run([sys.executable, "-S", "-c", code], cwd=ROOT, check=True, timeout=30)
