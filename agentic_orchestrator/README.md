# In-process advisory goals

To run an experiment from one file, read [EXPERIMENTS.md](EXPERIMENTS.md). This page describes the
single parts and the earlier environment settings.

The [optional service](../README.md#optional-agentic-orchestrator) starts by default
with no assignments, listeners or background work. Its health check tests only
PID 1. The image includes `goals.py` for direct use in Python. The service accepts
goals only through the optional [operator intake](#optional-operator-intake), and never
over the network.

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

### Remove the service

`down` removes the container and keeps the image and the goal volume. The
controller stack uses neither. To remove the image as well, run

```sh
docker compose -p aic-orchestrator -f agentic_orchestrator/compose.yaml down --rmi local
```

Stored goals stay in the `aic-orchestrator_goals` volume. Delete it only when
they are no longer needed, using `docker volume rm aic-orchestrator_goals`.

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

### Metric observations

`observation.metrics` describes any declared metric, not only gain. These types
are for direct use in Python. The service does not load or configure a source.

A `Source` declares everything one source may report: its producer, environment,
metrics and resources. A `Metric` has a key, a type (`number`, `integer`, `boolean`
or `state`), a unit, optional bounds, allowed label values and a maximum age. A
`MetricObservation` carries one value with its own ID and three times. `measured_at`
comes from the source, `received_at` from this process, and the sample is valid until
just before `valid_until`. `receipt_id` can name a related command receipt. It is
separate from the observation ID and does not show that a command had an effect.

`NoSample` says why there is no value. `unavailable` means the source could not be
read, `unknown` that it answered without a usable sample, and `stale` that its latest
sample is no longer valid. It has no value field and cannot be stored as evidence.

A `MetricLedger` holds observations for one environment. It refuses samples that do
not match the declaration, lack a measurement time, lie in the future, have expired or
repeat an ID. Set `trusted_time=False` for a source that supplies no measurement times.
Such a source cannot be bound, because time of receipt is not time of measurement.
Derived samples name earlier samples from the same source and resource and cannot
outlive them. A ledger holds 256 records by default, 1024 at most, from up to 32
sources, and only expired records make room for new ones.

`encode` and `decode` use canonical JSON marked `metric-observation/1`. Version 1
`Evidence` is unchanged. `from_evidence` and `to_evidence` convert only an
unlabelled gain in dB, and refuse receipts and every other metric.

`ObservationSource` is the interface for adapters: `discover`, `read`, `health` and
`close`. A source that can follow new samples also offers `subscribe`. None of them can write.
`SourceRegistry` builds sources from JSON and accepts only type names registered in
reviewed code. Without configuration it returns no sources.

```python
import asyncio
import json
from agentic_orchestrator.observation.metric_ledger import MetricLedger
from agentic_orchestrator.observation.sources import Selection, SourceRegistry

config = json.dumps({"version": 1, "sources": [{
    "type": "fixture",
    "source": {"source_id": "probe", "producer": "dummy", "environment_type": "synthetic",
               "environment_id": "lab", "trusted_time": True,
               "metrics": [{"key": "rx.power", "type": "number", "unit": "dBm"}],
               "resources": [{"node": "3", "resource": "node:3"}]},
    "options": {"values": [{"metric": "rx.power", "node": "3", "value": -17.5}]}}]})
source, = SourceRegistry().configure(config)
ledger = MetricLedger("synthetic", "lab")
sample, = asyncio.run(source.read(Selection()))
ledger.append(ledger.bind(source.source), sample)
assert ledger.current(sample.observation_id).value == -17.5
```

#### Reading from the controller's REST API

`observation.rest` reads the controller's optional `GET /observations` export, which is
on when the controller has `AIC_OBSERVATIONS_PER_NODE` set. The service does not load it.
Reviewed code names the allowed controllers and any token providers. Configuration can
only choose among them, and has no option for a path, method or header.

```python
from agentic_orchestrator.observation.rest import rest_sources
from agentic_orchestrator.observation.sources import SourceRegistry

registry = SourceRegistry({"rest": rest_sources(["http://aic_server:8000"])})
```

```json
{"type": "rest",
 "source": {"source_id": "controller", "producer": "dummy", "environment_type": "synthetic",
            "environment_id": "lab", "trusted_time": true,
            "metrics": [{"key": "target_gain", "type": "number", "unit": "dB"}],
            "resources": [{"node": "3", "resource": "node:3", "app": "NetworkApp1"}]},
 "options": {"origin": "http://aic_server:8000", "fields": {"target_gain": "amp1_target_gain"},
             "sampled_on_send": true}}
```

`fields` maps each declared metric to the controller's name for it. `timeout` limits a
whole read (default 5 seconds, at most 30). A resource's `app` limits the read to what
that app declares.

- **Time:** the controller knows when a node sent a message, not when it measured. A node
  may send a cached reading again in a fresh message. So values are reported as
  `unqualified` unless you choose one of these:
  - `"time"` and `"identity"` name two measurements in which the node itself reports when
    it acquired the sample (Unix seconds) and a unique sample ID. The app must also
    declare both. A repeated reading keeps its original time and ID.
  - `"sampled_on_send": true` states that these nodes measure anew for every message, as
    the example nodes do. Never set it for a node that repeats cached readings.

  Either way the declaration must also set `trusted_time`, or every value is reported as
  `untrusted-time`. The time of the poll is never used.
- **Identity:** one sample gets the same `observation_id` on every poll, so a ledger
  accepts it once. The ID rests on what the sender claims.
- **Absence:** old, future, unidentified, undeclared or malformed data becomes a
  `NoSample` with a reason. An answer outside the expected format is refused whole.
- **Older controllers:** `"legacy": true` also reads `/apps/{app}/measurements` when the
  export is missing. Its values have no time or ID, so they are only reported as
  `unqualified`, never as observations.
- **Limits:** one read at a time, one retry after a lost connection, 1 MiB per answer, no
  redirects, proxies or compression. A token is sent only over HTTPS or loopback.

On HTTP 413 the reader retries only the selected nodes, one GET per node within the same
deadline. Following then uses one cursor per node and asks for one entry per node at a time.
The views are independent in time. A single node that still exceeds the limit is unavailable.
If your controller predates this limit, upgrade it before enabling large exports.

#### Following the export

`read` returns the latest sample per series. `subscribe` on the same source returns
every sample the controller still keeps, once and in order:

```python
async def follow(source, handle):
    async for record in source.subscribe(Selection()):
        handle(record)
```

It polls the export by sequence number, every `interval` seconds (default 1, from 0.1 to
60). The next page is requested only when the caller asks for more, so a slow caller
holds at most one page in memory. A record may also be a `NoSample`, reported when the
condition begins:

- `gap`: the controller discarded messages before they were read. Raise
  `AIC_OBSERVATIONS_PER_NODE` or read faster.
- `restart`: the controller restarted. Its history begins again, and samples from before
  that may be missing.
- `connection`, `timeout` and other `unavailable` reasons: following resumes at the same
  position when the controller answers again.
- `expired`: the node has gone quiet, or a sample arrived too late.

A sample that a node sends twice keeps its `observation_id`, so a ledger refuses the
second. A message lost before it reached the controller cannot be detected. A `read` on
the same source while the stream is polling can answer `busy`.

**Subscribing to the message broker is not supported.** The broker carries commands and
telemetry on the same channels, and its messages would bypass the controller's checks
and app scopes. No source type for it exists, and a `tcp://` origin is refused.

#### Reading through the controller's MCP tools

`observation.mcp_source` reads the same controller through its generated
`{app}_get_measurements` tools. Use the REST source where you can. The MCP tool returns
only the newest value still waiting for a running app, without a time or an ID, so the
values are reported as `unqualified`, and `sampled_on_send` is not offered. The service does not load this source either, and
the synthetic fixture's `observation.mcp` is separate and unchanged.

```python
from agentic_orchestrator.observation.mcp_source import mcp_sources
from agentic_orchestrator.observation.sources import SourceRegistry

registry = SourceRegistry({"mcp": mcp_sources(["http://aic_server:8000"])})
```

The declaration is the same as for REST, with `"type": "mcp"`. Every resource needs an
`app`. If a node reports its own sample time (Unix seconds) and a unique sample ID as
measurements, name both fields in the options, and set `trusted_time` to accept the time:

```json
{"origin": "http://aic_server:8000", "fields": {"target_gain": "amp1_target_gain"},
 "time": "measured_at", "identity": "sample_id"}
```

- **One tool:** the tool name comes from the declared app, and each call names one
  declared node. No other tool and no convenience route is called.
- **Changed tools:** the server's name, version and protocol and the tool's input schema
  must be exactly what this controller generates. Otherwise no tool is called.
- **Untrusted text:** descriptions are never read, shown or stored. Finding a tool grants
  no permission.
- **Server identity:** the reported server name proves nothing. Use HTTPS and a token
  where that matters.
- **Transport:** this is the controller's own JSON-RPC POST dialect, not standard MCP.

#### From samples to evidence for a goal

`observation.collector.Collector` joins sources, the intake and a `MetricLedger` for one
environment. The service does not load it.

```python
from agentic_orchestrator.observation.collector import Collector, Need

async def review(sources, book, goal_id):
    collector = Collector("synthetic", "lab", sources)
    await collector.refresh()
    return collector.evidence(book, goal_id, (Need("target_gain"),))
```

`refresh` reads every source once, four at a time. `follow` follows the sources that offer
`subscribe`. Every report can be displayed through `shown`. A sample is evidence only while
all of this holds:

- its source supplies the measurement time, and the sample conforms to the declaration;
- it is raw, still valid, and the newest of its series;
- it was measured after the collector was created or last resynchronized;
- its source has not since reported an absence, and nothing revoked it.

`evidence` returns the IDs of such samples for an active, preferred goal, limited to the
goal's own resource and `freshness_seconds`. If a need has none, `sufficient` is false and
`missing` says why. References never grant permission to act. Check them again with
`current` before use.

- **Repeats and conflicts:** the same sample counts once and keeps its age. If different
  samples claim one ID or one moment, none counts until a newer one arrives. If two
  sources disagree, name one in `Need`.
- **Failures:** a source that fails or times out loses its evidence, and the others
  continue. `health` counts what became of each source's reports.
- **Revocation:** `revoke` withdraws one source's evidence for a resource until `resync`.
  More critical events than the intake holds withhold everything until then.
- **Twins:** each environment needs its own collector. A twin's samples can be displayed
  but are never evidence for a goal.
- **Limits:** 256 samples (`records`), 32 waiting series (`pending`), four reads
  (`reads`) and 10 seconds per read (`timeout`) by default. `Intake` and the version 1
  `Ledger` keep their default of 32 and accept a `limit` up to 1024. Version 1 evidence
  still expires after five seconds.

## Optional operator intake

Operators can manage goals through a local socket inside the container. It is off by
default and opens no port. Each operator needs a random token of at least 32 characters:

```sh
python -c 'import secrets; print(secrets.token_urlsafe(32))' > alice.token
chmod 600 alice.token
tr -d '\n' < alice.token | sha256sum
```

List the operators by name (at most 32 characters, no colon) and token hash, with the exact resources they may set goals for:

```json
{"version": 1, "operators": [
  {"name": "alice", "token_sha256": "<the 64 characters from sha256sum>",
   "scopes": [{"environment": "lab", "resource": "node:3"}]}]}
```

The file must be readable by user 10001 and not writable by its group or others. Mount it
read-only and name it in `AGENTIC_GOAL_INTAKE`:

```yaml
services:
  agentic_orchestrator:
    environment:
      AGENTIC_GOAL_INTAKE: /operators.json
    volumes:
      - ./operators.json:/operators.json:ro
```

The client reads the token from the first line of standard input and the request from the
rest:

```sh
cat alice.token - <<'JSON' | docker exec -i <container> python -I -S \
  /agentic_orchestrator/goal_lifecycle/goal_client.py
{"action": "draft", "goal": "goal-1", "request_id": "r1", "environment": "lab",
 "resource": "node:3", "text": "Keep the gain steady", "constraints": ["Hold"],
 "priority": 10, "budget": 3, "freshness_seconds": 60,
 "expires_at": "2030-01-01T00:00:00+00:00"}
JSON
```

| Action | Fields besides `action`, `goal` and `request_id` |
|---|---|
| `draft` | `environment`, `resource`, `text`, `constraints`, `priority`, `budget`, `freshness_seconds`, `expires_at` |
| `propose` | the same, with your own `policy_version`, `correlation_id` and `lineage_id` |
| `revise` | `revision` and everything in `draft` except `environment` and `resource` |
| `activate`, `cancel`, `revoke` | `revision` |
| `show` | none, and no `request_id` |
| `list` | only `action` |

- **Identity:** the operator comes only from the token. A request with an owner, source or
  any other extra field is refused. Operators see and change only their own goals.
- **Drafts:** text is stored as the objective and never interpreted. A missing field is
  refused, not guessed. Every goal starts as a draft and needs a separate `activate`.
  A goal grants no permission to act.
- **Repeats:** the same `request_id` with the same content returns the goal as it is now.
  With other content or another action it is refused.
- **Restart:** with file storage, withdrawn and expired goals stay so. The service does not
  start if a stored live goal has no operator with that scope. Cancel an operator's goals
  before removing the entry. Changes to the file apply after a restart.
- **Limits:** 16 KiB per request, five seconds to send it, four connections, and 32 live
  goals per operator. A wrong token is answered after one second. The book keeps every
  accepted change and takes 1000 from all operators together. After that it only accepts
  `cancel` and `revoke`. Withdraw the goals and start with an empty storage directory.
- **Log:** each request writes one line with operator, action, goal, revision and result.
  Tokens and goal text are never logged.

Anyone who may run `docker exec` controls the container. Tokens tell operators apart but
do not protect against the host's administrator.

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

Register reviewed factories only in `runtime/composition.py`. No dynamic imports from
configuration. A `_SOURCES` factory accepts the input tuple and its own
strictly named options, rejects conflicting inputs and returns a zero-argument
reader of a bounded tuple of immutable Reference values. Validate format,
namespace and schema on each read. Use Exact for all query rules and the
Retrieval protocol for consumers. A `_GOALS` factory takes the UTC clock
and trusted assignments and returns a GoalBook. Durable implementations
must preserve the existing Store transaction, revision, retry, namespace
and version guarantees. Add explicit option validation and run the same
contract tests for each implementation, including restart and failure.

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

`commitments.CommitmentBook` checks proposed reservations against a
separately supplied limit. This in-memory library defaults to off and
runs outside the service image and lifecycle shell.
A commitment is a planning record. It is not permission, a command, a
distributed lease or evidence that anything happened.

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

This scheduler decides when the orchestrator should review a goal.
It schedules local reasoning only. It has no role in MAC scheduling,
radio resource allocation or device control.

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

The adapter validates synthetic replies from an isolated test worker.
It accepts no broker frames, device addresses or control requests.
Neither stack starts a worker automatically.
Only the adapter ships in the standalone image. Each worker runs in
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
check_worker() (
  id=$(python3 -c 'import uuid; print("twin-" + uuid.uuid4().hex)')
  adapter request "$id" "$1" |
    docker run --rm -i --name "$id" --network none --read-only --cap-drop ALL \
      --security-opt no-new-privileges amp1-twin:v1 "$id" |
    adapter review "$id" "$1"
)
adapter
check_worker 1
orchestrator down
```

Without arguments the adapter reports disabled. Its local profile pins the
model and configuration digests, validity period and allowed inputs. The
worker cannot change these constraints. An expired profile, missing reply,
wrong instance or failed fixture check leads to abstention. Even a valid
reply grants no authority. Check container errors separately and discard
interrupted runs. Use a fresh ID on retry.
There is no persisted state. The caller must enforce one use per ID.
IDs and digests correlate trusted local fixtures and provide no sender
authentication. Never import these results as observations, physical
validation or authorization to act.

## Markdown skill packages

A skill package is a local directory with one `SKILL.md`. The file holds strict
metadata and advice for a person to read. A package can also name a
Python handler that trusted code has registered. Markdown never runs anything
by itself. This catalogue is off by default and is separate from the closed
[workflow registry](#offline-workflow-review), which is unchanged.

Run the two **DUMMY** examples from the repository root with Python 3.11 or newer.
No third-party packages, model or network are used. Without the option the
command prints a disabled result.

```sh
python -S -m agentic_orchestrator.dummy_packages --fixture
```

| Example | Content |
|---|---|
| [dummy-gain-notes](skill_packages/dummy-gain-notes/SKILL.md) | Markdown only |
| [dummy-gain-review](skill_packages/dummy-gain-review/SKILL.md) | Markdown and a registered handler |

The same catalogue from Python, with a separate review:

```python
from agentic_orchestrator.dummy_packages import catalogue
from agentic_orchestrator.dummy_skill import SAMPLE
from agentic_orchestrator.skill_catalogue import Approval

key = "dummy-gain-review", "1.0.0", "synthetic-fixture/node:3"
assert catalogue() is None
book = catalogue("synthetic")
package = book.select(*key, now=100)
assert book.run(*key, (SAMPLE,), now=100).guidance is None
# A separate synthetic reviewer input, never derived from the package text.
book.approve(Approval(package.identity, "reviewer", 100, 160), now=100)
report = book.run(*key, (SAMPLE,), now=101)
assert report.guidance == ((("review", True),),) and not report.authorized
book.revoke(*key, now=102)
assert book.guidance(*key, now=102) is None
```

### Write a package

Place the file at `<root>/<id>/SKILL.md`. Start with `---`, one `key: value`
per line, a closing `---`, then the text. This is not YAML. Quotes,
lists, nesting, comments, blank lines and repeated or unknown keys are rejected.

| Key | Value |
|---|---|
| `schema` | `ai-nnc-skill/1` |
| `id`, `version` | Directory name in lowercase letters, digits and hyphens. Version as `1.0.0` |
| `owner`, `provenance` | Names in the same form as `id`. The owner cannot be the reviewer |
| `scope` | One exact `environment-id/resource`, such as `synthetic-fixture/node:3` |
| `environment` | `synthetic` only |
| `capabilities` | `advise`, or `advise, compute` with a handler |
| `input`, `output` | Up to 8 fields separated by a comma and a space, as `name:integer:1..10` or `name:boolean` |
| `max-samples` | 1 to 32 evidence records per run |
| `evaluator` | Registered evaluator as `id@version` |
| `handler` | Optional registered handler as `id@version` |

A file is UTF-8 with LF line endings and at most 16 KiB. Metadata must end within the
first 4 KiB, with values up to 256 characters. A catalogue lists at most 16
packages, one version per ID.

### Configure a catalogue

Trusted code calls `configure("synthetic", ...)` with an absolute root, an
allowlist, evaluators, handlers and a reviewer name.
[dummy_packages.py](catalogue/dummy_packages.py) shows a complete setup.

1. Review the file, then pin the output of `sha256sum SKILL.md` in an `Allowed` entry.
2. For Markdown only, register an `Evaluator` without cases. It stands for a manual review.
3. For a handler, register the function with its ID, version and scope, and an
   `Evaluator` with independently written reference cases. A handler takes a
   single `gain` field, the one measurement that current evidence carries.

`discover` validates every listed package and raises if any is invalid.
`select` opens only the requested one. Unlisted directories are never opened.
There is no fallback to another version, scope or handler. All rejected
requests raise `ValueError`.

### Trust and approval

- Package text is untrusted advice. The catalogue does not interpret it, and
  nothing written in it changes metadata, approval or policy. If you pass it to
  a model, treat it as untrusted input there too.
- The code never imports Python found in a package. Handlers are trusted
  in-process code and are not sandboxed or timed out. Each runs twice per sample
  and must agree. That catches some nondeterminism but does not prove its absence.
- `run` accepts only current synthetic `Evidence` for the exact scope and
  provenance. Use a [Ledger](#evidence-from-the-synthetic-read) to bind sources.
  Outputs are withheld if any reference case fails.
- Approval binds the content digest, version, scope, evaluator cases and
  handler version. It must come after the package was first loaded in this
  session and lasts at most one hour. Expiry, revocation, a failed read or
  changed content removes it. Restoring the old file does not bring it back.
- A function body is not part of the identity, so bump the handler version
  whenever its code changes. Digests identify content. They do not authenticate
  an author or reviewer, and the caller supplies the time and reviewer name.
- Links are refused at the root, package directory and file. The operator must
  trust the directories above the root. The two second read limit is checked
  between reads and cannot interrupt a stalled filesystem.
- Reports always have `authorized=False`. No result reaches a tool, broker,
  model or device, and nothing here replaces independent admission.

Use one caller and nondecreasing UTC seconds. Approvals live in memory. Call
`disable()` to end a session. A new session starts with no approvals, and old
approval records should be discarded.

### Adopt or remove

Nothing needs migrating. Existing `skills.py` callers and their approvals are
unaffected, and the two registries do not share entries. The catalogue is for
local callers on Linux or another POSIX system. It is not in the service image,
and `AGENTIC_ORCHESTRATOR_ENABLED` does not start it. To remove it, stop
calling it and discard the session. It leaves no state behind.

Run `python -m pytest -q tests/contracts/test_skill_catalogue.py`.

## Independent shadow admission

The [review module](assurance/shadow_admission.py) is outside the planner and its
Docker image. Neither the controller nor the optional service loads it.
It needs no plugin, registration, network, storage or additional service.

Every result has `authorized=False`. No result is a credential, command,
receipt or observation of an effect. The default mode is off. Rebuild the
snapshot for each review, including after revocation or restart. The caller
owns the clock and current grant. This fixture has no revocation feed.

The local policy checks intent, active goal, operator scope, fresh dummy
evidence, the fixture's allowed range and a safe fallback. Expiry is exclusive. A twin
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

The [offline fixture](dummy_exercise/guarded_dummy.py) supports one in-memory update.
It runs outside both stacks and neither stack can enable it.

The default `off` and `observe` modes leave the score alone. With the same
inputs, `shadow` runs the p1 checks without mutation. Only `guarded` can
consume an independent, single-use synthetic approval. The application
rechecks that exact scope against the proposal and current assessment under
the same lock as the update. It accepts no prior verdict or command payload.
All [shadow checks](#independent-shadow-admission) apply. The predicted
value must also match the fixed dummy target.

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

The [receipt reader](dummy_exercise/dummy_reconciliation.py) tracks a request to the
[guarded dummy application](#guarded-dummy-application). It treats the
application receipt and an independent measurement as separate inputs.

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
  The reader sees `unknown` until a fresh reading confirms the initial state.
  This inference depends on the closed fixture having no other writer
  or pending delivery.
* A lost reply after the call also leaves `unknown`. An ACK alone gives
  `delivered`. A separate meter reading must be newer than submission
  and any accepted reading, no later than now and less than five ticks
  old. A disagreement with local state is `partial` and needs another
  reading. A matching reading gives `verified` even if the ACK arrives later.
  The reader ignores the application's own verdict and readback.
* Every attempt closes submission, including a drop or refusal. There is
  no retry, automatic undo or next action in this exercise. Escalate
  unresolved results. Only the reader restarts. The episode, clock,
  consumed approval and toy state remain in memory. Losing the process
  loses this journal. Treat the outcome as unknown and do not reconstruct
  or repeat the request. There is no durable or exactly-once guarantee.

## Offline cancellation and re-enable

The [lifecycle owner](dummy_exercise/dummy_lifecycle.py) composes the guarded dummy
application and the reconciliation episode, both unchanged. It holds the
mode, synthetic clock, pending requests and journal for one local process.
It is outside the service image and the stock stack. The service flag and
this mode are unrelated.

* `queue` records a proposal and `approve` is a separate owner step. A mode
  never grants approval. Every `set_mode` call, including one that repeats
  the current mode, starts a generation and withdraws all earlier open work.
  An unrecognized mode switches to `off` and raises `ValueError`.
* Cancellation, revocation, expiry and mode changes close the fixture under
  the same lock as its only score change. They never wait for the rest of a
  running submission. A stop prevents a pending change. It cannot undo a
  completed change or resolve an unknown outcome.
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

## Choosing the next review

`reasoning.planner.ReviewPlanner` decides which goal to review next, from the qualified
evidence of a [collector](#from-samples-to-evidence-for-a-goal). It works with any
declared metric. The synthetic scheduler above stays as it is. The service does not
load the planner.

```python
from datetime import datetime, timedelta, timezone
from agentic_orchestrator.goal_lifecycle.goals import GoalBook, Proposal
from agentic_orchestrator.observation.collector import Collector, Need
from agentic_orchestrator.reasoning.planner import ReviewPlanner
from agentic_orchestrator.reasoning.policies import Registry

now = datetime(2026, 1, 1, tzinfo=timezone.utc)
book = GoalBook(lambda: now, {"alice": ("operator", {("lab", "x")})})
book.create("alice", Proposal(
    "g", "alice", "operator", "lab", "x", "Review gain", (), 10, 3, 5,
    now, now + timedelta(minutes=1), "v1", "c", "l", "active"), "create")
policies = Registry().build({
    "version": 1,
    "trigger": {"name": "change", "options": {"metrics": {"gain": {"low": 1, "high": 3}}}},
    "budget": {"name": "reserve", "options": {"reviews": 5, "priority": 50}}})
collector = Collector("synthetic", "lab", (), now.timestamp)  # no source yet
planner = ReviewPlanner(book, collector, now.timestamp, policies)
planner.track("g", (Need("gain"),))
step = planner.next()
assert (step.reason, step.missing) == ("observe", (("gain", "undeclared"),))
```

Call `next()` when something may have changed. If it returns a `review`, reason about its
readings and pass the reply, `review` or `observe`, to `settle()`. Only the reason
`proposed` carries an intent. The other reasons say why there is none, and `observe`
names the metrics that are missing. Nothing runs by itself or sends a command.

| Policy | Names (default first) | Options |
|---|---|---|
| `sufficiency` | `every-need` | `max_age` in seconds by metric |
| | `at-least` | `count`, `required` metrics, `max_age` |
| `trigger` | `change` | `low`, `high`, `debounce`, `metrics` with own `low` and `high`, `tolerant` |
| | `period` | `every`, `debounce` |
| `priority` | `highest-priority`, `longest-waiting` | none |
| `budget` | `goal-budget` | none |
| | `reserve` | the last `reviews` go only to goals of at least this `priority` |

- **Defaults:** they decide like the synthetic scheduler: 0.5 to rearm, 1 to trigger, 250 ms
  between reviews, highest priority first. One thing differs: a time requested with
  `observe_at` stays open when the goal is revised.
- **Triggers:** a new goal revision and a due `observe_at` always trigger. A number is
  compared with the first one reviewed. Any change of a state or boolean triggers.
- **Newer readings:** a reply is refused as `superseded` when any reading changed in the
  meantime. With `tolerant`, a change of at most `low` is accepted. Use it when replies take
  longer than the time between samples.
- **Fixed rules:** no policy can review a goal that is not the preferred active one, use
  evidence the collector does not hold, exceed the goal's budget or the session's
  `reviews`, open two reviews at once, or accept a reply for a cancelled, revised or
  expired goal. A policy that fails or returns something invalid stops the review.
- **Your own policy:** subclass an interface in `reasoning.policies` and call
  `Registry.register(role, name, class)` in trusted code. A configuration can only name
  registered classes. It cannot import or run anything.

## Optional review loop

The service can watch sources and have due goals reviewed by itself. The loop is off by
default and only observes. It needs the [operator intake](#optional-operator-intake),
because it reviews only goals that an operator activated.

Name a configuration file in `AGENTIC_COORDINATOR`. Like the operator file, it must be
readable by user 10001 and not writable by its group or others. This one reads one value of
node 3 from a controller that has its [observation export](#reading-from-the-controllers-rest-api) on:

```json
{"version": 1,
 "environment": {"type": "synthetic", "id": "lab"},
 "sources": [{
   "type": "rest",
   "source": {
     "source_id": "controller", "producer": "dummy",
     "environment_type": "synthetic", "environment_id": "lab", "trusted_time": true,
     "metrics": [{"key": "gain", "type": "number", "unit": "dB", "max_age": 15}],
     "resources": [{"node": "3", "resource": "node:3", "app": "NetworkApp1"}]},
   "options": {"origin": "http://aic_server:8000", "fields": {"gain": "amp1_target_gain"},
               "sampled_on_send": true}}],
 "needs": [{"resource": "node:3", "metrics": ["gain"]}],
 "policies": {"trigger": {"name": "change", "options": {"low": 1, "high": 3}}},
 "adviser": "deterministic"}
```

The container has no network by default. To let it read a controller, join it to that
network in your own compose file with `network_mode: !reset null` and `networks`. It opens
no port there and sends the controller only reads.

- **Work:** a new sample wakes the loop, and otherwise it looks once every `pause`. It
  follows every active goal on a resource in `needs`, asks the
  [review policies](#choosing-the-next-review) and has one goal reviewed at a time.
- **Advisers:** `deterministic` answers `observe` when evidence is missing and `review`
  otherwise. `mock` always answers `review`. Both run locally. A reply counts only if the
  goal, its revision and its evidence still stand.
- **Results:** each one is a log line marked `"audit": "review"`, without the goal's text.
  With `AGENTIC_INSPECTION=true` the snapshot also has a `reviews` field with the state of
  the loop and its sources and the latest results. It says nothing about whether a goal is
  met.
- **Failures:** a failed, late or outdated review is tried again up to `retries` times. A
  source is read at its interval, whatever happened before. A source listed in `follow` is
  followed instead, and is given up after ending `retries` times without a new sample.
  Withdrawn evidence comes back only with a sample that is still valid. Nothing undoes a
  revocation.
- **Limits:** set them in `limits`. Seconds: `pause` 1, `gap` 0.1 between two checks, `poll`
  1, `timeout` 1 per reply, `retry` 2. Counts: `retries` 3, `results` 64, `reviews` 1024 in
  one session. It follows at most 32 goals.
- **Lifetimes:** a metric's `max_age` and the goal's freshness must be longer than the time
  between two samples of the node. Otherwise the evidence lapses before each new one.
- **Restart:** the loop reads everything anew. Goals and withdrawals come from the goal
  store. What a goal has spent of its budget is counted from zero again.
- **Not available here:** controllers that need a token. Pass your own source registry to
  `runtime.coordinator.configure` for those.

## Structured reasoning

By default a reasoning step is a function that answers `review` or `observe`. A step can
instead exchange structured messages, defined in `reasoning/contract.py` and the same for
every provider. The two built-in providers, `deterministic` and `mock`, are local rules. A
[language model](#optional-language-model) can be added.

To use it in the [review loop](#optional-review-loop), replace `adviser` with `reasoning`:

```json
{"provider": {"name": "deterministic"},
 "fallback": {"name": "mock"},
 "timeout": 0.4,
 "allowance": {"input_tokens": 4096, "output_tokens": 1024, "cost_micros": 10000, "effort": "low"},
 "budget": {"symbolic": 1024, "input_tokens": 0, "output_tokens": 0, "cost_micros": 0},
 "history": false}
```

Only `provider` is required, and the other values above except `fallback` are the defaults.
`timeout` counts for each provider. Together they must be shorter than the loop's own
`timeout`.

- **Request:** the goal's ID, revision, resource, text and constraints, the current readings
  with their IDs, what is missing, a deadline and the allowance. It names no owner or
  operator.
- **Response:** a decision with the IDs of the readings it relies on, a rationale and an
  uncertainty from 0 to 1. It may ask for observations of metrics that the goal needs. The
  decisions are `review`, `observe`, `draft` and `abstain`. A draft is wording for a possible
  goal on the same resource. Nothing stores it. An operator must enter it.
- **Checks:** a response with an unknown, missing or repeated field is refused, as is one that
  cites a reading the request did not contain. The goal, its revision, the evidence and the
  history are checked before the question and after the answer. Neither message has a field
  for a command, tool or permission.
- **Fallback:** it is asked when the first provider fails, is late, exceeds a limit or
  answers wrongly. It is not asked when the goal or its evidence has changed, or after
  `abstain`.
- **Spending:** local rules cost symbolic units: one for each reading and reference, and one
  for the reply. A provider with `measured = True` must report tokens and cost in millionths
  of its currency. Its whole allowance is charged first and then replaced by what it reports.
  Without a report the whole charge stays. The two budgets are never mixed, and the real one
  is zero by default, so no such provider is called.
- **History:** `true` adds references from the [exact retrieval](#optional-exact-retrieval)
  for this goal. They count as history, never as evidence. They live at most five seconds,
  and a change during the question voids the answer.
- **Display:** results have an `advice` field with the outcome for each provider. The
  rationale and draft appear only in the local inspection, not in the log. They are the
  provider's words, not facts.

Reviewed code adds a provider by subclassing `Provider` and registering a factory with
`ProviderRegistry.register`. Pass the registry to `runtime.coordinator.configure`. A
configuration can only choose among registered names. To use a session with the earlier
[scheduler](#synthetic-shadow-scheduler), pass `Reasoner.adapter` as its adapter. It gives
no advice for `draft` and `abstain`, which that interface cannot express.

## Optional language model

A provider can ask a language model through the Chat Completions format, which hosted
services and local servers such as vLLM and Ollama offer. It is off by default and needs no
extra package. It has been tested only against a local stub, not with a real model.

1. Name the allowed endpoints in a file, and that file in `AGENTIC_MODEL_PROVIDERS`:

   ```json
   {"version": 1, "providers": [{
     "name": "local", "type": "chat-completions",
     "origin": "http://localhost:11434", "path": "/v1/chat/completions", "model": "my-model",
     "goal_text": true, "prices": {"input": 0, "output": 0}}]}
   ```

2. Choose it by name in `reasoning`, and give it a budget. The real one is zero by default,
   so without this nothing is sent. Raise the loop's `limits.timeout` too, which must be
   longer than all provider timeouts together:

   ```json
   {"provider": {"name": "local"}, "fallback": {"name": "deterministic"}, "timeout": 20,
    "allowance": {"input_tokens": 8192, "output_tokens": 1024, "cost_micros": 0},
    "budget": {"input_tokens": 1000000, "output_tokens": 100000}}
   ```

3. Give the container a route to that endpoint and nothing else. It has no network by
   default, and inside it `localhost` is the container itself.

- **What leaves:** the readings with their metric names, units, labels and ages, what is
  missing, any history references, and the trigger. With `goal_text` also the goal's
  objective and constraints. Never the owner, operator, environment, resource or real IDs.
  You must set `goal_text` yourself. Labels are sent as they are.
- **Destinations:** only the listed origins. Redirects and proxies are not followed. A
  fallback must be named too, so nothing is sent to another service on failure.
- **Credential:** add `"credential": "/run/secrets/model-key"`, an absolute path to a file
  that others cannot write to. It is read for every request, so a key can be replaced. It
  needs HTTPS or a loopback address and never appears in a log or in the inspection. A key
  inside the configuration is refused.
- **Prices:** per million tokens, in one currency. Before sending, the adapter assumes one
  token for each byte of the request and the full output, and refuses if that exceeds the
  allowance. Then it counts the tokens that the service reports. Without a report the whole
  allowance is charged. A request that was never sent, or that the service refused, is free.
- **Reply:** text from the model is data. It must be one JSON object with exactly the
  expected fields, cite only readings it was given, and pass every check above. A tool call,
  a refusal to answer or a cut-off reply counts as no answer. The model is offered no tools.
- **Retries:** `retries` (1, at most 3) covers status 429 and temporary server errors, and
  waits up to 10 seconds if the service asks for it. A lost connection is not repeated,
  because the model may already have run. All of it must fit in `timeout`.
- **Options:** `output` is `json_schema` by default. Use `json_object` or `text` for a server
  without schemas. `effort: true` sends the allowance's effort as `reasoning_effort`.
  `concurrency` is 1, at most 8.

Instructions hidden in a goal's text can still mislead a model. The checks limit the harm to
a poor recommendation, which an operator reads and which changes nothing by itself.

To remove it, choose another provider and unset `AGENTIC_MODEL_PROVIDERS`.

## Optional notes from skills and twins

The [review loop](#optional-review-loop) can ask consultants for notes beside a finished
review. This is off by default. A note is advice for a person. It never becomes evidence,
never changes the review or goal, is not passed to a reasoning provider, and always says
`"authorized": false`.

Results get a `notes` field with a name, kind and reason. `noted` means that `details` are
present. They appear only in the local inspection, and the log has the rest. A consultant
that fails or is late affects no other and no review. All are asked together, within
`limits.consult` seconds (0.5). Notes are dropped as `stale` if the goal or a reading has
changed meanwhile.

### Simulation twins

A twin is a separate process, usually its own container without a network. It shares only a
Unix socket with the service. It gets input numbers, evidence IDs and its own labels, and
returns numbers. It has no route to a node, the controller or the goals.

Name twins under `twins` in the coordinator file. This profile fits the **DUMMY** twin in
[dummy_twin](dummy_twin/server.py), which doubles a number and models nothing:

```json
[{"name": "sim", "type": "socket", "options": {"path": "/run/twin/twin.sock"},
  "profile": {
    "twin": "dummy-twin", "version": "1.0.0", "simulation": "dummy-simulation",
    "environment_type": "synthetic", "environment_id": "lab", "resources": ["node:3"],
    "fidelity": "toy", "calibration": "dummy-calibration-1",
    "calibrated_at": 0, "expires_at": 4102444800,
    "limitations": "DUMMY. Models nothing real.",
    "inputs": {"gain": {"unit": "dB", "low": 0, "high": 50}},
    "outputs": {"score": {"unit": "points", "low": 0, "high": 100, "uncertainty": 1}},
    "cases": [{"inputs": {"gain": 3}, "outputs": {"score": 6}, "tolerance": 0.5}]}}]
```

Add the DUMMY twin to the service with its compose file:

```sh
docker compose -f agentic_orchestrator/compose.yaml \
  -f agentic_orchestrator/compose.twin.yaml up --build -d
```

- **Scope:** the profile is trusted configuration. It names the environment and resources
  that the twin models, its units and ranges, and how long its calibration holds. Outside
  these the twin is not asked. `simulation` is the twin's own environment and must differ
  from the one it models. State the `limitations`, which every note repeats.
- **Reference cases:** write their expected outputs independently of the twin. It must
  reproduce all of them in every reply, so a changed or restarted twin is checked again.
- **Fidelity:** `toy`, `reduced` or `detailed`. It says how much is modelled, not how right
  the result is. The twin must report the same label, version and calibration.
- **Reasons for no note:** `missing-input`, `ambiguous-input`, `out-of-scope`,
  `out-of-range`, `expired-calibration`, `unavailable`, `timeout`, `malformed`, `mismatch`,
  `declined`, `failed-reference` and `too-uncertain`.
- **Trust:** labels and IDs match a reply to its question. They do not authenticate the
  twin. Whoever can write to the socket directory can answer.
- **Your own twin:** serve one JSON line per connection as `dummy_twin/server.py` does, or
  register a reviewed `Twin` class with `simulations`. `"type": "mock"` needs no process and
  knows only the reference cases.

The earlier [Amp1 twin](#optional-isolated-amp1-twin) and its fixed qualification are
unchanged and separate.

### Skills

A listed [skill package](#markdown-skill-packages) with a registered handler can add a note
too. This needs trusted Python code, because handlers and approvals do. The catalogue is
therefore still not in the service image and no configuration file can enable it.

```python
from agentic_orchestrator.catalogue.consultant import SkillConsultant
from agentic_orchestrator.runtime.coordinator import configure

skill = SkillConsultant(book, "my-skill", "1.0.0", "lab/node:3",
                        metric="gain", provenance="my-source")
loop = configure(document, goals, consultants={"skill": skill})
```

Here `book` is your configured catalogue, `document` the decoded coordinator file and
`goals` a GoalBook. The catalogue checks the file, digest, scope, handler and reference
cases on every call. The note says whether the package is approved and does not repeat its
text. Only an unlabelled whole `gain` in dB without an `app` and valid for at most five
seconds can be converted. Anything else gives `unsuitable-evidence` or `refused`.

`ContextSkillConsultant` chooses among several listed skills by what they need. See
[skills that fit](CONTEXT.md#skills-that-fit).

To remove either, delete `twins` or stop passing `consultants`. Nothing is stored.

## Optional decision records

The [review loop](#optional-review-loop) can write a decision record for each finished
review and have it judged by a separate reviewer with its own rules. This is off by
default. The verdict is `admit`, `deny` or `abstain`, and always has `"authorized": false`.
`admit` means only that these rules found no objection. No verdict sends, starts or
allows anything.

The [reviewer](assurance/shadow_review.py) is its own process and usually its own container
without a network. It shares no code with the service and has its own clock. The service
cannot read its rules file:

```json
{"version": 1, "rules": [{
  "policy": "operator-draft-1", "revision": "r1",
  "environment_type": "synthetic", "environment_id": "lab", "resources": ["node:3"],
  "decisions": ["review", "draft"], "expires_at": 4102444800,
  "limits": [{"metric": "gain", "unit": "dB", "low": 0, "high": 50, "max_age": 5}]}]}
```

A rule applies to goals with the same policy version. The operator intake gives its goals
`operator-draft-1`. Every metric in `limits` must have a current reading within its range.

Save this as `rules.json` in a directory of its own that user 10001 can read. Add
`"assurance": {"type": "socket", "options": {"path": "/run/assurance/assurance.sock"}}`
to the coordinator file. Then start both with the compose file:

```sh
AGENTIC_ASSURANCE_RULES=/path/to/rules-directory docker compose \
  -f agentic_orchestrator/compose.yaml \
  -f agentic_orchestrator/compose.assurance.yaml up --build -d
```

Results and the log get a `decision` field with the verdict, a reason, the rule revision,
the digest of the rules file, and the `candidate`. The candidate holds the decision, goal
revision, scope, times and SHA-256 digests of the goal, each reading and any suggested
wording. Its ID is the digest of all of these. It contains no goal text.

- **Independence:** the service reads the goal and readings from its stores again, not from
  the planner. The reviewer checks them against the candidate. It does not see a model's
  answer, a skill's note or a twin's prediction.
- **Once only:** a candidate is judged once and expires with its evidence. A restarted
  reviewer forgets which candidates it has seen. Those that have not expired could then be
  judged again.
- **Changes meanwhile:** the service compares the facts again after the reply. A revoked
  goal or replaced reading gives `deny` with `superseded`.
- **Failures:** a missing, late or malformed reply gives `abstain`. The time limit is
  `limits.assure` seconds (0.5). The reviewer does not start without valid rules.
- **Limits:** the service supplies the facts, so a faulty or compromised service could
  supply wrong ones. The socket is not authenticated beyond its directory permissions.
  Both must change before any verdict could be allowed to have an effect.

The rules cover one resource at a time. They do not resolve conflicts between apps or goals
and do not replace the controller's checks. The earlier
[shadow admission fixture](#independent-shadow-admission) is unchanged and separate.

To remove this, delete `assurance` from the coordinator file and leave out the compose
file. Nothing is stored.

## Optional outcome journal

The journal records each finished review of the [review loop](#optional-review-loop) as a
run, and what independent readings showed afterwards. This is off by default. It never
sends, repeats or authorizes anything, also not after a restart.

Add `journal` to the coordinator file. `{}` keeps it in memory. All fields are optional:

```json
{"path": "/journal", "runs": 256, "keep": 604800, "window": 60,
 "expect": {"node:3": [{"metric": "gain", "unit": "dB", "low": 5, "high": 9}]}}
```

- `path`: a directory only for this journal. `compose.journal.yaml` adds a volume for it.
- `runs` and `keep`: the most runs (up to 1024) and seconds to keep. Older runs are deleted.
- `expect`: the readings that would show the expected outcome, by resource.
- `window`: how many seconds after the decision a reading still counts.

The service only opens runs. It issues no requests, so it has no receipts, and it cannot
know which later reading belongs to a run. Its runs therefore stay `unknown`. Trusted
Python code can add what it knows, by naming the run and its correlation ID:

```python
from agentic_orchestrator.goal_lifecycle.storage import FileStore
from agentic_orchestrator.retrieval.journal import NAMESPACE, Journal

journal = Journal(FileStore("/journal", name="journal.json", namespace=NAMESPACE))
journal.receive(run_id, receipt)                     # a Receipt
journal.observe(run_id, reading, correlation)        # a MetricObservation
print(journal.export())
```

For runs from the service, the correlation ID is the run ID. Both methods return a reason.
If you set `runs` or `keep` for the service, pass the same values to `Journal` here. Every
writer applies its own limits to the whole file.

| State | Meaning |
| --- | --- |
| `unknown` | No independent reading yet. A receipt alone, or an error reply, stays here. |
| `partial` | Some readings are missing, or only some are in range. |
| `satisfied` | Every expected reading was seen in range. |
| `failed` | Every expected reading was seen, and none is in range. |

A reading counts only if it is current when added, measured after the decision and any
receipt, in scope, not derived from others, and from another source and producer than the
receipt. The newest one counts. A receipt can come late or never, and no request is
repeated because of it. `satisfied` says that the condition was seen. It does not say what
caused it.

**Lessons:** `journal.lessons()` counts verified outcomes for each exact version of a rule,
skill or twin. A lesson is only a candidate. `journal.rule(lesson, reviewer, ruling)` stores
a person's ruling (`keep`, `change` or `retire`) on exactly that lesson. Nothing reads it to
change a policy, skill or twin. Make such a change in its own reviewed version.

**References:** `Exact(space, references(journal, goals, space), clock)` offers conclusive
outcomes to the [retrieval](#optional-exact-retrieval) interface. It returns only outcomes
that are at most five seconds old, of goals that are still active in the same revision.

**Deletion:** `journal.revoke(run_id)` keeps a run as history but stops its use.
`journal.delete(run_id)` deletes it, and `journal.delete()` deletes everything. A damaged or
unknown file is refused and not changed. The service then does not start. If writing fails
later, reviews continue, and the inspection counts the failures.

To remove the journal, delete `journal` from the coordinator file. The file stays until you
delete it. Its runs contain no goal text.

## Complete shadow example

[SHADOW.md](SHADOW.md) runs all optional parts together with DUMMY data, with a diagram, the
exact commands and how to follow one review from goal to outcome.

## Optional guarded actions

[GUARDED.md](GUARDED.md) describes an optional guard in its own container. It runs one action that
the service recommended and an operator approved, at most once, through a normal control app. The
service itself still sends nothing here. In an experiment file you can also
[let the Orchestrator act](EXPERIMENTS.md#let-the-orchestrator-act) without the guard. With `actions` in the coordinator file, an admitted review also
gets an `action` in the inspection, and the log has its ID. This is data for the operator:

```json
"actions": {"path": "/run/actions/actions.sock", "lifetime": 300, "offers": {
  "node:92": {"action": "set-level-92", "parameters": {"level": 5},
              "expect": [{"metric": "level", "unit": "points", "low": 4.5, "high": 5.5}]}}}
```

`offers` names one fixed action for a resource. `actions` needs `assurance`. A goal revision has
one open request at a time, for `lifetime` seconds. The guard uses `path` to ask whether a request
still stands. The controller's API has no login, so read
[Before you connect real equipment](GUARDED.md#before-you-connect-real-equipment) first.

## Optional network context

The service can find out which apps, nodes and tools a controller exposes, and keep that up to
date. This is off unless `AGENTIC_NETWORK_CONTEXT` names a configuration file. It sends only `GET` requests,
delays nothing and permits nothing. See [Network context](CONTEXT.md#in-the-service). The review loop uses it only with
`AGENTIC_CONTEXT_REVIEWS`. [CONTEXT_EXAMPLE.md](CONTEXT_EXAMPLE.md) runs everything together with DUMMY data.

## Package layout and earlier import paths

Each package has one responsibility. The service image contains only the
packages marked yes. Being in this directory does not load, enable or authorize
anything.

| Package | Contents | In the service image |
|---|---|---|
| `runtime` | `Service`, its configuration and backend selection, `coordinator`, and `context_reviews`, which lets it [ask with the network context](CONTEXT.md#in-the-review-loop). `execution` [carries out a suggestion](EXPERIMENTS.md#let-the-orchestrator-act) and `handover` gives it to the guard, both only if the file says so | yes |
| `config` | the [one experiment file](EXPERIMENTS.md): its settings, defaults, reader and minimal example | yes |
| `goal_lifecycle` | `goals`, `storage`, `operator_intake`, `goal_client` | yes |
| `observation` | `evidence`, `intake`, `inspection`, `mcp`, `metrics`, `metric_ledger`, `sources`, `rest`, `mcp_source`, `transport`, `collector` | yes |
| `retrieval` | `memory` references and exact lookup, `experience` for notes and lessons, `outcomes` and `learning` for [what came of a suggestion](EXPERIMENTS.md#outcomes-and-lessons) | yes |
| `reasoning` | `scheduler`, `policies`, `planner`. `context_contract` and `context_reasoner` [ask with the network context](CONTEXT.md#asking-with-the-context) | yes |
| `workflows` | `skills`, `dummy_skill` | yes |
| `twin_adapter` | `twin`, which checks worker replies | yes |
| `context` | `contracts`, records of the [network context](CONTEXT.md). `discovery` and `registry` find out what a controller exposes, `normalization` turns that into records, `semantics` adds what reviewed profiles say about them, `service` builds it all, `refresh` keeps it up to date, `bindings` turns advertised metrics into qualified observations, `graph` answers questions about what is connected, `correlation` puts samples side by side that belong together, and `memory` with `storage` keeps an optional history, and `skill_selection` finds declared skills that fit a node, `builder` makes the small view for one turn, `consultation` gets what a provider asks for, `action_planning` compares a plan with reviewed actions, `action_handoff` shows the result next to an existing action request, and `feedback` links a turn to its outcome | yes |
| `coordination` | `commitments`, `cooperation` | no |
| `catalogue` | `skill_catalogue`, `dummy_packages` | no |
| `assurance` | `shadow_admission` | no |
| `dummy_exercise` | `guarded_dummy`, `dummy_reconciliation`, `dummy_lifecycle` | no |

The twin worker in `twin_fixture/` keeps its own image and configuration.
Markdown files stay in `skill_packages/`. `assurance` imports nothing from the
other packages. Only `dummy_exercise` imports it.

Use the package paths in new code. Every earlier path still works, including
`agentic_orchestrator.<module>`, the four modules at the repository root,
`/goals.py` in the image and commands such as
`python -m agentic_orchestrator.dummy_skill`. The examples above use the earlier
paths. Both paths give the same classes, so records from either pass exact type checks.
The root modules now need `agentic_orchestrator/` beside them, so copy both if you
use them outside this repository.

`agentic_orchestrator.memory` combines `retrieval.memory` with the setup in
`runtime.composition`. Every other earlier path is the same module object as its
new one. The Dockerfile lists each file, so add a new service module there.

To upgrade, rebuild the image. Settings, defaults and the version 1 `goals.json`
format are unchanged, so an existing volume needs no migration. To roll back,
rebuild from the previous revision and keep the volume. Do not share pickled
objects between revisions. A pickle records the module path, and an older
revision cannot load the new ones.

Run `python -m pytest -q tests/contracts/test_orchestrator_layout.py`.
