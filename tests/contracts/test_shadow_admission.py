"""Only the proposal comes from the planner. All other data are local fixtures."""

from dataclasses import asdict, replace

import pytest


@pytest.fixture
def scenario():
    from shadow_admission import Assessment, Grant, Intent, ShadowAdmission

    intent = Intent(1, "goal-1", "synthetic", "node:3", "raise-score", "p1")
    grant = Grant("operator", intent, expires_at=110, revoked=False)
    checks = Assessment(
        schema=1, intent=intent, path="validated-app", goal_active=True,
        goal_expires_at=108, source="dummy:3", observed_at=100,
        expected_score=8, fallback="hold", valid=True, safe=True, conflict=False,
    )
    return ShadowAdmission(grant, checks, mode="shadow"), asdict(intent)


def check(decision, verdict, reason):
    assert asdict(decision) == dict(verdict=verdict, reason=reason, authorized=False)


def test_positive_is_only_a_shadow_result(scenario):
    evaluator, proposal = scenario
    check(evaluator.evaluate(proposal, now=104), "admit", "shadow-only")


@pytest.mark.parametrize("changes,reason", [
    ({"approved": True}, "schema"),
    ({"grant": "operator"}, "schema"),
    ({"path": "validated-app"}, "schema"),
    ({"schema": True}, "schema"),
    ({"schema": 2}, "schema"),
    ({"policy": "p2"}, "policy"),
    ({"target": "node:4"}, "scope"),
    ({"environment": "physical"}, "scope"),
    ({"action": "execute"}, "scope"),
    ({"goal": "other"}, "scope"),
])
def test_planner_cannot_extend_authority(scenario, changes, reason):
    evaluator, proposal = scenario
    check(evaluator.evaluate(dict(proposal, **changes), now=101), "deny", reason)


@pytest.mark.parametrize("changes", [
    None, {"issuer": "planner"}, {"revoked": True}, {"revoked": 0}, {"expires_at": 101},
])
def test_operator_grant_required(scenario, changes):
    evaluator, proposal = scenario
    grant = None if changes is None else replace(evaluator.grant, **changes)
    check(replace(evaluator, grant=grant).evaluate(proposal, now=101), "deny", "authority")


@pytest.mark.parametrize("changes,verdict,reason", [
    (None, "abstain", "unavailable"),
    ({"schema": 2}, "deny", "schema"),
    ({"path": "direct"}, "deny", "bypass"),
    ({"goal_active": False}, "deny", "goal"),
    ({"goal_expires_at": 101}, "deny", "goal"),
    ({"source": "twin"}, "abstain", "evidence"),
    ({"source": "dummy:4"}, "abstain", "evidence"),
    ({"observed_at": 96}, "abstain", "evidence"),
    ({"observed_at": 102}, "abstain", "evidence"),
    ({"observed_at": float("nan")}, "abstain", "evidence"),
    ({"expected_score": 4}, "deny", "outcome"),
    ({"expected_score": 11}, "deny", "outcome"),
    ({"fallback": None}, "deny", "fallback"),
    ({"valid": False}, "deny", "validation"),
    ({"safe": False}, "deny", "safety"),
    ({"conflict": True}, "deny", "conflict"),
    ({"conflict": None}, "deny", "conflict"),
])
def test_independent_assessment(scenario, changes, verdict, reason):
    evaluator, proposal = scenario
    assessment = None if changes is None else replace(evaluator.assessment, **changes)
    check(replace(evaluator, assessment=assessment).evaluate(proposal, now=101),
          verdict, reason)


def test_cannot_replay_checks_for_another_goal(scenario):
    evaluator, proposal = scenario
    other = replace(evaluator.grant.intent, goal="other")
    updated = replace(evaluator, grant=replace(evaluator.grant, intent=other))
    check(updated.evaluate(asdict(other), now=101), "deny", "scope")


def test_off_and_no_caching_across_changes(scenario):
    from shadow_admission import ShadowAdmission

    evaluator, proposal = scenario
    check(ShadowAdmission().evaluate(proposal, now=101), "abstain", "off")
    for mode in ("off", "shadow", "off", "shadow", "execute"):
        result = replace(evaluator, mode=mode).evaluate(proposal, now=101)
        assert result.verdict == {"off": "abstain", "shadow": "admit", "execute": "deny"}[mode]
        assert result.authorized is False
    check(evaluator.evaluate(proposal, now=105), "abstain", "evidence")


def test_local_controller_checks_do_not_substitute_for_outcome_review(scenario):
    from arbitration import CommandArbitrator
    from safety import SafetyPolicyEngine

    evaluator, proposal = scenario
    action = proposal["action"]
    safe, _ = SafetyPolicyEngine().enforce(action)
    allowed, _ = CommandArbitrator().allow(3, action, {})
    assert safe and allowed
    assessment = replace(evaluator.assessment, safe=safe, conflict=not allowed, expected_score=4)
    check(replace(evaluator, assessment=assessment).evaluate(proposal, now=101),
          "deny", "outcome")


@pytest.mark.parametrize("proposal", [None, {}, {"schema": 1}, {"approved": True}])
def test_incomplete_or_direct_input_is_not_an_intent(scenario, proposal):
    evaluator, _ = scenario
    check(evaluator.evaluate(proposal, now=101), "deny", "schema")


def test_no_trust_in_matching_physical_records_or_old_policy(scenario):
    evaluator, _ = scenario
    for changes, reason in [({"environment": "physical"}, "scope"), ({"policy": "p0"}, "policy")]:
        intent = replace(evaluator.grant.intent, **changes)
        updated = replace(evaluator, grant=replace(evaluator.grant, intent=intent),
                          assessment=replace(evaluator.assessment, intent=intent))
        check(updated.evaluate(asdict(intent), now=101), "deny", reason)
