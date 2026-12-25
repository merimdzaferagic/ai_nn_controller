# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Exercise the shared advisory schemas through the public package."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from ai_nn_controller.advisory_contracts import (
    ActionIntent,
    DecisionRecord,
    EvidenceRef,
    Goal,
    Outcome,
    eligible_for_review,
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
COMMON = dict(
    schema_version="1.0", environment="simulation", resource_id="node:3",
    source="fixture", policy_version="p1", correlation_id="request-1",
    lineage_id="trace-1", created_at=NOW.isoformat(),
    expires_at=(NOW + timedelta(hours=1)).isoformat(),
)
GOAL = dict(COMMON, record_id="g", state="active", objective="Limit variation",
            priority=2, constraints=["Maintain coverage"])
EVIDENCE = dict(COMMON, record_id="e", state="observed", reference="sample:3")
DECISION = dict(COMMON, record_id="d", state="deferred", goal_id="g",
                rationale="Insufficient history", evidence=[EVIDENCE])
INTENT = dict(COMMON, record_id="i", state="proposed", decision_id="d",
              proposal="Review variation")
OUTCOME = dict(COMMON, record_id="o", state="unknown", intent_id="i", evidence=[])


def decode(model, data):
    return model.model_validate_json(json.dumps(data))


def review(record, now=NOW, environment="simulation", resource="node:3"):
    return eligible_for_review(record, now=now, environment=environment, resource_id=resource)


@pytest.mark.parametrize("model,data", [
    (Goal, GOAL), (EvidenceRef, EVIDENCE), (DecisionRecord, DECISION),
    (ActionIntent, INTENT), (Outcome, OUTCOME),
])
def test_audit_round_trip_and_review_window(model, data):
    record = decode(model, data)
    encoded = record.model_dump_json()
    assert model.model_validate_json(encoded) == record
    assert decode(model, dict(reversed(list(data.items())))).model_dump_json() == encoded
    assert not review(record, record.expires_at)
    assert not review(model.model_validate_json(encoded), record.expires_at + timedelta(days=1))
    with pytest.raises(ValidationError):
        decode(model, dict(data, schema_version="2.0"))


def test_scope_clock_and_state():
    goal = decode(Goal, GOAL)
    assert review(goal)
    assert not review(goal, NOW - timedelta(seconds=1))
    assert not review(goal, environment="other")
    assert not review(goal, resource="node:4")
    assert not review(decode(Goal, dict(GOAL, state="withdrawn")))
    assert not review(goal.model_copy(update={"schema_version": "9"}))
    with pytest.raises(ValueError):
        review(goal, NOW.replace(tzinfo=None))


@pytest.mark.parametrize("change", [
    {"record_id": " "}, {"source": ""}, {"environment": ""}, {"resource_id": " "},
    {"correlation_id": "bad id"}, {"lineage_id": ""}, {"policy_version": ""},
    {"schema_version": 1}, {"created_at": "bad"}, {"created_at": "2026-01-01T00:00:00"},
    {"created_at": "1700000000"}, {"expires_at": COMMON["created_at"]},
    {"expires_at": "2024-01-01T00:00:00Z"}, {"priority": True}, {"constraints": [""]},
    {"authorized": True}, {"tool": "anything"}, {"command": {}}, {"state": "approved"},
])
def test_invalid_goal(change):
    with pytest.raises(ValidationError):
        decode(Goal, dict(GOAL, **change))


@pytest.mark.parametrize("model,data,field", [
    (Goal, GOAL, "schema_version"), (DecisionRecord, DECISION, "evidence"),
    (EvidenceRef, EVIDENCE, "reference"), (Outcome, OUTCOME, "evidence"),
])
def test_required_fields(model, data, field):
    with pytest.raises(ValidationError):
        decode(model, {k: v for k, v in data.items() if k != field})


@pytest.mark.parametrize("evidence", [
    [], [dict(EVIDENCE, state="unknown")], [dict(EVIDENCE, environment="other")],
    [dict(EVIDENCE, created_at="2025-01-01T00:00:00Z", expires_at=NOW.isoformat())],
])
def test_evidence_is_never_assumed(evidence):
    assert not review(decode(DecisionRecord, dict(DECISION, state="recommended", evidence=evidence)))
    assert review(decode(DecisionRecord, dict(DECISION, state="recommended")))


def test_proposals_and_outcomes_are_distinct():
    assert not review(decode(Outcome, OUTCOME))
    for model, data in [
        (EvidenceRef, dict(EVIDENCE, reference=" ")), (ActionIntent, GOAL),
        (ActionIntent, dict(INTENT, decision_id="")), (ActionIntent, dict(INTENT, authorized=True)),
        (Outcome, dict(OUTCOME, state="acknowledged")),
    ]:
        with pytest.raises(ValidationError):
            decode(model, data)
