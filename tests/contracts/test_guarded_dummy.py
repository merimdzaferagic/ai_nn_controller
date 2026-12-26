"""Only the six-field proposal crosses the dummy application's planner boundary."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace

import pytest

from guarded_dummy import DummyFixture
from shadow_admission import Assessment, Grant, Intent, ShadowAdmission


SCOPE = Intent(1, "goal-1", "synthetic", "node:3", "raise-score", "p1")
PROPOSAL = asdict(SCOPE)
CHECKS = Assessment(
    schema=1, intent=SCOPE, path="validated-app", goal_active=True,
    goal_expires_at=108, source="dummy:3", observed_at=100,
    expected_score=8, fallback="hold", valid=True, safe=True, conflict=False,
)


def prepared(mode="guarded", scope=SCOPE, expires_at=110):
    owner = DummyFixture(mode=mode)
    owner.approve(scope, expires_at=expires_at)
    owner.update(CHECKS, now=101)
    return owner


def assert_held(owner, proposal=PROPOSAL):
    result = owner.application.raise_score(proposal)
    assert result.acknowledged is False
    assert result.observed_score is None
    assert result.status != "verified"
    assert owner.score == 7


def test_default_and_restart_have_no_authority():
    off = DummyFixture()
    off.approve(SCOPE, expires_at=110)
    off.update(CHECKS, now=101)
    assert_held(off)
    for _ in range(2):
        fresh = DummyFixture(mode="guarded")
        fresh.update(CHECKS, now=101)
        assert_held(fresh)
        assert prepared().application.raise_score(PROPOSAL).status == "verified"
        assert_held(prepared("off"))


@pytest.mark.parametrize("mode", ["off", "observe", "shadow", "live", True])
def test_no_mutation_outside_guarded(mode):
    owner = prepared(mode)
    assert_held(owner)
    if mode in ("observe", "shadow"):
        assert owner.application.raise_score(PROPOSAL).status == mode


@pytest.mark.parametrize("changes", [
    {"approved": True}, {"path": "validated-app"}, {"command": "raise-score"},
    {"now": 100}, {"mode": "guarded"}, {"schema": True}, {"schema": 2},
    {"policy": "p2"}, {"goal": "other"}, {"target": "node:4"},
    {"action": "set-gain"}, {"environment": "live"}, {"score": 10},
])
def test_closed_interface(changes):
    owner = prepared()
    assert_held(owner, dict(PROPOSAL, **changes))
    assert owner.application.raise_score(PROPOSAL).status == "verified"


def test_shadow_result_cannot_approve_or_override_current_checks():
    grant = Grant("operator", SCOPE, 110, False)
    decision = ShadowAdmission(grant, CHECKS, "shadow").evaluate(PROPOSAL, now=101)
    assert decision.verdict == "admit" and not decision.authorized
    owner = prepared()
    assert_held(owner, decision)
    assert_held(owner, dict(PROPOSAL, decision=decision))
    assert_held(owner, dict(PROPOSAL, grant=grant))
    owner.update(replace(CHECKS, safe=False), now=102)
    assert_held(owner)


@pytest.mark.parametrize("changes", [
    {"schema": 2}, {"path": "direct"}, {"goal_active": False},
    {"goal_expires_at": 102}, {"source": "twin"}, {"observed_at": 97},
    {"observed_at": 103}, {"expected_score": 9}, {"expected_score": 8.0},
    {"valid": False}, {"safe": False}, {"conflict": True}, {"fallback": "undo"},
    {"intent": replace(SCOPE, goal="other")},
])
def test_rechecks_current_assessment_at_application(changes):
    owner = prepared()
    app = owner.application
    owner.update(replace(CHECKS, **changes), now=102)
    assert app.raise_score(PROPOSAL).acknowledged is False
    assert owner.score == 7


@pytest.mark.parametrize("changes", [
    {"environment": "live"}, {"action": "set-gain"}, {"policy": "p2"},
    {"target": "node:5"}, {"schema": 2},
])
def test_even_matching_records_cannot_extend_policy(changes):
    intent = replace(SCOPE, **changes)
    owner = prepared(scope=intent)
    owner.update(replace(CHECKS, intent=intent), now=102)
    assert_held(owner, asdict(intent))


def test_scope_expiry_revocation_and_missing_evidence():
    assert_held(prepared(scope=replace(SCOPE, goal="other")))
    assert_held(prepared(expires_at=101))
    owner = prepared()
    owner.update(None, now=102)
    assert_held(owner)
    owner.update(CHECKS, now=103)
    owner.revoke()
    assert_held(owner)
    with pytest.raises(ValueError):
        owner.update(CHECKS, now=101)
    assert_held(owner)


def test_one_operation_even_under_concurrent_replay():
    owner = prepared()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(owner.application.raise_score, [PROPOSAL] * 8))
    assert sum(result.acknowledged for result in results) == 1
    verified, = [result for result in results if result.status == "verified"]
    assert verified.observed_score == owner.score == 8


@pytest.mark.parametrize("reading", [None, 7, 8.0])
def test_ack_without_verified_readback_never_retries(monkeypatch, reading):
    owner = prepared()
    monkeypatch.setattr(DummyFixture, "_readback", lambda self: reading)
    result = owner.application.raise_score(PROPOSAL)
    assert result.acknowledged and result.status == "uncertain"
    assert owner.score == 8
    assert not owner.application.raise_score(PROPOSAL).acknowledged


def test_expired_after_initial_review_cannot_rewind_or_be_reissued():
    owner = prepared(expires_at=102)
    owner.update(replace(CHECKS, observed_at=102), now=102)
    assert_held(owner)
    with pytest.raises(ValueError):
        owner.update(CHECKS, now=101)
    with pytest.raises(ValueError):
        owner.approve(SCOPE, expires_at=120)
    assert_held(owner)


def test_failed_readback_is_uncertain(monkeypatch):
    def unavailable(self):
        raise OSError("no reading")

    owner = prepared()
    monkeypatch.setattr(DummyFixture, "_readback", unavailable)
    result = owner.application.raise_score(PROPOSAL)
    assert result.acknowledged and result.status == "uncertain"
    assert result.observed_score is None
    assert not owner.application.raise_score(PROPOSAL).acknowledged
