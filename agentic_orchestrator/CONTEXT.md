# Network context

The `context` package describes the network that an orchestrator watches: controllers, apps,
nodes, the metrics and operations that apps expose, and stated relationships. It is optional
and nothing loads it by default. It never permits, calls or sends anything.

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

Run `python -m pytest -q tests/contracts/test_network_context.py`.
