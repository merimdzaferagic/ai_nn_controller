# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Immutable advisory records. No record grants permission to act."""

import re
from datetime import datetime
from typing import Annotated, Literal, Tuple, Union

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

Text = Annotated[str, Field(pattern=r"\S")]
CorrelationId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0"]
    record_id: Text
    environment: Text
    resource_id: Text
    source: Text
    policy_version: Text
    correlation_id: CorrelationId
    lineage_id: Text
    created_at: AwareDatetime = Field(strict=False)
    expires_at: AwareDatetime = Field(strict=False)

    @field_validator("created_at", "expires_at", mode="before")
    @classmethod
    def require_timestamp(cls, value):
        # Exclude implicit Unix epochs and sub-microsecond truncation.
        if isinstance(value, datetime):
            return value
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})", value
        ):
            raise ValueError("expected an ISO timestamp with offset")
        return value

    @model_validator(mode="after")
    def check_interval(self):
        if self.expires_at <= self.created_at:
            raise ValueError("expiry must follow creation")
        return self


class Goal(_Record):
    state: Literal["draft", "active", "withdrawn"]
    objective: Text
    priority: int
    constraints: Tuple[Text, ...]


class EvidenceRef(_Record):
    state: Literal["observed", "unknown"]
    reference: Text


class DecisionRecord(_Record):
    state: Literal["recommended", "deferred", "rejected"]
    goal_id: Text
    rationale: Text
    evidence: Tuple[EvidenceRef, ...]


class ActionIntent(_Record):
    state: Literal["proposed"]
    decision_id: Text
    proposal: Text


class Outcome(_Record):
    state: Literal["achieved", "missed", "unknown"]
    intent_id: Text
    evidence: Tuple[EvidenceRef, ...]


def eligible_for_review(
    record: Union[Goal, EvidenceRef, DecisionRecord, ActionIntent, Outcome],
    *, now: datetime, environment: str, resource_id: str
) -> bool:
    """Check local advisory relevance only. Never resolves references or authorizes."""
    if now.utcoffset() is None:
        raise ValueError("review requires a timezone-aware clock")
    if (
        record.schema_version != "1.0"
        or record.environment != environment
        or record.resource_id != resource_id
        or not record.created_at <= now < record.expires_at
    ):
        return False
    if isinstance(record, (DecisionRecord, Outcome)):
        if record.state not in ("recommended", "achieved", "missed") or not record.evidence:
            return False
        return all(
            eligible_for_review(item, now=now, environment=environment, resource_id=resource_id)
            for item in record.evidence
        )
    return record.state in ("active", "observed", "proposed")
