# In-process advisory goals

The [optional service](../README.md#optional-agentic-orchestrator) still starts
with no assignments, listeners or background work. Its health check tests only
PID 1. The image includes `goals.py` for direct use in Python. The lifecycle
shell never accepts goals over the network, CLI or environment.

Run this example from the repository root with Python 3.11 and the standard library.

```python
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from agentic_orchestrator.goals import GoalBook, Proposal

now = datetime(2026, 1, 1, tzinfo=timezone.utc)
book = GoalBook(lambda: now, {"alice": ("operator", {("lab", "node:3")})})
draft = Proposal(
    record_id="goal-1", owner="alice", source="operator", environment="lab",
    resource_id="node:3", objective="Review gain variation", constraints=("Hold",),
    priority=10, budget=3, freshness_seconds=60, created_at=now,
    expires_at=now + timedelta(hours=1), policy_version="p1",
    correlation_id="request-1", lineage_id="trace-1", state="draft",
)
book.create("alice", draft, "create-1")
book.update("alice", replace(draft, state="active"), 1, "activate-1")
assert book.inspect("goal-1").revision == 2
book.cancel("alice", "goal-1", 2, "cancel-1")
assert book.inspect("goal-1").terminal_reason == "cancelled"
```

## Boundaries and transitions

- Trusted embedding code supplies the clock, owner-to-source assignments,
  exact (environment, resource) pairs and authenticated actor separately.
  Never derive these from a proposal. The book does no authentication.
  Only the assigned owner can write. No wildcards or inherited scopes.
  No goal grants control, model access, tool permissions or a right to act.
- An operator can create a draft or active record and activate a draft.
  Generated suggestions always stay draft. An operator can make an independent
  assignment with a new ID. Updates replace the proposal, preserving identity,
  owner, source, scope, creation time, lineage and policy version.
  Active records cannot return to draft.
- Use fixed-offset aware datetimes. The clock must be nondecreasing. Creation
  and updates require `created_at <= now < expires_at`. Each inspection and
  write checks expiry under the same lock as revision checks. No sweeper is
  needed. `expire(id)` confirms an elapsed deadline and rejects early expiry.
  Cancellation, revocation (`cancel(..., revoke=True)`) and expiry are final.
  Each yields `withdrawn` with a distinct local terminal reason.
- Revisions start at 1. Every accepted change increments once. Supply the
  latest revision for updates and cancellations. A stale revision raises
  `ValueError`. Reinspect before retrying a conflicting change. Successful
  retry IDs are unique across the book. Repeating the same request returns
  the **current** snapshot. Reusing the ID for another request fails.
  Unknown goals raise `KeyError`, invalid inputs and transitions raise
  `ValueError`, and unauthorized writes raise `PermissionError`.
- Priority is an integer from 0 to 100. Budget (review work units) and maximum
  evidence age (seconds) are positive integers and metadata only. Each
  snapshot lists other live records in the same scope, ordered by active
  operator, operator draft, then generated draft, with higher priority first
  and ascending ID for ties. Only an active operator goal can be preferred.
  These derived fields can change without revising the inspected goal.
- `snapshot.advisory()` returns a detached v1 Goal mapping. Contract tests
  validate it against the shared type. Keeping the client independent avoids
  installing the controller or its dependencies. Revisions, terminal reasons,
  owner, budget, freshness and conflicts stay local. Keep one book per process.
  Entries and retries stay in memory for its lifetime. A new book starts empty.
  There is no durable history, cross-process concurrency or restart recovery.

Run `python -m pytest -q tests/contracts/test_orchestrator_goals.py` in the
repository test environment. To roll back, bring down the optional service
and rebuild from the previous revision. No state migration is required.
