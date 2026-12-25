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
  Use the separate persistent book below for restart recovery.

Run `python -m pytest -q tests/contracts/test_orchestrator_goals.py` in the
repository test environment. To roll back, bring down the optional service
and rebuild from the previous revision. No state migration is required.

## Optional local storage

For an explicitly enabled standalone service, run from the repository root:

```sh
AGENTIC_ORCHESTRATOR_ENABLED=true docker compose -p aic-orchestrator \
  -f agentic_orchestrator/compose.yaml -f agentic_orchestrator/compose.persistence.yaml \
  up -d --build --wait --wait-timeout 60
docker compose -p aic-orchestrator -f agentic_orchestrator/compose.yaml \
  -f agentic_orchestrator/compose.persistence.yaml down
```

The override mounts a private named volume at `/state` and sets
`AGENTIC_ORCHESTRATOR_STORE` to that directory. Use a fresh project name
per independent store. Compose can provision the volume even for a disabled
container. Only an enabled process opens the checkpoint. Omit the override
for memory mode. Keep the volume (avoid `down -v`) and use the same project
and override to recover it. The shell checks the store and records elapsed
deadlines at startup, then waits for shutdown. It accepts no requests.
An unavailable, corrupt or incompatible store fails startup with code 1.
Stop the service and preserve the directory for inspection. There is no
migration, fallback to memory or automatic repair. Roll back by stopping
the service and rebuilding the previous revision without the override.

For direct use, substitute this book in the example above, supplying an
existing, dedicated local directory writable only by the service user:

```python
from agentic_orchestrator.storage import FileStore, PersistentGoalBook

book = PersistentGoalBook(lambda: now, {"alice": ("operator", {("lab", "node:3")})},
                          FileStore("/state"))
```

The local adapter follows the storage plugin's read/write signatures and
requires exclusive transactions and atomic replacement. It needs no controller
installation. Each operation takes a Linux directory lock, restores accepted
requests in order, and checks expiry with the supplied clock. Use a trusted
nondecreasing clock across restarts. The `agentic_orchestrator.goals` version 1
checkpoint stores proposals (including lineage), retry identities and terminal
changes. Revisions derive from the ordered changes. Current assignments come
only from the caller. Recovery never invokes external actions. There is no
decision queue, execution state or registration database access.

A synced staging file replaces `goals.json` atomically, followed by directory
sync. An interrupted write leaves the previous checkpoint or the complete new
one. After an ambiguous error, reopen and retry the identical request with the
same ID. Only the committed file is read. An empty directory starts a new book.
Use a trusted local POSIX filesystem supporting flock, rename and fsync.
The checksum detects accidental damage. It cannot authenticate a writer or
detect deletion or rollback of the whole store. Protect the volume and its
backups accordingly. History is unbounded and read in full on each operation,
so this adapter is intended for small books.
