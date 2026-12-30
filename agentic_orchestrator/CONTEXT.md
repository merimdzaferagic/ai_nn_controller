# Network context

The `context` package describes the network that an orchestrator watches: controllers, apps,
nodes, the metrics and operations that apps expose, and stated relationships. It is optional
and off by default. It never permits anything, calls a tool or sends a command.

## Records

`agentic_orchestrator.context.contracts` has immutable records. A `Snapshot` holds
everything known at one time, and a later generation replaces it as a whole.

| Record | Says | Does not say |
|---|---|---|
| `Controller` | where it was reached, which environment it belongs to, which run of it answered | who really answered |
| `Node` | an app or export names this node | that it is connected |
| `Application` | an app with this name is registered | what it is for |
| `Membership` | the app reads or controls the node | that two apps on one node are related |
| `Measurement` | the app advertises a metric with this name | a value, unit or time |
| `Operation` | the app exposes this, with exactly this input schema | that anybody may use it |
| `Relation` | somebody stated a relationship between two records | anything about other pairs |
| `Meaning` | somebody stated a domain, role, unit or purpose for a record | that others agree |
| `Gap` | something could not be read completely | that it is absent |

Every record except `Gap` has a `Claim`: its source, how long it is valid, whether it still
stands, and its basis. `observed` comes from an interface, `declared` from a reviewed
descriptor and `inferred` from a named rule.

Meanings are kept apart from the things they describe, because an app's name or a metric's
name proves nothing. `snapshot.meaning(ref, "unit")` returns the value and its basis. It
returns `(None, "unknown")` if no current source states one and `(None, "conflict")` if
sources disagree. Both statements stay in the snapshot. There is no value called unknown.

`Operation.kind` is `read`, `inspection`, `operation`, `command` or `unknown`. It describes
what is exposed. A command that is exposed as a tool is still a command.

## References and versions

`ref(kind, *names)` gives a readable reference such as `node:lab:3`. It includes the
controller, so equal names on two controllers stay apart, and it does not change when the
context is read again. Names that would be ambiguous or too long get a SHA-256 form.

`snapshot.digest` identifies the content and ignores times and the generation.
`Operation.digest` identifies one exact schema. `encode` gives canonical JSON and `decode`
accepts only the version `network-context/1` with exactly its fields. A new version would
need its own decoder. Records, text, schemas and documents have fixed limits, and an
oversized one is refused, not cut.

```python
from agentic_orchestrator.context.contracts import (
    Application, Claim, Controller, Meaning, Measurement, Membership, Node, ref, snapshot)

seen = Claim("discovery", "observed", 100, 160)
level = ref("measurement", "lab", "Demo", "3", "level")
found = snapshot(
    1, 100, 160,
    controllers=(Controller("lab", "http://controller:8000", "synthetic", "bench", seen),),
    nodes=(Node("lab", "3", seen),), applications=(Application("lab", "Demo", seen),),
    memberships=(Membership("lab", "Demo", "3", True, False, seen),),
    measurements=(Measurement("lab", "Demo", "3", "level", seen),),
    meanings=(Meaning(level, "unit", "dB", Claim("bench-profile", "declared", 0, 86400)),))
assert found.meaning(level, "unit") == ("dB", "declared")
assert found.meaning("node:lab:3", "domain") == (None, "unknown")
```

## Discovery

`context.discovery.ControllerDiscovery` asks one configured controller what it exposes. It
sends only these GET requests and finds new apps without their names in code or settings:

| Request | Used for |
|---|---|
| `/mcp/` | expected server name and version, number of tools |
| `/observations?limit=1` | ID of this run of the controller, if the optional export is on |
| `/apps`, `/apps/{app}/info` | apps, their state, and the nodes and names they read or control |
| `/mcp/tools/{app}`, `/mcp/schema/{tool}` | tools with their type and exact input schema |

It never calls a tool, reads a measurement or takes anything from an app's queue. It follows
no redirect and no address from an answer. Tool descriptions are dropped.

```python
import asyncio
from agentic_orchestrator.context.registry import DiscoveryRegistry, controller_discovery

kinds = DiscoveryRegistry({"controller": controller_discovery(["http://controller:8000"])})
source, = kinds.configure([{"type": "controller", "options": {
    "name": "lab", "origin": "http://controller:8000",
    "environment_type": "synthetic", "environment_id": "bench"}}])
found = asyncio.run(source.discover())
print(found.status, [app.name for app in found.apps], found.gaps)
```

Reviewed code lists the allowed origins and token providers. Configuration can only choose
among them. `timeout` (10 seconds) covers the whole discovery and `lifetime` (60 seconds)
is how long the answer counts. `apps` and `nodes` can narrow what is looked at.

`status` is `complete`, `partial` or `unavailable`. Every reason for less than complete is a
`Gap`, such as `timeout`, `redirect`, `truncated`, `too-many-apps`, `invalid-schema` or
`changed`. A fault in one app leaves the others usable. Without a usable list of apps there is
no answer at all. Limits are 64 apps, 256 tools, 64 nodes per app and 256 names per node.

The list of apps is read again at the end. An app whose state differs then has no state and the gap
`changed`, so it does not count as running. An app that is no longer listed is left out. Apps outside
the configured scope do not matter. Discovery reserves a fifth of the time left after the first listing
for the closing checks. If app details time out, the details already read can still be used after
those checks succeed. If the final list or the recheck of a known instance times out, that controller
is unavailable until a new reading succeeds. Other controllers remain usable.

If the controller restarts during a reading, or stops showing its
instance ID, the answer is `unavailable` with the gap `changed`, because everything read belongs to a
run that may be gone. `no-instance` alone means that the export is off, so a restart of the controller
cannot be noticed and the answer is always partial.

The API has no login of its own, so the expected name proves nothing about who answered. It
reports neither units, roles nor connections between nodes, and none are guessed.

## Kinds of tools

`context.normalization.CapabilityNormalizer().normalize(found)` turns discoveries into the
records of a snapshot. Every tool gets a kind:

| Kind | Tools |
|---|---|
| `read` | the generated measurement tool |
| `inspection` | the generated tools for state, command results and jobs |
| `operation` | methods that an app offers as agent controlled |
| `command` | direct commands, and the tool that starts or stops an app |
| `unknown` | everything else |

The controller's label, the exact name and, for generated readers, the exact schema must
agree. If they do not, the kind is `unknown` and a gap says why, for example
`name-collision`, `changed-schema` or `unknown-type`. `missing-tool` means that an app should
have a generated tool that is not listed, which happens when two tools share a name. Text in
a schema or description is never read as an instruction and never changes a kind.

`consultable(operation)` is true for `read` and `inspection`. It means that the tool only
looks. A kind is no permission: the separate guard keeps its own rules and does not use this.

`inputs(operation)` returns the name, type, range, choices and need of each input. It reads
flat schemas of numbers, integers, booleans and strings. Any other schema is unsupported as a
whole, with a reason. The exact schema stays in the record.

## Domains and profiles

Apps and nodes do not say what they are for or which unit a value has. A person can describe
that in two optional JSON documents. Neither needs a change to an app, a node or this code.

* A **domain** is a vocabulary: `name`, `roles`, `relations`, `quantities` with their valid
  units, and `directions`. There are no built-in domains. Any area can be added.
* A **profile** uses those words for exact names of one controller and one environment. It has
  `nodes`, `applications`, `metrics`, `operations` and `relations`, a `revision` such as
  `1.0.0`, and a validity in Unix seconds. Every part may be left out. What is not described
  stays unknown.

```python
import hashlib, json
from pathlib import Path
from agentic_orchestrator.context.semantics import SemanticCatalogue

folder = Path("agentic_orchestrator/context/profiles")
reviewed = {"dummy_profile.json": hashlib.sha256((folder / "dummy_profile.json").read_bytes()).hexdigest()}
catalogue = SemanticCatalogue.build(
    json.loads((folder / "dummy_domains.json").read_text()),
    [((folder / name).read_bytes(), sha256) for name, sha256 in reviewed.items()])
assert catalogue.profiles[0].claim.basis == "declared"
```

In real use, write the reviewed SHA-256 into the configuration instead of computing it from
the file. Only that exact content is accepted. Unknown words, units or fields, repeated
descriptions and another schema version are refused when the profile is read.

`catalogue.apply(records, now)` adds relations and meanings to the records of the normalizer
and changes none of them. What a profile says has the basis `declared` and names the profile
and its revision, so it is never mistaken for something that was discovered. Profiles that
disagree give `conflict`. These gaps say what did not fit:

| Gap | Meaning |
|---|---|
| `described-but-not-found` | the profile names something that was not discovered; nothing is created |
| `description-of-another-version` | the operation's schema is not the one that was reviewed |
| `profile-not-valid-now` | outside its validity, so the whole profile is ignored |
| `profile-for-another-environment` | the controller belongs to another environment, so the same |
| `profile-revoked` | the profile was revoked in the [history](#history), so the same |

`purpose` and `constraint` are text for people. Nothing interprets them. A profile cannot
approve, permit or start anything, and nothing is downloaded or run to read one.

## In the service

Name a file in `AGENTIC_NETWORK_CONTEXT` and the service builds the context by itself and
keeps it up to date. The file must be readable by user 10001 and not writable by its group or others:

```json
{"version": 1,
 "environment": {"type": "synthetic", "id": "bench"},
 "sources": [{"type": "controller", "options": {"name": "lab", "origin": "http://aic_server:8000"}}],
 "domains": [{"name": "dummy-transport", "roles": ["relay"]}],
 "profiles": [{"path": "/config/dummy_profile.json", "sha256": "<the reviewed SHA-256>"}],
 "limits": {"every": 20}}
```

`domains`, `profiles` and `limits` may be left out, and so may [`store`](#history). The container has no network by default, so
join it to the controller's network in your own compose file, as for the
[review loop](README.md#optional-review-loop). Without the variable, or with
`"enabled": false`, nothing is asked. An invalid file stops the service with exit code 2.
Changes to the file apply after a restart.

| State | Meaning |
|---|---|
| `disabled` | switched off with `"enabled": false` |
| `initializing` | no result yet |
| `ready` | complete and still valid |
| `partial` | usable, but with gaps that a reader must look at |
| `unavailable` | no result, or one that has expired |

All of this runs beside the rest of the service. Goals, reviews and shutdown never wait for it,
and a failure stays inside it.

With `AGENTIC_INSPECTION=true` the snapshot has a `context` field with the state, counts and
gaps. Gaps name apps by their reference. Each change is one log line marked `"audit": "context"`,
with counts and reasons only. Neither contains addresses or descriptions.

In code, `NetworkContextService.snapshot()` returns the context only while it is `ready`, and
`snapshot(partial=True)` also accepts a partial one. Otherwise the answer is `None` and a
caller that needs the context should abstain. `await first()` waits for the first result.
`last_known()` returns the latest usable context, however old, for display only.

A source counts only for the controller that it is named after, in the configured environment
and at the current time. If any source breaks this, there is no context at all.

## Staying up to date

The service reads everything again every 20 seconds and replaces the snapshot as a whole, so a
reader has the old one or the new one and never a mixture. `limits` sets the pace, in seconds:

| Name | Default | Meaning |
|---|---|---|
| `every` | 20 | between two readings; at the latest after half of the remaining validity |
| `retry` | 2 | after a failure, then twice as long each time; also the shortest pause |
| `most` | 300 | longest pause after failures |
| `attempts` | 20 | failures in a row without any usable context before it gives up |
| `wait` | 30 | for the answers to one reading |
| `remember` | 900 | how long something out of reach is kept as last known |

Pauses are up to a fifth shorter at random, so several orchestrators do not ask together.
`wake()` asks for a reading soon, also after giving up.

**Gone or out of reach.** A record that is missing from a completely read list is gone. If the
list was cut off or the controller did not answer, nothing is deleted. The record stays with
its old time and the availability `unavailable`, so `claim.current(now)` is false. If no
controller answers, the state is `unavailable` at once and only `last_known()` still shows
the earlier context.

**Relying on it.** A turn, plan or skill binding notes what it relies on and asks again right
before it uses the result:

```python
basis = context.basis("operation:lab:Demo:Demo_hold")
...
if context.objections(basis):    # (reference, reason) pairs
    ...                          # discard the result
```

A basis covers the records, everything they need and what is said about them. The reasons are
`gone`, `lost` (out of reach), `changed`, or `unavailable` for the whole context. An app that was
removed and added again counts as changed. So does everything of a controller that restarted.
If it restarts while it is read, its records are out of reach until a reading covers a single run.
Other controllers stay usable.
If a controller has no instance ID, a restart shows only as an interruption, so everything
counts as changed after one. A restart between two readings can then go unnoticed, which is
why such a context is always partial.

A basis is no permission, and a reading can be up to `every` seconds old. The guard and the app
still make their own checks.

## From advertised metrics to observations

An advertised metric is a name. It has no value, and its unit and the time of its values are not
known. `context.bindings` turns it into observations only if a reviewed rule says what it is. The
rule names the fields of one controller. Which nodes have them comes from the context, so a new
node or app needs no change:

```json
{"version": 1, "readers": [{
  "source_id": "bench-levels", "controller": "lab", "producer": "dummy", "trusted_time": true,
  "metrics": [{"key": "target_gain", "field": "amp1_target_gain", "type": "number", "unit": "dB"}],
  "options": {"sampled_on_send": true}}]}
```

```python
from agentic_orchestrator.context.bindings import ObservationBinder, read_rules
from agentic_orchestrator.observation.rest import rest_sources

binder = ObservationBinder(context, read_rules(text), rest_sources(["http://aic_server:8000"]))
await binder.update()           # again after each refresh of the context
collector = binder.collector    # None if the context no longer supports it
```

`trusted_time` and `options` mean the same as for the
[REST source](README.md#reading-from-the-controllers-rest-api), and one of its two ways to state
the time is needed here too. Without one, values stay `unqualified`. The controller's address
comes from the context and must be among the allowed origins. The export must be on
(`AIC_OBSERVATIONS_PER_NODE`), otherwise every value is `not-offered`.

`binder.plan` lists each series with the advertisements it rests on, and why others have none:

| Reason | Meaning |
|---|---|
| `no-controller` | the controller is not in the context or out of reach |
| `not-advertised` | no app names this metric; an app that reads "everything" names none |
| `no-acquisition-data` | the node's own time or identity field is not advertised |
| `unit-conflict`, `time-conflict` | a profile says something else than the rule |
| `unsupported-node` | the export cannot serve this node number |
| `too-many-nodes`, `too-many-series` | a limit of a source (64) or a collector (1024) |

* **One sample stays one.** A node is read once per metric, however many apps advertise it, and
  the series names no app. Rules that would give a sample two identities are refused.
* **Resources** are named `node:<controller>:<node>`, so equal numbers at two controllers stay
  apart. Goals must use the same name. `"resource": "node:"` gives the shorter `node:3` instead,
  for one controller only.
* **Time and identity** stay those of the sample, also after a rebuild.
* **Changes.** `collector` is `None` as soon as something it rests on is gone, changed or out of
  reach. `update()` then begins a new one. As after any restart, only what is measured from then
  on counts as evidence. Changes elsewhere in the network leave the collector alone.

This reads the controller's own copies and takes nothing from an app's queue. The generated
measurement tools are not used: they show only what still waits in such a queue, without time
or identity. Nothing joins the message broker. The service does not start a binder itself.

## As a graph

`context.graph.graph(snapshot, now)` returns an immutable graph of everything that is current. It
answers which apps, metrics and operations belong to a node, and what was stated about the
connections between nodes:

```python
from agentic_orchestrator.context.graph import graph

net = graph(found, 100)    # the snapshot from the first example
print([a.name for a in net.applications("node:lab:3").items])    # ['Demo']
print([m.name for m in net.measurements("node:lab:3").items])    # ['level']
print(net.links("node:lab:3").items)                             # () because nobody stated any
```

| Question | Answer |
|---|---|
| `applications(node)`, `measurements(node)`, `operations(node)` | the records that name this node |
| `nodes(ref)` | the nodes that an app, metric or operation names |
| `edges(ref, *kinds)` | every edge with its kind, direction, claim and the record behind it |
| `links(node, *kinds)` | only the stated relations between nodes |
| `path(a, b, *kinds)` | a shortest chain of stated relations of exactly these kinds |
| `crossings()` | the relations between two different known domains |
| `domain(ref)` | the stated domain, or `None` |

**Nothing is guessed.** Sharing an app, a controller, a domain or a similar name connects no
nodes. A path has the status `stated`, `disputed`, `cut-off` or `unknown`. `unknown` means that
nobody stated one, not that there is none. A stated path does not show that anything passes along
it. An operation that names no node is not among `operations(node)`; `edges(app, "exposes")`
has all of an app's operations.

Relations that do not become edges are in `left_out` with their reason:

| Reason | Meaning |
|---|---|
| `not-current`, `end-not-current` | the statement or one of its ends is expired or out of reach |
| `disputed` | sources state different directions for the same pair and kind; none of them is used |
| `not-declared` | only a reviewed profile may join two domains or controllers, or a node without a known domain |
| `another-environment` | the ends belong to different environments |
| `not-between-nodes`, `reserved-kind` | not a relation that this graph can hold |

Answers have at most 256 items and `complete` says whether that was all. A path has at most
`depth` steps (8, at most 16). A question about something unknown raises `ValueError`, so it is not
mistaken for an empty answer.

`MemoryGraphStore` keeps the newest snapshot and refuses an older one. Anything with the methods of
`GraphStore` can replace it. There is no graph database.

## Putting samples side by side

`context.correlation` answers a question such as "do these two values agree?" from qualified
samples, or says why it cannot. A reviewed policy fixes everything that would otherwise be a guess:

```json
{"version": 1,
 "units": [{"name": "W", "dimension": "power"}, {"name": "mW", "dimension": "power", "factor": 0.001}],
 "policies": [{
   "name": "dummy-levels", "method": "agreement", "options": {"tolerance": 0.5}, "window": 6, "max_age": 30,
   "terms": [{"name": "here", "metric": "level", "unit": "W", "clock_error": 0.1},
             {"name": "there", "metric": "level", "unit": "W", "clock_error": 0.1,
              "relation": "link", "direction": "out"}]}]}
```

```python
from agentic_orchestrator.context.correlation import Correlator, evidence

answer = Correlator.read(text).correlate("dummy-levels", "node:lab:3", evidence(collector), net)
print(answer.status, answer.outcome, answer.reason, answer.support, answer.links)
```

* **What is joined.** A term belongs to the node that is asked about or, with `relation`, to the one
  node that a stated relation joins to it. Several such nodes are `ambiguous-link`, and none is
  chosen. Equal names or numbers join nothing. If goals use other resource names, `resources`
  maps them to nodes.
* **Units** are converted only as registered and only within one dimension:
  `value * factor + offset` is the value in the base unit. Names must match exactly. Give a
  logarithmic unit such as `dBm` its own dimension.
* **Time.** The samples of all terms and sources must certainly lie within `window` seconds,
  including the stated `clock_error`. The newest set that does is used. If the errors leave it open,
  the reason is `time-uncertain`.
* **Samples** count once, even if they arrive twice. Expired, derived, twin or foreign samples and
  those without a required `quality` do not count. `ignored` lists them with the reason.
* **Contradictions.** If several sources report a term and differ by more than its `tolerance`, the
  status is `conflict` and `conflicts` names the samples. Nothing is averaged and no source wins.
  A policy can name one `source` instead.

The status is `matched`, `conflict` or `unknown`. `support` and `links` name every sample and relation
that the answer rests on, and it holds until `valid_until`. `means` is always `temporal-association`:
the values occurred together, and nothing shows that one caused the other.

The built-in methods are `agreement` (`agree` or `differ`) and `together`, which says only that there
are matching samples. Reviewed code can pass more to `Correlator`. Configuration can only name them.

## History

By default nothing about earlier contexts is kept, and no file is written. Add `store` to the
configuration to remember them:

```json
"store": {"path": "/context-history", "revisions": 16, "keep": 2592000}
```

`path` is an existing directory only for this store, writable by user 10001, on a volume of your
own. Without `path` the history stays in memory. `revisions` (16, at most 64) and `keep` (30 days, at
most 366) limit it, and so does a total size of 16 MiB. The oldest go first.

* **Revisions.** Each change of the content adds one, with the time it was first and last seen, the
  number of differences and what was out of reach. The addresses of controllers and the names of
  apps and nodes are part of it, measured values are not. It stays in this directory. Protect it
  like other operating data.
* **Profiles.** It notes which exact profiles were configured and when. `ContextMemory.revoke(sha256)`
  bans one for good, also after a restart and after `delete()`. The next refresh of the context
  leaves its descriptions out and says `profile-revoked`.

**The past is never the present.** Everything is marked as unavailable and expired before it is
stored. After a restart the service starts with no context and must discover the network again.
`ContextMemory.revisions()` is for people and comparisons only.

A store that is damaged, too large, of another version or of another environment is refused and
left as it is. The service then stops with exit code 2. If storing fails later, the context goes
on without it, and `stored` in the inspection says `failed`. Several processes can use one
directory. To go back, remove `store` from the configuration. Goals, journals and memory
references keep their own stores and formats.

## Skills that fit

A listed [skill package](README.md#markdown-skill-packages) can be used only where it fits. A
reviewed declaration beside the package says what it needs. The `SKILL.md` format does not change.

```json
{"version": 1, "skills": [{
  "skill": "dummy-gain-review", "version": "1.0.0", "scope": "bench/node:lab:3",
  "sha256": "<digest of the reviewed SKILL.md>", "handler": "dummy-gain-threshold@1.0.0",
  "domains": ["dummy"],
  "capabilities": [{"kind": "measurement", "name": "level", "app": "Demo", "means": {"unit": "dB"}}],
  "evidence": [{"metric": "gain", "unit": "dB"}],
  "outputs": ["review"]}]}
```

```python
from agentic_orchestrator.catalogue.consultant import ContextSkillConsultant
from agentic_orchestrator.context.skill_selection import SkillSelector

skills = ContextSkillConsultant(book, SkillSelector.read(text), context.snapshot, provenance="my-source")
loop = configure(document, goals, consultants={"skills": skills})
```

`book` is a catalogue that only this consultant uses, and `context` a `NetworkContextService`.
Handlers and approvals need trusted Python code, so no configuration file can enable this, and the
service image contains only the selector.

For each review, `SkillSelector.select` compares every declaration with the current context and the
observations of that review:

* The node named in `scope` must be current and in the same environment. Its domain must be stated
  without contradiction and be listed in `domains`.
* An app must offer each capability for exactly this node, now, and with the reviewed `means`. Leave
  out `app` only if one app offers it. Two are `ambiguous-capability`, and none is chosen.
  An operation can be required to exist. It is never called.
* The review must contain a current observation of each `evidence` metric of this node, in this unit.

Everything is compared by exact names. A skill that does not fit abstains with a reason such as
`another-domain`, `stale-capability` or `missing-evidence`. For those that fit, the catalogue checks
the file, digest, handler, reference cases and approval again, and then runs the registered
handler. A skill without a current approval gives `not-approved` and does not run. If what a match
rests on changes meanwhile, the reason is `context-changed`.

The note names the package, digest, handler, capabilities and observations behind each outcome, and
holds until its `valid_until` at most. It never repeats the text of a package, which is data and
cannot choose a handler. The note is advice for a person and permits nothing. Packages of format 1
still take only a whole `gain` in dB that is valid for at most five seconds.

## One turn

A turn of reasoning gets a small view of the network and never the whole context. It holds the node
of the goal and only what belongs to it: the readings of the review, the apps on this node with their
metrics and operations, one step of stated relations, correlations, skills that fit and history.
Nothing is sent anywhere by this part, and the messages of the existing reasoning do not change.

```python
from agentic_orchestrator.context.builder import ContextBuilder, Refused
from agentic_orchestrator.reasoning.context import TurnContext

turns = TurnContext(goals, context, collector, ContextBuilder.read(text), resources={"node:3": "node:lab:3"})
turn = await turns.prepare(review)     # raises Refused, for example "stale-evidence"
packet = turn.view.encode()
...
reason = turns.objection(turn)         # ask again before an answer counts. None means it still stands
```

`context` is a `NetworkContextService`, `collector` the one that gave the readings and `text`:

```json
{"version": 1,
 "local": {"relations": ["served-through"], "max_bytes": 8192, "names": true},
 "external": {"kinds": ["node", "evidence", "measurement"], "domains": ["dummy"], "max_bytes": 4096}}
```

* **Selection.** It follows fixed rules and gives the same bytes for the same facts. Other nodes,
  their apps and unrelated domains are not in it. `relations` names the kinds of relations that
  may be followed, and by default none is.
* **Size.** `max_bytes` (8192, at most 65536) also bounds the tokens, as a token has at least one
  byte. If the readings do not fit, there is no view. `left_out` counts everything else that did
  not fit, and `per_kind` (16) limits each kind.
* **Unknowns.** `unknown` says what is missing, contradictory or could not be read, for one entry or
  for the whole view. Metrics that the goal needs come first there.
* **IDs.** Entries have short IDs such as `m1`. `view.refs` says what they stand for and stays in this
  process. Addresses, references and schema texts are never in a view.
* **Names and words.** Names that apps chose are left out unless `names` is on, and then only
  simple ones are shown. `texts` adds purposes and constraints from reviewed profiles.
* **Outside.** `prepare(review, external=True)` needs a policy of its own that lists the domains it may
  tell about. Without one the answer is `not-shared`. An unknown domain, or an app or metric of an
  unlisted one, stays inside. The view names the kinds that it withholds. The ID of
  the goal, its metrics and the readings are part of every view.

`prepare` checks the goal, the readings and the context first. A context that ends within `margin`
seconds (5) is renewed, for at most `wait` seconds (5). `objection` gives a reason if the goal, the
readings, the history or anything that the view rests on has changed since. A change elsewhere in
the network does not matter.

## Asking with the context

A session can ask a provider about such a view. It uses version 2 of the
[reasoning messages](README.md#structured-reasoning). Version 1 is unchanged, and a provider of one
version cannot be used in a session of the other. The review loop
uses it only if you [configure that](#in-the-review-loop).

```python
from agentic_orchestrator.reasoning.context_reasoner import ContextRegistry
from agentic_orchestrator.reasoning.providers.context_provider import configure

registry = ContextRegistry(turns)      # has the local rule "deterministic"
configure(providers, registry)         # optional: the file format of AGENTIC_MODEL_PROVIDERS
session = registry.build({"provider": {"name": "local-model"}, "fallback": {"name": "deterministic"},
                          "timeout": 20, "allowance": {...}, "budget": {...}}, goals)
advice = await session(review)
```

* **Answers.** The decisions `review`, `observe`, `draft` and `abstain` remain. `plan` is new: up to
  eight steps, each with the ID of a listed operation, a purpose and one value for each input. `null`
  leaves a value to a person. An answer can also name skills to consult. `advice.prepared.view.refs`
  says what the IDs stand for.
* **Checks.** Every ID must be in the view and of the right kind. The goal, its revision and the
  generation of the context must match, and an input must fit its stated type, choices and range.
  Free text is not accepted as an input. Unknown fields, tool calls and web addresses are refused.
  The turn is checked again before an answer counts.
* **No permission.** A plan is a suggestion that nothing carries out. Someone with the authority must
  enter an action in the usual way.
* **Views.** A language model always gets the view for outside, also if it runs on the same machine.
  Without a policy for it, no model is asked and the fallback answers. The goal's words need
  `goal_text`, as in version 1.
* **Limits.** Allowance, budgets, timeout and fallback work as in version 1. The time to renew a
  context comes on top of the timeout.

It has been tested only against a local stub, not with a real model.

## Asking for more

A provider can ask for something before it settles on an answer: a metric of its view, or the
guidance of a skill in its view. `ContextConsultation` gets what is allowed and asks again with the
newest samples and context.

```python
from agentic_orchestrator.context.consultation import ContextConsultation, Limits, Mediator

mediator = Mediator(turns, lambda: binder.bindings, sources=("lab-export",), skills={"dummy-gain-review": skills})
consult = ContextConsultation(session, mediator, limits=Limits(rounds=3, requests=4, seconds=30))
found = await consult(review)     # found.reason, found.advice, found.rounds
```

* **Metrics.** A request can name a metric of the goal or a measurement of the view. It is read only if a
  reviewed rule [binds it](#from-advertised-metrics-to-observations) for this node and `sources` lists its source. The sources
  are the read-only ones of the collector. Operations cannot be requested, not even those that only
  read, because the controller's measurement tools take samples from an app's queue.
* **Skills.** `skills` maps names to consultants, one `ContextSkillConsultant` for each. The
  catalogue still checks the file, handler and approval. The result must come from the version,
  capabilities and samples of the request, and holds only plain values. It appears in the next view
  as `guidance`, if the policy for views has that kind. Digital twins are not reachable this way.
* **Every turn** takes the newest samples and has the context read again. If the goal, the context or
  a sample has changed in a way that matters, the answer is dropped and the reason is `stale`. By
  default every newer sample matters. Pass `changed` to `TurnContext` to use the tolerance of a
  [trigger policy](README.md#choosing-the-next-review) instead, which sources with frequent samples need.
* **The end.** It ends with a settled answer (`answered`), when a request brings nothing new
  (`no-progress`), after an answer that is more uncertain than `uncertainty` (0.9), or at a limit:
  `rounds` (3), `requests` (4), `seconds` (30), `total` requests of the session (256) or the budget
  of the session. The same thing is requested only once. The last answer that still stands is kept.
* **Nothing else.** Requests that name anything outside the view are refused, and the fallback is
  asked as usual. The result is advice. It cannot call an operation, approve or change anything.

By default nothing is listed, so nothing can be requested. `consult.adviser` can be given to the
[review loop](README.md#optional-review-loop) as its adviser. The loop's `timeout` must be longer than
`seconds`. A plan then counts as `review`. Only trusted code can set this up, not a configuration
file.

## From a plan to a recommendation

`ActionPlanner` compares each step of a plan with actions that a person has reviewed. The result is a
document for a person. It approves nothing and sends nothing. The
[separate guard](GUARDED.md) keeps its own configuration, approvals and checks, and does not read it.

```json
{"version": 1, "actions": [{
  "target": {"schema": "guard-target/1", "...": "what the guard answers to resolve"},
  "controller": "lab", "sha256": "<digest of the reviewed operation>", "effect": "sets-level",
  "requires": ["level"], "lifetime": 120,
  "expect": [{"metric": "level", "unit": "points", "parameter": "level", "within": 0.5}]}]}
```

```python
from agentic_orchestrator.context.action_planning import ActionPlanner, read_actions

planner = ActionPlanner(turns, read_actions(text))
for found in planner.recommend(advice):     # one for each step
    print(found.explain())                  # facts only. found.words has the provider's own
    reason = planner.objection(found)       # ask again before anyone relies on it. None: it still stands
```

`target` is the document that an approver gets from the guard for
[`resolve`](GUARDED.md#requests-to-the-guard). `sha256` is the `digest` of the operation in a snapshot,
as in a profile. `effect` must be what a [reviewed profile](#domains-and-profiles) says about it.
`expect` is a fixed range (`low`, `high`) or one around a proposed value.

| Status | Meaning |
|---|---|
| `linked` | The operation, version, node, resource, controller and effect are those of an entry, every value is within the guard's limits, the app runs and the evidence in `requires` is there. |
| `advisory` | Something is not certain: `unlisted`, `unsupported-operation`, `changed-schema`, `uncertain-effect`, `another-effect`, `not-running`, `missing-evidence` or `open-parameter`. No action is named. |
| `abstained` | It must not be considered: `direct-command`, `not-an-action`, `another-node`, `another-target`, `reserved-input`, `outside-limits`, `conflicting`, `repeated`, or the reason why the answer no longer stands. |

* Direct commands are never linked, whatever an entry says. `action` and `expires_at` belong to the
  guard, so a plan that fills them in is refused.
* A step that leaves `node_id` open means the node of the goal. Any other value must be exactly that
  node, also `0`. Otherwise the reason is `another-node`.
* Steps that set different values for one operation, or expect different values of one metric, are
  all refused. Pass open recommendations as `others` to compare with them too.
* A linked recommendation holds for `lifetime` seconds at most. `objection` gives a reason if the
  goal, the operation, its meaning or the app has changed, or if fresh evidence is missing. A restart
  forgets all of them, and a changed copy is `unknown`.

## A recommendation next to an action request

The configured [action requests](README.md#optional-guarded-actions) stay as they are. Each has
fixed values from `offers`, and exists only after the independent reviewer admitted the goal and the
readings. A plan neither makes nor changes a request, and the reviewer never sees a plan. `ActionHandoff` says whether the two agree:

```python
from agentic_orchestrator.context.action_handoff import ActionHandoff

handoff = ActionHandoff(planner, desk.confirm)       # desk is the ActionDesk of the loop
for found in handoff.report(advice, request):        # request: what the desk offered, or None
    print(found.explain())
    reason = handoff.objection(found, target)        # target: what the guard answers to resolve
```

`found.ready` is true only if the recommendation is `linked` and the desk confirms this request with
the same goal, revision, environment, resource, action, values and expected readings. It means that a
person can look at both. They still have to approve the unchanged request with the guard, which
accepts neither a report nor a recommendation and checks everything again on its own.

| Reason | Meaning |
|---|---|
| `no-request` | There is no action for this resource, or the reviewer did not admit the review. |
| `other-values` | The plan has other values or expects other readings than the configured action. |
| `another-request` | The request is about another goal, revision, environment, resource or action. |
| `altered` | The request or the report is not the one that was made. |
| `lapsed` | The desk no longer confirms the request, for example because it expired. |
| `target-changed` | The guard now shows another target than the reviewed one. |

Any reason of a recommendation can appear too.

## What came of it

`ContextFeedback` links a turn to its run in the
[outcome journal](README.md#optional-outcome-journal). The journal stays the only place that says how
a decision ended. This adds the context version, the recommendation, the skills that the answer cited
and what an operator chose.

```python
from agentic_orchestrator.context.feedback import ContextFeedback
from agentic_orchestrator.context.storage import open_feedback

feedback = ContextFeedback(("synthetic", "lab"), journal, open_feedback("/context-feedback"))
feedback.note(run, advice, service.snapshot(), recommendation)    # run: the ID of the journal's run
feedback.decide(run, "bob", "approved")                           # what the operator did with the guard
for told in feedback.history(service.snapshot()):
    print(told.episode.run, told.verdict, told.receipt, told.outcome, told.stands)
```

Without a store it stays in memory. A store needs an existing directory of its own. All callers are
trusted code. Values, readings and the provider's words are not kept.

* **A receipt is not an outcome.** `receipt` says that a request arrived. `outcome` comes only from
  independent readings: `unknown`, `partial`, `satisfied`, `failed`, `contradictory` if the newest
  readings of two sources disagree, or `revoked`.
* **Past is not present.** `stands` is true only if everything that the turn relied on still says the
  same. `references(book, space, current)` is a source for `Exact`, so the next turn gets recent
  verified outcomes as history. It leaves out contradictions and everything that no longer stands.
* **Lessons are counts.** `lessons()` counts verified outcomes for an exact version of an operation or
  skill at one node. An operation counts only if the action was approved and its receipt was accepted.
  `quality()` counts where sources agree. A count does not say what caused an outcome.
* **Suggestions wait for a person.** `suggest()` keeps a correction of what is said about one record.
  A model may suggest only plain names, and they need a verified outcome before `review()` accepts them.
  `corrections()` lists what was accepted and still fits. It changes no profile: edit the
  [profile](#domains-and-profiles) and approve its new digest.

By default the last 256 episodes are kept for 7 days. An episode goes when its run leaves the journal.
`export()` returns everything as JSON, and `delete()` removes it.

## In the review loop

Name a file in `AGENTIC_CONTEXT_REVIEWS`, and set `"adviser": "context"` in the file of the
[review loop](README.md#optional-review-loop), to let the loop use all of this. It also needs
`AGENTIC_NETWORK_CONTEXT`. [CONTEXT_EXAMPLE.md](CONTEXT_EXAMPLE.md) runs a complete example.

| Field | Meaning |
|---|---|
| `version` | 1 |
| `rules` | the [rules](#from-advertised-metrics-to-observations) for observations. Each need of the loop must have one. |
| `views` | what [one turn](#one-turn) may see |
| `partial` | also use a context with gaps, by default no |
| `correlations` | the [policies](#putting-samples-side-by-side), all applied to every turn |
| `skills` | the [declarations](#skills-that-fit). Trusted code must pass a factory for each. |
| `request` | the `source_id` of each rule whose metrics a provider may [ask for](#asking-for-more) |
| `reasoning` | as in [Asking with the context](#asking-with-the-context), by default the local rule |
| `actions` | the reviewed [actions](#from-a-plan-to-a-recommendation) |
| `feedback` | `path`, `episodes` and `keep` for [what came of it](#what-came-of-it). `"history": true` shows verified outcomes to later turns. It needs the loop's `journal`. |
| `limits` | `every` (1), the seconds between two readings, `wait` (2) for one request, and those of a [consultation](#asking-for-more) |

* **The loop keeps its own part.** Its sources, reviewer, journal and actions work as before. The reviewer and an
  action request see only the loop's readings and never an answer of a provider. This part reads the same
  controllers again and no others.
* **A goal names a node of the context**, for example `node:lab:3`. Use this name in the loop's sources and needs
  too.
* **A plan counts as `review`** for the loop. The recommendation stands next to the result as `context`, in the
  inspection with the provider's words and in the log without them.
* **It fails closed.** Without a context or fresh evidence there is no advice, and the loop tries again later.
  If the feedback cannot be written, the review stands and `noted` is `failed`. With `history`, a store that
  cannot be read means that there is no advice.
* **Models** come from `AGENTIC_MODEL_PROVIDERS`, in the same format as for the loop alone.
* **Restart.** Goals, journal and feedback stay. Open recommendations are forgotten, and the budget starts again.

Skills are code, so configuration alone cannot add one. Start the service from trusted code:

```python
from agentic_orchestrator.runtime.service import Service

# A factory gets a SkillSelector for this skill and a function that returns the current context.
Service(os.environ, skills={"dummy-gain-check": build_consultant}).run()
```

Run `python -m pytest -q tests/contracts/test_network_context.py tests/contracts/test_context_normalization.py tests/contracts/test_context_semantics.py tests/contracts/test_context_graph.py tests/contracts/test_context_correlation.py tests/contracts/test_context_skill_selection.py tests/contracts/test_context_builder.py tests/integration/test_context_discovery.py tests/integration/test_context_service.py tests/integration/test_context_refresh.py tests/integration/test_context_bindings.py tests/integration/test_context_memory.py tests/integration/test_context_skills.py tests/integration/test_context_turns.py tests/contracts/test_context_contract.py tests/integration/test_context_reasoner.py tests/integration/test_context_consultation.py tests/integration/test_context_action_planning.py tests/integration/test_context_action_handoff.py tests/integration/test_context_feedback.py tests/integration/test_context_reviews.py tests/integration/test_context_example.py`.
