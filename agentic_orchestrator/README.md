# In-process advisory goals

The [optional service](../README.md#optional-agentic-orchestrator) starts by default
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
deadlines at startup, then waits for shutdown. With default settings it accepts no requests.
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

## Local inspection

The default Compose project stays offline and passes neither inspection flag.
With the service enabled, set `AGENTIC_INSPECTION=true` inside the container
to serve a JSON snapshot on a Linux abstract Unix socket. It writes one
snapshot on connect and closes without reading input. Use a dedicated
network namespace. Anyone sharing it can read the snapshot. No HTTP route,
stock plugin or controller tool is installed.

From the repository root, build and run the standalone image on Linux.
Wait for the observe-only startup line in the logs before connecting.

```sh
docker build -t local-observer agentic_orchestrator
docker run -d --name observer --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges -e AGENTIC_ORCHESTRATOR_ENABLED=true \
  -e AGENTIC_INSPECTION=true local-observer
docker logs observer
docker exec observer python -I -S -c '
import socket
with socket.socket(socket.AF_UNIX) as s:
    s.connect("\0agentic_orchestrator.inspection.1")
    print(s.makefile().read())'
docker stop observer
docker rm observer
```

The snapshot shows up to 32 local records in creation order and flags
truncation. With persistence these are startup records. An external writer's
later changes require a restart. Expiry is projected at read time without
committing a new revision. Decisions and recommendations are null because
this observer produces neither. The last event is historical even when a
subsequent read fails. Check the reason and source timestamp (Unix seconds).

### Synthetic measurement fixture

For an isolated test only, add `-e AGENTIC_SYNTHETIC_MCP=true` to the run
command above. Both flags accept only literal true or false. A synthetic
read requires inspection. Keep network mode none and the store disabled.
Before the inspection step, start this disposable fixture on the observer's
loopback. It shares only the isolated network namespace. Stop and remove
the fixture before stopping the observer.

```sh
docker build -t synthetic-read -f - . <<'DOCKER'
FROM python:3.11-slim
COPY controller_components/ai_nn_controller /pkg
RUN pip install /pkg
COPY --chmod=0444 tests/integration/inspection_fixture.py /fixture.py
USER 10001:10001
CMD ["python", "/fixture.py"]
DOCKER
docker run -d --name synthetic --network container:observer --read-only \
  --cap-drop ALL --security-opt no-new-privileges synthetic-read
# Repeat the inspection step after a poll, then clean up.
docker stop synthetic
docker rm synthetic
```

The fixed target is `127.0.0.1:8765/mcp/message`. The client uses the
repository's JSON-RPC POST dialect, including its `initialized` spelling and
empty envelope, followed by `tools/list` and `tools/call`. This is specific
to the bundled server. Its SSE feed publishes status and tools. Neither
that feed nor the convenience REST list implements a full standard MCP
transport. No general MCP compatibility or authenticated identity is claimed.

The fixture uses the existing generator and router, exposes only the message
route and independently rejects calls outside `Synthetic_get_measurements`
with integer `node_id=3`. Omitting the optional selector would otherwise
return the entire map. The client checks the complete input schema on each
poll and retry and accepts only a successful scoped result with finite gain
and observation time. Names, discovery metadata and annotations grant no
authority. The stock registry dispatches calls by name and its convenience
route can bypass a message-only check. A live deployment would require
separately reviewed identity and authorization across all dispatch paths.

One poll runs at a time with a one-second deadline per attempt, at most
one transport retry after 100 ms and a two-second pause between polls.
Malformed replies fail closed. No URL or tool selection input is accepted.
The observer has no command path. Remove the flags and recreate to disable.

The local single-loop intake holds 32 pending telemetry scopes and 32
critical events separately. Only newer telemetry for the same source,
environment and identity replaces a pending sample. The latest 32 consumed
scopes support duplicate suppression. Samples expire after five seconds,
checked again at consumption. Cancellation, revocation and expiry take
priority and block their scope. Overflow of critical capacity or the 32
blocked scopes latches degradation and withholds all telemetry. Rebuild
the intake only from resynchronized trusted state. There is no remote
reset, critical event feed or replay. The synthetic poller supplies
telemetry only. Restart clears transient observations and rediscovers
the fixture without restoring any authority.

### Evidence from the synthetic read

Run the two-container fixture above and read the inspection socket. After
a successful poll, `last_event` retains its historical shape. The additional
`evidence` field contains a current record with local `ingested_at` and the
source's immutable `evidence`. It is null on startup, expiry, failure,
revocation or degradation. Times are Unix seconds. The source supplies a
unique reference per observation, environment type and ID, source ID,
provenance and the half-open interval [observed_at, valid_until). The scoped
tool call fixes the resource to node 3. The fixture emits a new synthetic
observation on each call. There is no model, policy, transaction or quality
estimate attached to it. Unknown optional fields are null.

The controller queues the measurement payload without the original envelope.
An ordinary payload, a legacy two-field fixture or an ACK cannot establish
the missing source, time or lineage. The reader abstains when required fields
are missing or inconsistent. Rebuild both fixture and observer together.
Neither a polling timestamp nor an HTTP request ID substitutes for source data.

For direct use, trusted setup creates a separate in-memory `Ledger` for each
(environment type, environment ID) namespace. Types are physical, simulated,
twin and synthetic. Only the fixed synthetic namespace has a running adapter.
Bind each source once as a measurement or receipt producer and keep its
opaque process-local credential with that adapter. Credentials never travel
in records. Separate ledgers share neither data nor credentials. These checks
assume trusted setup and sources, and provide no remote authentication.

Each ledger holds up to 32 records. A reference is unique within that
dataset. A source must never reuse it. At capacity the oldest entry can
leave only after the five-second maximum freshness window. Restart clears
history and replay protection. Derived measurements name a transformation
and distinct earlier source references from the same ledger and resource.
They cannot outlive their parents. Optional confidence and fidelity range
from zero through one. Model and policy versions are identifiers.

`Ledger.outcome(receipt_ref, observation_ref)` needs an independently bound
raw measurement taken after the ACK, with matching resource and explicit
correlation, both still valid. It returns a separate observed gain or None.
This establishes neither causation nor success. The fixture has no command
path and never infers a correlation from timing.

## Optional exact retrieval

Goal storage and historical references have independent selectors. Set them
on the standalone process, or pass them in a mapping to `configure`.
The original Compose files are unchanged. For example, from this directory:

```sh
AGENTIC_ORCHESTRATOR_ENABLED=true AGENTIC_GOAL_BACKEND=memory \
AGENTIC_MEMORY='{"backend":"memory","orchestrator":"observer","environment_type":"synthetic","environment_id":"lab"}' \
python -I -S main.py
```

With the service absent or disabled, no configuration or file is opened.
When enabled, the service validates the chosen adapters before readiness.
Queries are local Python calls only. The lifecycle process has no query
listener, assignments or automatic retrieval job. Inspection and the
synthetic evidence ledger remain separate. There is no model or external
database dependency.

- `AGENTIC_GOAL_BACKEND` accepts `memory` or `file`. Omit it for the original
  behavior (in process unless `AGENTIC_ORCHESTRATOR_STORE` is set).
  Only file mode accepts and requires that absolute directory. Use the
  existing dedicated directory for recovery. An empty directory starts a
  new book. Never switch directories to recover a missing checkpoint.
- Omit `AGENTIC_MEMORY` or set `{"backend":"off"}` to disable retrieval.
  Otherwise provide a JSON object with orchestrator, environment_type and
  environment_id as above. The default backend for this object is
  `memory` (an immutable tuple supplied by trusted embedding code).
  For a read-only local file use e.g.
  `{"backend":"file","path":"/history/refs.json","orchestrator":"observer","environment_type":"synthetic","environment_id":"lab"}`.
  Keep this regular file outside the checkpoint directory. No path is
  accepted for in-process memory. Unknown keys and duplicate JSON keys
  fail closed. Configuration is limited to 4096 characters.

Run this example from the repository root:

```python
from dataclasses import asdict
from datetime import datetime, timezone
import json
from agentic_orchestrator.memory import Query, Reference, configure

space = dict(orchestrator="observer", environment_type="synthetic", environment_id="lab")
key = dict(**space, goal="g", scope="node:3")
row = Reference(**key, event="e1", decision="d1", category="evidence",
                observed_at=98, valid_until=103, confidence=.8,
                provenance="meter", revoked=False)
clock = lambda: datetime.fromtimestamp(100, timezone.utc)
book, memory = configure({"AGENTIC_MEMORY": json.dumps(space)}, clock, {}, (row,))
query = Query(**key, max_age=3, min_confidence=.8, budget=1)
assert memory.retrieve(query) == (row,)
snapshot = json.dumps(dict(namespace="agentic_orchestrator.memory",
                           version=1, records=[asdict(row)]))
```

A trusted producer owns the snapshot above and must verify attribution,
revocation and provenance before supplying it. A reference identifies a
unique event and its associated decision. Multiple events may refer to a
decision. IDs use the goal identifier grammar. Bind each source to one
Orchestrator and one environment type and ID. Never reuse IDs or replay
older snapshots. Types match the ledger. Namespace checks isolate data,
they do not authenticate a source. Category is one of `evidence`, `lesson`,
`operator_constraint`. All are historical references only. None is a
current measurement, goal assignment, policy, permission or tool input.

The single-reader adapter scans at most 32 references and returns up to
the requested integer budget (1–32), newest first then ascending event ID.
Goal and scope match exactly. Confidence must meet the inclusive threshold
(both in [0, 1]). Times are Unix seconds from a trusted nondecreasing UTC
clock. Observation must be at or before now. Both expiry and maximum age
are exclusive, with positive intervals capped at five seconds as for the
ledger. Future, stale, expired and revoked references are omitted. Invalid
queries or snapshots and read failures raise ValueError or OSError. Withhold
results on error. Never reuse earlier results or fall back to another source.

For the tuple backend, discard the adapter and its input on revocation,
deletion or restart. Rebuild only from a current trusted snapshot. For the
file backend (at most 65536 bytes), the producer atomically replaces the
whole JSON document on change and removes expired records. Use an empty
records list to clear it. Removing the file makes retrieval unavailable on
the next read. The reader never writes or migrates either source. Expiry
filters access and does not erase producer data. Stop before switching
backends. Explicitly export and validate any required data separately,
or deliberately start empty and retain the prior store for rollback.

### Adapter extension contract

Register reviewed factories only in `memory.py`. No dynamic imports from
configuration. A `_SOURCES` factory accepts the input tuple and its own
strictly named options, rejects conflicting inputs and returns a zero-argument
reader of a bounded tuple of immutable Reference values. Validate format,
namespace and schema on each read. Use Exact for all query rules and the
Retrieval protocol for consumers. A `_GOALS` factory takes the UTC clock
and trusted assignments and returns a GoalBook. Durable implementations
must preserve the existing Store transaction, revision, retry, namespace
and version guarantees. Add explicit option validation and run the same
contract tests for each implementation, including restart and failure.

## Offline memory benchmark

`memory_benchmark` asks whether a compact copy of feature vectors is worth
keeping beside the exact references. On this synthetic workload it is not.
**Keep `Exact` only.** The module is a research example, off by default, outside
the service image and not selectable through `AGENTIC_MEMORY`. It needs only the
standard library. From the repository root, on Python 3.11 or later:

```sh
python -m agentic_orchestrator.memory_benchmark          # about 25 seconds, prints JSON
python -m agentic_orchestrator.memory_benchmark --quick  # small run, not a result
```

### What is compared

- **Exact** is the retrieval above, ordered by recency. It never sees the query vector.
- **Full** ranks 64-bit vectors by distance. It is the reference for ranking quality.
- **1, 2, 4 and 8 bit** variants rank vectors stored as uniform cells. Each
  dimension's range comes from training examples only.

References carry no vectors, so the fixture supplies them in a separate table.
Every ranked variant uses the same `Advisor`. A ranking is an untrusted hint.
After ranking, `Exact` rereads the current source and applies its namespace, goal,
scope, age, expiry, confidence and revocation rules. A hint must also match a
SHA-256 fingerprint of the whole current record. A changed, missing or colliding
record therefore cannot be returned through an old hint. Results are the
trusted `Reference` objects, never decoded data, and always `authorized=False`.

Each synthetic episode holds 32 references in 16 dimensions, close topic pairs,
contradictory advice, unknown queries and records that expired, changed,
disappeared or were revoked after indexing. Training uses 40 episodes (seed 1).
The held-out set has 200 others (seeds 101 to 105) with 2000 queries. All variants
share the queries, snapshot, clock and budget of three. The toy decision repeats
unanimous historical advice or abstains. A needless abstention costs 1 and wrong
advice costs 4. The rule for choosing a width, the costs and the acceptance
conditions were fixed before the held-out run. Training selected 8 bits.

### Held-out results

| Variant | Ranking recall@3 | Error | Returned | False matches | Right / abstained needlessly / wrong | Toy cost | Vector bytes | Total bytes | Latency p50 / p95 (µs) |
|---|---|---|---|---|---|---|---|---|---|
| Exact | n/a | n/a | 6000 | 5400 | 586 / 1405 / 9 | 1441 | 0 | 10303 | 119 / 149 |
| Full | 1.000 | 0.000 | 3910 | 174 | 1807 / 164 / 29 | 280 | 4096 | 15679 | 222 / 262 |
| 8-bit | 0.990 | 0.033 | 3896 | 177 | 1800 / 170 / 30 | 290 | 512 | 12351 | 340 / 389 |
| 4-bit | 0.917 | 0.120 | 4188 | 317 | 1706 / 262 / 32 | 390 | 256 | 12095 | 341 / 391 |
| 2-bit | 0.775 | 0.455 | 3419 | 493 | 1455 / 459 / 86 | 803 | 128 | 11967 | 327 / 376 |
| 1-bit | 0.704 | 0.949 | 3066 | 588 | 1258 / 661 / 81 | 985 | 64 | 11903 | 320 / 372 |

Ranking recall is agreement with Full on the top three. Error is the root mean
square difference from the original vector, whose values have a standard deviation
near 1. False matches are eligible references about another topic, counted after
the distance limit. Bytes are per episode and include the JSON source, event IDs,
fingerprints and ranges. Latency is one process on a shared cloud CPU with
Python 3.12, including requalification, so compare rows rather than machines.

- No variant returned an ineligible or altered record. Without requalification,
  Full and 8-bit would each have placed 1895 ineligible, missing or changed records
  among their 6000 top-three results. Compression did not cause these. Stale indexes did.
- 8-bit nearly matches Full, with a cost of 290 against 280. That gap is small,
  but it is not a gain. Narrower codes rank and decide worse.
- 8-bit saves 87.5% of vector bytes but only 21% of the total. The source and
  fingerprints remain, so even free vectors would save just 26% here. It is 20%
  larger than Exact alone.
- Decoding in Python makes every compact variant slower than Full. Both are slower
  than Exact, which must run anyway.
- Exact scores poorly on this toy task because recency ignores the topic. The
  generator builds topics into the vectors, so this does not show that real
  references have useful vectors or that similarity should replace recency.

The compact variant failed four of its six conditions: cost and wrong advice no
higher than Full, total bytes at least 25% lower, and median latency no higher.
It passed on ranking recall and on cost below Exact. The storage condition was
nearly out of reach at this record size, but the other three fail without it.
Reconsider only with a real source of vectors and far more than 32 references per
namespace. Neither exists here.

### Using the adapter

`Advisor(exact, load, enabled=False, max_distance=None, fallback=False)` takes an
existing `Exact` and a function that returns an `Index`. While off it opens
neither. Every `set_enabled` call drops the index, and enabling loads it again.
An index that fails, or returns malformed or more than 32 hints, gives no
references and the reason `unavailable`. Only an owner who sets `fallback=True` gets
`Exact` order instead, marked `exact-fallback`. Invalid queries, source failures and
clock rollback raise as they do from `Exact`, with or without the fallback. Calls are
synchronous, so a backend that hangs is not interrupted. The caller supplies
trusted Python objects. Nothing here authenticates them, saves an index, updates
memory or issues a command. The results cover synthetic data only and say nothing
about network performance.

Run `python -m pytest -q tests/contracts/test_orchestrator_memory_benchmark.py` in
the repository test environment.

## Offline matched evaluation

`research_evaluation` asks when the shadow scheduler gives better advice than a
short conventional rule, and when another reading or a slower decision is worth
its delay. On this synthetic workload the scheduler shows no advantage.
**Keep the conventional rule**, with the scheduler as an optional shadow example.
The module sits outside the service image and starts nothing. It needs only the
standard library. From the repository root, on Python 3.11 or later:

```sh
python -m agentic_orchestrator.research_evaluation              # about 40 seconds, prints JSON
python -m agentic_orchestrator.research_evaluation --quick      # small run, not a result
python -m agentic_orchestrator.research_evaluation --calibrate  # repeat the tuning
```

### What is compared

Each episode has eight decisions about raising a toy setting. A hidden state says
whether raising is right. One to three units of demand accrue over each decision's
window and are served only while the setting is right, so a late raise serves less.
The unit is synthetic. It is not traffic, throughput or energy.

| Arm | What it does |
|---|---|
| `hold` | Never raises |
| `threshold` | Raises above a threshold after one reading |
| `threshold-raw` | The same, without checking age, source or format |
| `poll` | Always asks for a second reading |
| `band` | Asks for a second reading only near the threshold. The conventional reference |
| `mock`, `deterministic` | The two scheduler modes as shipped |
| `shadow` | The scheduler with the band rule as its planner |
| `shadow-split` | The same, but the caller asks for a reading only when the rule is undecided |
| `event` | `shadow-split`, woken by the scheduler's own gain-change trigger |

- Every arrival, reading, delay, fault and interruption comes from a hash of its
  own episode, event and name. No arm can shift another arm's events. The run stops
  if traces, budgets or splits do not match, or if a policy reads the answers.
- All arms share one rule, four extra readings and twelve calls per episode.
  Refusals, abstentions and silence count as holding and stay in every denominator.
- The rule was tuned for `band` on 100 calibration episodes per scenario. The
  results below use 200 other episodes per scenario. The arms, measures and
  decision rule were fixed before those episodes were generated.

### Held-out results

Share of demand served. The last column is the primary comparison, paired by
episode, with a 98.75% bootstrap interval for four comparisons.

| Scenario | `hold` | `threshold` | `poll` | `band` | `shadow` | `event` | `shadow` minus `band` |
|---|---|---|---|---|---|---|---|
| Clean | 0.637 | 0.784 | 0.788 | 0.797 | 0.804 | 0.688 | +0.007 (-0.005 to 0.019) |
| Tight deadlines | 0.578 | 0.772 | 0.716 | 0.776 | 0.772 | 0.635 | -0.004 (-0.012 to 0.005) |
| Noisy readings | 0.657 | 0.690 | 0.703 | 0.712 | 0.706 | 0.671 | -0.006 (-0.020 to 0.009) |
| Faulty inputs | 0.623 | 0.755 | 0.749 | 0.768 | 0.765 | 0.688 | -0.004 (-0.013 to 0.005) |

- **No scenario shows a difference between `shadow` and `band`.** The intervals are
  too wide to call them equal within 0.01. `shadow` used two to three times as many
  extra readings, because the reply `observe` cannot separate "hold" from "ask again".
- `shadow-split` makes exactly the choices of `band`. The scheduler neither helps nor
  harms the rule inside it. Each call took about 100 µs against 2 µs for the rule.
- A selective second reading helped with noisy readings (+0.022, 0.010 to 0.035) and
  faulty inputs (+0.014, 0.002 to 0.026). Always asking hurt under tight deadlines
  (-0.056, -0.074 to -0.038).
- Delay is expensive. One assumed tick per planner call cost `shadow-split` 0.011 to
  0.065, and two ticks 0.018 to 0.126. Under tight deadlines even perfect advice two
  ticks late does worse than `band` (-0.053, -0.083 to -0.024).
- `event` stayed silent on 46% to 70% of decisions and served less than `band` everywhere.
  `mock` always proposes a raise and served less than `hold`. `deterministic` never
  proposes, so it equals `hold`.
- Input checks brought no measurable gain in service here (+0.003, -0.010 to 0.016),
  since old readings still carry information. Without them, 115 raises relied on
  unusable readings and harmful raises rose from 119 to 179.

Only the first point has a corrected interval. The rest are descriptive, at 95%.

### Toy effects and faults

A separate path sends each proposed raise through the existing
[lifecycle](#offline-cancellation-and-re-enable), with a fresh fixture, one owner
approval and an independent check. An effect counts only when a separate observer
reads the toy score in time. An acknowledgement alone earns nothing. With faulty
inputs, `band` proposed 445 raises: 288 verified (24 harmful), 101 refused, 27 lost,
28 confirmed too late and 1 unresolved. Behind this owner `shadow` served about 0.01
more than `band` in the clean and noisy scenarios. A later exploratory check got
about as much or more from the plain rule with a lower threshold and half the
readings, so this reflects proposing more often behind a strict check, not the scheduler.

`research_faults` runs 48 fixed cases over the existing components: bad evidence, a
mismatched twin, withdrawn goals and grants, duplicate or reordered input, lost and
contradictory outcomes, spent budgets, competing goals, cancellation, restart and
planner failure. All 48 gave the stated safe outcome. That is not a failure rate.

### Limits

- The rule, demand model, noise and delays are invented. Other settings could change
  the ranking. No model, token, energy, network or physical result is included.
- The [twin](#optional-isolated-amp1-twin) appears only in the fixed cases. Its
  adapter holds the answers to its two examples, so using it in the scored
  comparison would leak them. Two reviewers appear there too, since both see one reading.
- Planner ticks are assumptions. Wall-clock times come from one process on a shared
  cloud CPU with Python 3.12 and vary by machine. Scores do not.

Run `python -m pytest -q tests/contracts/test_orchestrator_research_evaluation.py` in
the repository test environment.

## Local planner cooperation

Run this example from the repository root with Python 3.11. The fixture owner
binds each planner to one goal, resource, environment, measurement source and
counterparty. Only the owner passes the exact Peer handle to receive. A name
or role in a message cannot stand in for that handle. The second planner sees
the first recommendation and can disagree. Neither receives the books or a
tool interface.

```python
import asyncio
from datetime import datetime, timezone

from agentic_orchestrator.commitments import Capacity, Claim, CommitmentBook
from agentic_orchestrator.cooperation import Exchange, Peer
from agentic_orchestrator.evidence import Evidence, Ledger
from agentic_orchestrator.goals import GoalBook, Proposal


def utc(t=100):
    return datetime.fromtimestamp(t, timezone.utc)


class Reviewer:
    capabilities = ("review",)

    async def plan(self, request, prior):
        if request.measurement.gain > 2:
            return "observe"
        return prior.intent if prior else "review"


scope = ("lab", "pool")
goals = GoalBook(utc, {"alice": ("operator", {scope})})
goals.create("alice", Proposal("goal", "alice", "operator", *scope, "Inspect", (),
             5, 2, 5, utc(), utc(150), "p1", "trace", "line", "active"), "create")
ledger = Ledger("synthetic", "lab", lambda: 100)
ledger.append(ledger.bind("sensor", "measurement"),
              Evidence("synthetic", "lab", "sensor", "sample", "pool",
                       "measurement", 100, 105, "fixture", 1.0))
book = CommitmentBook(utc, goals, {"app": "alice"}, "meter", enabled=True)
book.qualify(Capacity(*scope, 10, False, 1, "meter", "p1", utc(), utc(150)))
book.propose("alice", Claim("job", "goal", 1, "alice", "app", *scope,
                            utc(), utc(140), 6, "p1", "corr"))


async def compare():
    for routes in [(("a", "desk"),), (("a", "b"), ("b", "a"))]:
        peers = tuple(Peer(name, target, scope, Reviewer(), "goal", "sensor")
                      for name, target in routes)
        run = Exchange(goals, ledger, book, lambda: 100, "job", "sample",
                       peers, budget=2, enabled=True)
        for peer in peers:
            message = await run.step()
            assert message and run.receive(peer, message)
        print(run.spent, run.reason, run.authorized)


asyncio.run(compare())
```

With identical evidence and a ceiling of two decisions, the outputs are
`1 review False` and `2 review False`. Each participant has one scheduler
step with two symbolic tokens. The pair adds one review and one delivery.
This comparison measures work only. The caller must budget any new sessions
separately. Each session has a fresh local identity, one pending slot, at
most two accepted messages and no forwarding or retries. The pair's return
message ends the review. The solo destination `desk` is reserved for the caller.

Use trusted, cooperative Python adapters advertising only the local review
capability. This check is separate from application MCP discovery. The
scheduler supplies a synthetic measurement and accepts only `review` or
`observe`. Use the same trusted clock and GoalBook throughout. The timeout
bounds each scheduler wait and the session deadline, checked on caller steps
and delivery. A blocked event loop cannot preempt arbitrary Python. Call
`disconnect(peer)` or `disable()` to withdraw a session. Pending work is
discarded. Recreate bindings and requalify evidence after restart.

Only unanimous advice on a still eligible proposal yields an intent. Other
reasons, including disagreement, silence and unknown outcomes, mean hold.
Receipt records advice only. Commitment review can refresh expired records,
but this example never reserves capacity or verifies an effect. Decisions
are historical, confer no permission and cannot replace independent assurance.
The example defaults off, stays outside the service image and provides no
transport, peer authentication, persistent replay history or execution.

Run `python -m pytest -q tests/contracts/test_orchestrator_cooperation.py`.

## Local planning commitments

`commitments.CommitmentBook` records which goal plans to use how much of a
resource, and when. It finds claims that are valid alone but exceed a
separately supplied limit together. It is a caller-driven library, off by
default, outside the service image and not connected to the lifecycle shell.
A commitment is a planning record. It is not permission, a command, a
distributed lease or evidence that anything happened.

Run this example from the repository root with Python 3.11 and the standard library.

```python
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from agentic_orchestrator.commitments import Capacity, Claim, CommitmentBook, Settlement
from agentic_orchestrator.goals import GoalBook, Proposal

now = datetime(2026, 1, 1, tzinfo=timezone.utc)
hour = now + timedelta(hours=1)
scope = {("synthetic", "pool")}
goals = GoalBook(lambda: now, {"alice": ("operator", scope), "bob": ("operator", scope)})
goal = Proposal("goal-a", "alice", "operator", "synthetic", "pool", "Local analysis",
                ("At most 10 units",), 5, 1, 60, now, hour, "p1", "req-a", "trace-1", "active")
goals.create("alice", goal, "create-a")
goals.create("bob", replace(goal, record_id="goal-b", owner="bob", priority=3), "create-b")

book = CommitmentBook(lambda: now, goals, {"app-a": "alice", "app-b": "bob"},
                      "meter-1", enabled=True)
limit = Capacity("synthetic", "pool", 10, False, 1, "meter-1", "p1", now, hour)
book.qualify(limit)  # from the independent verifier, never from a claim

first = Claim("claim-a", "goal-a", 1, "alice", "app-a", "synthetic", "pool",
              now, now + timedelta(minutes=30), 6, "p1", "corr-a")
second = replace(first, claim_id="claim-b", goal_id="goal-b", owner="bob",
                 app="app-b", correlation_id="corr-b")
book.propose("alice", first)
book.propose("bob", second)
assert book.commit("alice", "claim-a", 1, 1).verdict == "recommend"
advice = book.commit("bob", "claim-b", 1, 1)  # 6 + 6 exceeds 10
assert (advice.verdict, advice.reason) == ("hold", "commitment")
assert advice.conflicts == (("claim-a", 2),) and not advice.authorized

# Work sent elsewhere stays unresolved, even after its plan is cancelled.
book.report_submitted("alice", "claim-a", 2)
book.cancel("alice", "claim-a", 3)
assert book.commit("bob", "claim-b", 1, 1).reason == "unresolved"
now += timedelta(seconds=1)
book.settle(Settlement("claim-a", "corr-a", "meter-1", "no-delivery", now))
assert book.commit("bob", "claim-b", 1, 1).verdict == "recommend"
```

### Rules

- Trusted embedding code supplies the actor, goal book, app owners, clock
  and one verifier identity that is neither an owner nor an app. The book
  authenticates nobody. A claim must name an active goal at its current
  revision with the same owner, scope and policy version, and must end no
  later than the goal. Priority comes from the goal, never from the claim.
- `propose` records a request without reserving anything. `commit` needs the
  current claim revision and capacity version, rechecks everything under one
  lock, and reserves only on `recommend`. Otherwise nothing changes. Claim and
  correlation IDs are single use. Replays and stale revisions raise `ValueError`.
- Windows are half-open. The test is peak demand at any instant still ahead,
  so adjacent windows and a total equal to the limit are compatible. An
  `exclusive` limit allows no overlap at all.
- A commitment is never displaced, including by a higher priority. Its owner
  can cancel it. Among pending claims, higher goal priority goes first, then
  goal ID, then claim ID. A preferred claim that cannot fit is skipped.
  Preference decides who waits. It grants nothing.
- Capacity must be known, fresh for the goal, inside its validity interval
  and on the same policy version. Each update needs a higher version. Missing
  or unusable evidence, or an unreadable goal, gives `hold`. If a later limit
  is lower, `review` holds the affected commitments but evicts none.
- Expiry, cancellation, revocation and any change to the goal close a plan
  and free its units. `report_submitted` marks work as unresolved. That holds
  every overlapping claim from the window start onwards, with no end, until
  the verifier settles it as `verified` or `no-delivery`. Settling spends the
  claim. A verified effect occupies its units until the window ends.
  `unknown`, `delivered` and `partial` keep the hold.
- Every `set_enabled` call, including a repeated one, closes all plans and
  discards capacity evidence. Unresolved and verified outcomes remain. Use new
  IDs and newly qualified evidence after enabling. A malformed value turns the
  book off.
- Units are abstract. The goal's review budget is a separate quantity and is
  not debited here.

`hold` can change with new evidence or when another claim ends. `refuse` means
the claim is closed, exceeds the whole limit, or does not match its goal or window.
Each result names the claims involved, their revisions and the evidence used.
It reflects one check, so an embedding caller must obtain an independent
admission decision afterwards. An `Advice` cannot serve as the conflict field
of a [shadow assessment](#independent-shadow-admission).

The book keeps 32 records and 32 resource scopes, evicts neither, and then
answers `full` or raises `ValueError`. Everything is in memory. Losing the
process loses unresolved records too, so escalate instead of starting a new
book as though the resource were free. This does not inspect or arbitrate
[controller commands](../docs/examples/conflict_mitigation.rst), and callers
who bypass it are not seen.

Run `python -m pytest -q tests/contracts/test_orchestrator_commitments.py` in
the repository test environment.

## Synthetic shadow scheduler

The in-process entry point is `scheduler.configure`. Trusted embedding code
supplies a settings mapping, an existing goal book, optional exact memory,
a synthetic ledger and a shared UTC clock. The lifecycle shell and inspection
loop stay idle with respect to scheduling. They have no assigned goals or
automatic input bridge. Setting a variable on the stock stack does nothing.

Run this example from the repository root with Python 3.11.

```python
import asyncio
from datetime import datetime, timedelta, timezone
from agentic_orchestrator.evidence import Evidence, Ledger
from agentic_orchestrator.goals import GoalBook, Proposal
from agentic_orchestrator.memory import Namespace
from agentic_orchestrator.scheduler import configure

now = datetime(2026, 1, 1, tzinfo=timezone.utc)
book = GoalBook(lambda: now, {"alice": ("operator", {("lab", "x")})})
book.create("alice", Proposal(
    "g", "alice", "operator", "lab", "x", "Review gain", (), 10, 3, 5,
    now, now + timedelta(minutes=1), "v1", "c", "l", "active",
), "create")
ledger = Ledger("synthetic", "lab", now.timestamp)
sensor = ledger.bind("sensor", "measurement")
t = now.timestamp()
ledger.append(sensor, Evidence("synthetic", "lab", "sensor", "sample", "x",
                               "measurement", t, t + 5, "fixture", gain=2))
for mode in (None, "off", "mock", "off", "mock", "deterministic"):
    settings = {} if mode is None else {"AGENTIC_SHADOW": mode}
    scheduler = configure(settings, book, None, now.timestamp)
    if mode in (None, "off"):
        assert scheduler is None
        continue
    scheduler.bind(ledger, Namespace("observer", "synthetic", "lab"))
    assert scheduler.offer("g", "sample", observe_at=t + 2) == "queued"
    decision = asyncio.run(scheduler.step())
    assert decision.trigger == "goal"
    assert decision.intent == ("review" if mode == "mock" else None)
    print(mode, decision)
```

- Use one event loop. Offer each new measurement by reference, including
  after a goal revision. Call `step()` on events and at observation deadlines
  (UTC seconds). It selects one due preferred active goal by descending
  priority then ascending ID. An observation deadline requests another
  review of current evidence. Callers must supply fresh evidence and drive
  the clock. There are no scheduled wakeups or automatic retries.
- Each goal retains one latest sample and the earliest pending deadline.
  A new revision starts a new comparison. Absolute gain deviation from
  the first selected sample triggers at 1 and rearms at or below 0.5.
  A 250 ms minimum interval separates reviews within a revision.
  Call `cancel(goal_id)` to stop local work for the session. GoalBook
  withdrawal also invalidates pending results. Its normal inspect operation
  can record expiry. Use the same trusted namespace and clock throughout.
- For custom limits or an injected cooperative async test double, construct
  `Scheduler(book, ledger, space, clock, memory, adapter=...)` directly.
  By default a session tracks up to 32 goal IDs including cancelled IDs,
  with one outstanding adapter task, a one-second response timeout and
  32 symbolic tokens. Each attempt spends one goal budget unit. The mock
  reserves one token per measurement, memory reference and reply. These
  are fixture units. No provider tokenizer or real inference is involved.
  Timeouts cancel the task and retain its slot until it exits. Blocking
  Python code and synchronous local store reads cannot be preempted.
- Deterministic mode reports a trigger with `no_backend`. Only exact
  `review` and `observe` replies can become advisory intents. A changed
  selection, superseded measurement, changed memory result or failed
  re-read withholds the intent. Consume decisions immediately. Results
  carry no authority and have no execution path. There is no tool call,
  policy learning, remote adapter or app integration.
- Restart with a fresh scheduler to clear all local work and accounting.
  Never restore pending decisions. Omit the setting or use `off` to
  disable the factory. Stop any previous session before replacing it.

## Offline workflow review

Call the local Python client explicitly from the repository root or the
standalone image. This is separate from service startup. The default and
`off` return no report. Unknown modes and invalid enabled requests raise
`ValueError`. No dependencies or persistent state are added.

```python
from agentic_orchestrator.skills import Approval, Lesson, review

lesson = Lesson("gain-review", "1.0.0", "synthetic-fixture/node:3", "fixture-v1", 100, 5)
request = dict(name="gain-review", version="1.0.0", scope="synthetic-fixture/node:3",
               now=101, lesson=lesson)
assert review(**request) is None
assert review(mode="synthetic", **request).guidance is None
# A separate synthetic reviewer input, never derived from the replay result.
record = Approval(lesson, "reviewer", 101)
print(review(mode="synthetic", approval=record, **request))
```

One call checks one lesson and at most one exact review record. Supply
trusted integer UTC seconds and discard the result after use. A lesson
expires after five seconds. The fixture compares integer gain against an
inclusive cutoff from 1 through 10. Scores are (correct, total) on two
replay cases and four disjoint holdout cases with fixed reference labels.
Both must be perfect and the record must be approved for guidance to appear.
Approval describes the supplied record even when verification fails.

The specialist description is informational. Neither it nor a tool listing
can select a workflow. Records, including guidance, are inert data and
grant no authority. The caller supplies reviewer identity and provenance.
There is no authentication, policy update, execution, inference or external
validation. These synthetic checks provide no operational assurance.

### Select a workflow and retain local reviews

The same client can select either entry in the closed fixture registry.
Gain review flags values at or above the cutoff. Signal review flags
values at or below it. Each has its own version, scope, provenance,
specialist description, reference labels and holdout. Tool names,
unlisted versions and cross-fixture lessons are rejected.

```python
from agentic_orchestrator.skills import Approval, Lesson, configure

assert configure() is configure("off") is None
session = configure("synthetic")
fixtures = (
    Lesson("gain-review", "1.0.0", "synthetic-fixture/node:3", "fixture-v1", 100, 5),
    Lesson("signal-review", "2.0.0", "synthetic-fixture/node:4", "signal-v2", 100, 3),
)
for item in fixtures:
    print(session.submit(item, now=101))
    assert session.guidance(item.name, item.version, item.scope, now=101) is None

# Only the first candidate receives a separate fixture review.
session.approve(Approval(fixtures[0], "reviewer", 102), now=102)
assert session.guidance("gain-review", "1.0.0", "synthetic-fixture/node:3", now=102) == fixtures[0]
assert session.guidance("signal-review", "2.0.0", "synthetic-fixture/node:4", now=102) is None
assert session.candidates(now=105) == ()
```

Use one caller and nondecreasing UTC seconds per session. Two candidate
slots and two separate approval slots are keyed by the exact registry
entries. A newer candidate invalidates prior guidance even if it fails
verification. Duplicate or older submissions raise. Approval must match
the current candidate, cannot predate submission, and repeats both checks.
Expiry removes both records. Discard the session when disabling or
restarting. The one-shot `review` API never writes a session.

Constructing a local approval stamps the current evaluator identity,
including the scoring revision and frozen reference cases. A changed
identity invalidates guidance even when the new scores are perfect.
Create a fresh reviewer record after reviewing the new evaluation. Bump
the scoring revision when changing evaluator logic. The identity is a
local comparison label and provides no authentication.

Candidate and approval records live only in this session. Each expires
with the lesson at observation time plus five seconds. Approval never
renews evidence freshness. The independent evidence ledger is untouched.

### DUMMY skill example for synthetic Amp1

This is a **DUMMY skill, synthetic only**. It is not a production optical
control skill. Run it explicitly from the repository root with Python 3.11+
and no third-party packages. Without an option it prints a disabled result.

```sh
python -S -m agentic_orchestrator.dummy_skill --fixture
```

The built-in node 3 fixture uses a fixed clock (101), observation time
100 and expiry 105. Its unitless score of 6 meets a toy cutoff of 5,
so the advisory says `review`. Lower scores suggest `observe`. The output
includes a pending candidate, two replay and four holdout results, and
no guidance. Neither recommendation triggers a tool or changes gain.

To inspect one saved node 3 frame from a read-only dummy broker observer,
save the raw line beginning with `3;` (no log prefix), then run

```sh
python -S -m agentic_orchestrator.dummy_skill --stock < amp1.frame
```

This reads at most 4097 bytes and rejects frames over 4096 bytes. Stock
Amp1 reports a random target, not a qualified measurement of gain or a
change. Expect `abstain` with reason `unqualified Amp1 target`. No source
binding, provenance or validity interval is inferred. A synthetic label
alone proves nothing. The stock path never creates a lesson and never
falls back to the built-in fixture.

To adapt the DUMMY example, vary the fixture score from 1 to 10 using
`replace(SAMPLE, gain=4)` in the example test. For another trusted synthetic
workflow, define its evidence contract, scope, version and independent
reference cases together. Keep the input source separate from the
reviewer. Do not relabel stock frames as trusted evidence.

### Optional isolated Amp1 twin

This offline example compares **unitless synthetic scores** for a toy
Amp1 hypothesis. It accepts no broker frames, device addresses or control
requests. The default stack and the standalone service start no twins.
Only the adapter ships in the standalone image. Each experiment runs in
its own disposable container, on a fresh instance ID. Keep the Docker
client outside both containers. Do not mount sockets, files or credentials.

From the repository root, with Docker Compose and Python 3 installed,
run the following in a fresh project. The explicit operator pipeline
passes a single versioned JSON request and reply via standard I/O.
The worker requires the exact canonical line emitted by the adapter.
Both sides read at most 4097 bytes and reject frames over 4096 bytes.

```sh
orchestrator() {
  docker compose -p amp1-review -f agentic_orchestrator/compose.yaml "$@"
}
AGENTIC_ORCHESTRATOR_ENABLED=true orchestrator up --build -d --wait
docker build --network none -t amp1-twin:v1 agentic_orchestrator/twin_fixture

adapter() {
  orchestrator exec -T agentic_orchestrator python -S -m agentic_orchestrator.twin "$@"
}
experiment() (
  id=$(python3 -c 'import uuid; print("twin-" + uuid.uuid4().hex)')
  adapter request "$id" "$1" |
    docker run --rm -i --name "$id" --network none --read-only --cap-drop ALL \
      --security-opt no-new-privileges amp1-twin:v1 "$id" |
    adapter review "$id" "$1"
)
adapter
experiment 1
experiment 2
orchestrator down
```

With no arguments the adapter reports disabled. The fixture clock reads
101 seconds. A local toy calibration at 100 expires at 105. At input 5,
the synthetic calibration pair (prediction 7, reference 6) gives a one-point
tolerance for this demonstration. This is no statistical confidence bound.
The local profile pins the model and configuration bytes by SHA-256,
the one allowed action and its input range. Revisit the calibration and
independent reference cases before changing either pin.

| Seed | Hold | Fixed | Prediction | Independent synthetic expectation | Result |
| --- | ---: | ---: | ---: | ---: | --- |
| 1 | 6 | 5 | 8 | 8 | Hypothetical, review only |
| 2 | 7 | 5 | 9 | 4 | Abstain despite apparent improvement |

The prediction must agree with the independent fixture within tolerance
and beat both baselines after subtracting that tolerance. An empty reply
or mismatched instance also yields abstention. Check Docker errors
separately. Discard interrupted experiments and use a new ID on retry.
There is no persisted state. The caller must enforce one use per ID.
IDs and digests correlate trusted local fixtures and provide no sender
authentication. Never import these results as observations, physical
validation or authorization to act.

## Independent shadow admission

From the repository root, run this offline example with Python 3.11 or later.
The [review module](../shadow_admission.py) is outside the planner and its
Docker image. Neither the controller nor the optional service loads it.
It needs no plugin, registration, network, storage or additional service.

```sh
python -S - <<'PY'
from dataclasses import replace
from shadow_admission import Assessment, Grant, Intent, ShadowAdmission

# Local fixture owner, independent of the planner
scope = Intent(1, "goal-1", "synthetic", "node:3", "raise-score", "p1")
grant = Grant("operator", scope, expires_at=110, revoked=False)
checks = Assessment(
    schema=1, intent=scope, path="validated-app", goal_active=True,
    goal_expires_at=108, source="dummy:3", observed_at=100,
    expected_score=8, fallback="hold", valid=True, safe=True, conflict=False,
)
review = ShadowAdmission(grant, checks, mode="shadow")

# The planner can propose only these six fields
proposal = dict(schema=1, goal="goal-1", environment="synthetic",
                target="node:3", action="raise-score", policy="p1")
print(review.evaluate(proposal, now=101))
print(review.evaluate(dict(proposal, approved=True), now=101))
print(replace(review, assessment=None).evaluate(proposal, now=101))
PY
```

Expect admit (shadow-only), deny (schema), then abstain (unavailable).
Every result has `authorized=False`. No result is a credential, command,
receipt or observation of an effect. The default mode is off. Rebuild the
snapshot for each review, including after revocation or restart. The caller
owns the clock and current grant. This fixture has no revocation feed.

The toy p1 policy permits review only for the exact Amp1 intent above
with a matching active goal and unexpired operator scope. It requires a
dummy observation less than five synthetic seconds old, an independently
estimated score of 7–10 and a hold fallback. Expiry is exclusive. A twin
prediction alone cannot supply an observation. Missing verification or
unusable evidence leads to abstention. A direct path, failed constraint,
conflict or incompatible proposal leads to denial.

### Relationship to controller checks

In `controller_components/ai_nn_controller/AicController.py`, both
`send_manual_control` and `process_commands` use app validation, policy and
arbitration. The independent fixture records their equivalents in `valid`,
`safe` and `conflict`. It never invokes a handler or mutates a running
arbitrator. An absent validator can pass, the policy engine checks a
blocklist and arbitration can allow last-write-wins. None establishes
operator scope, freshness, outcome safety or recovery. A conflict mitigator
also sees only the queues it captures.

These records simulate independent inputs. Python callers can fabricate
them, retain old snapshots or skip review. The path label models a bypass
test and provides no interception. Production enforcement would require
authenticated current inputs and independent checks at the validated
controller/app boundary across entry points. Legacy dispatch is unchanged.

## Guarded dummy application

The [offline fixture](../guarded_dummy.py) has one operation, raising a toy
score from 7 to 8 once. It runs in memory outside the service image and stock
stack. No flag in either stack enables it. From the repository root with
Python 3.11 or later, run this complete example.

```sh
python -S - <<'PY'
from dataclasses import asdict
from guarded_dummy import DummyFixture
from shadow_admission import Assessment, Intent

# Trusted synthetic owner supplies the approval, clock and current assessment.
owner = DummyFixture(mode="guarded")
scope = Intent(1, "goal-1", "synthetic", "node:3", "raise-score", "p1")
owner.approve(scope, expires_at=110)
owner.update(Assessment(
    schema=1, intent=scope, path="validated-app", goal_active=True,
    goal_expires_at=108, source="dummy:3", observed_at=100,
    expected_score=8, fallback="hold", valid=True, safe=True, conflict=False,
), now=101)

# Give the planner only the application interface.
app = owner.application
proposal = asdict(scope)
assert app.raise_score(dict(proposal, approved=True)).status == "denied"
assert owner.score == 7
result = app.raise_score(proposal)
print(result)
assert result.status == "verified" and result.observed_score == owner.score == 8
assert not app.raise_score(proposal).acknowledged
PY
```

The default `off` and `observe` modes leave the score alone. With the same
inputs, `shadow` runs the p1 checks without mutation. Only `guarded` can
consume an independent, single-use synthetic approval. The application
rechecks that exact scope against the proposal and current assessment under
the same lock as the update. It accepts no prior verdict or command payload.
All [shadow checks](#independent-shadow-admission) apply, with the predicted
score restricted to exactly 8.

The owner advances synthetic time with `update` before each new step.
Time never advances automatically. Use `update(None, now=...)` when evidence
is unavailable. Call `revoke()` to close the fixture before discarding it.
Start a new fixture for a new exercise. No approval or state is restored.
A missing or mismatched post-operation reading means `uncertain` even with
an acknowledgement. Stop and inspect the state without retry or automatic undo.

This models a trusted owner and a data-only planner. Python code with owner
access can fabricate inputs. The example authenticates nobody and has no
MCP, broker, controller or device connection. Operational enforcement across
real entry points would require a separate design.

## Offline receipt reconciliation

Run this separate example from the repository root. It uses the
[guarded dummy application](#guarded-dummy-application) unchanged. The
trusted fixture owner keeps the [episode](../dummy_reconciliation.py)
and gives the reader a delayed application receipt and a separate meter
sample. No service flag starts this example.

```sh
python -S - <<'PY'
from dummy_reconciliation import Episode, Observation, Reader, Request
from guarded_dummy import DummyFixture
from shadow_admission import Assessment, Intent

scope = Intent(1, "goal-1", "synthetic", "node:3", "raise-score", "p1")
checks = Assessment(1, scope, "validated-app", True, 108, "dummy:3", 100,
                    8, "hold", True, True, False)
owner = DummyFixture(mode="guarded")
owner.approve(scope, expires_at=110)
request = Request(scope, "corr-1", "req-1", "orch-1", "client-1", "app-1", "meter-1")
episode = Episode(owner, request)
reader = Reader(episode)
late = episode.submit(checks, available=True, now=101)
reader.disconnect()  # reply timeout after delivery
reader = Reader(episode)
assert reader.outcome.timed_out and reader.outcome.state == "unknown"
assert episode.submit(checks, available=True, now=102) is None
sample = Observation(episode.request, "meter-1", 102, owner.score)
assert reader.observe(sample, now=102)
assert reader.outcome.state == "verified"
assert reader.receive(late) and not reader.receive(late)
print(reader.outcome)
PY
```

Use a fresh owner and unique IDs per exercise. Only the owner sets
availability (default false), advances the synthetic clock and supplies
measurements. It passes only the intent fields to the guarded application.
The request links orchestrator intent and client request IDs to the
application and observer instances. Events must reference the actual
submitted request object. Only the issued receipt is accepted. These
in-process checks prevent accidental replay across exercises. They do
not authenticate Python callers or implement a wire protocol.

* With availability absent or admission denied, the episode records
  `no-delivery`. With `drop=True` the request is lost before the call.
  The reader sees `unknown` until a fresh reading confirms the initial 7.
  This inference depends on the closed fixture having no other writer
  or pending delivery.
* A lost reply after the call also leaves `unknown`. An ACK alone gives
  `delivered`. A separate meter reading must be newer than submission
  and any accepted reading, no later than now and less than five ticks
  old. A disagreement with local state is `partial` and needs another
  reading. A matching 8 gives `verified` even if the ACK arrives later.
  The reader ignores the application's own verdict and readback.
* Every attempt closes submission, including a drop or refusal. There is
  no retry, automatic undo or next action in this exercise. Escalate
  unresolved results. Only the reader restarts. The episode, clock,
  consumed approval and toy state remain in memory. Losing the process
  loses this journal. Treat the outcome as unknown and do not reconstruct
  or repeat the request. There is no durable or exactly-once guarantee.

## Offline cancellation and re-enable

The [lifecycle owner](../dummy_lifecycle.py) composes the guarded dummy
application and the reconciliation episode, both unchanged. It holds the
mode, synthetic clock, pending requests and journal for one local process.
It is outside the service image and the stock stack. The service flag and
this mode are unrelated. Run from the repository root with Python 3.11 or later.

```sh
python -S - <<'PY'
from dataclasses import replace
from dummy_lifecycle import KnownGood, Lifecycle
from dummy_reconciliation import Observation, Request
from shadow_admission import Assessment, Intent

scope = Intent(1, "goal-1", "synthetic", "node:3", "raise-score", "p1")
checks = Assessment(1, scope, "validated-app", True, 130, "dummy:3", 101,
                    8, "hold", True, True, False)
def request(n):
    return Request(scope, f"corr-{n}", f"req-{n}", "orch-1", "client-1", "app-1", "meter-1")
def reading(name):  # separate meter input from the trusted owner
    return Observation(life.inspect(name).request, "meter-1", life.now, life.score(name))

life = Lifecycle("guarded", now=101, fallback_owner="ops-1")  # default is off

# 1. Cancelled before the mutation. The approval is gone for good.
life.queue(request(1))
life.approve("req-1", expires_at=110)
life.cancel("req-1")
assert life.submit("req-1", checks).status == "withdrawn" and life.score("req-1") == 7

# 2. Mutated, reply lost, then disabled. Unknown stays unknown.
life.queue(request(2))
life.approve("req-2", expires_at=110)
late = life.submit("req-2", checks).receipt
life.reader("req-2").disconnect()
life.set_mode("off")
assert life.inspect("req-2").outcome.state == "unknown" and life.score("req-2") == 8
good = KnownGood("ops-1", "meter-1", "synthetic", "node:3", 7, 101, True, True)
assert life.fallback("req-2", good).action == "escalate"

# 3. Re-enabled. Old work stays withdrawn and new work waits for evidence.
life.set_mode("guarded")
life.queue(request(3))
life.approve("req-3", expires_at=120)
assert life.submit("req-2", checks).status == "withdrawn"
assert life.submit("req-3", checks).status == "held"
life.advance(102)
assert life.reader("req-2").observe(reading("req-2"), now=life.now)
assert life.reader("req-2").receive(late)
assert life.inspect("req-2").outcome.state == "verified"

# 4. A new identity, approval and assessment permit one new toy change.
assert life.submit("req-3", replace(checks, observed_at=102)).receipt
life.advance(103)
assert life.reader("req-3").observe(reading("req-3"), now=life.now)
advice = life.fallback("req-3", replace(good, at=103))
assert advice.action == "recommend" and not advice.authorized
for name in ("req-1", "req-2", "req-3"):
    entry = life.inspect(name)
    print(name, entry.withdrawal and entry.withdrawal.reason, entry.outcome.state, life.score(name))
PY
```

Expect `req-1 cancelled idle 7`, `req-2 disabled verified 8` and
`req-3 None verified 8`. Each request has its own toy score.

* `queue` records a proposal and `approve` is a separate owner step. A mode
  never grants approval. Every `set_mode` call, including one that repeats
  the current mode, starts a generation and withdraws all earlier open work.
  An unrecognized mode switches to `off` and raises `ValueError`.
* Cancellation, revocation, expiry and mode changes close the fixture under
  the same lock as its only score change. They never wait for the rest of a
  running submission. If the stop comes first, the score stays 7. If the
  change comes first, the score stays 8 and the outcome stays open.
* A withdrawal records why authority ended, when, and whether submission
  had begun. The first reason is kept. It says nothing about the effect, so
  read `outcome` for that. Settled records are not relabelled.
* `advance` moves the clock, withdraws elapsed approvals and discards
  evidence a running submission was using. Supply a fresh assessment to
  each `submit`. Each request gets one attempt, including after a refusal.
* `held` means another request is still unknown, delivered or partial.
  Reconcile it with a fresh independent reading. Reading works in every mode.
  Nothing is retried, replayed or undone. Unusable readings change nothing.
* `fallback` only advises. It escalates an open or missing record and holds
  when off or when the candidate lacks the configured separate owner, the
  request's observer, matching scope, fresh evidence or a healthy, feasible
  state. A recommendation has `authorized=False` and starts nothing.

The journal keeps 32 requests without eviction and refuses more. Replacing
a reader keeps it. Stopping, crashing or restarting the observe-only service
does not affect it. Losing the owner process loses the journal, clock and
withdrawals. A new owner starts empty, cannot recognize earlier identities
and must not reconstruct them. Escalate instead. There is no process
recovery, authentication or exactly-once guarantee, and Python code with
owner access can bypass these rules. This is not an operational stop control.
