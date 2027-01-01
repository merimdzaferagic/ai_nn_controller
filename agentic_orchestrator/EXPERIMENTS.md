# One experiment from one file

You describe an experiment in one YAML file and start it with one command. You say in plain words what
you want, and the Orchestrator reads the network through the controller, judges what it sees and looks
again. Every other stage is optional and off until your file turns it on.

The service can suggest an operation. You choose who carries it out:

- you, with your own means. This is the default.
- the separate [guard](GUARDED.md), after an operator approved exactly that one.
- the Orchestrator itself, if your file says `execution.mode: direct`. See
  [Let the Orchestrator act](#let-the-orchestrator-act).

If you use the earlier environment settings, nothing changes for you. See
[Upgrade and go back](#upgrade-and-go-back).

## Quick start

You need the controller and an endpoint that speaks Chat Completions. Run this from the root of the
repository.

```sh
mkdir -p my-experiment
echo '{"services": {"aic_server": {"environment": {"AIC_OBSERVATIONS_PER_NODE": "20"}}}}' > my-experiment/controller.json
docker compose -f docker-compose.yml -f my-experiment/controller.json up --build --detach
cp agentic_orchestrator/config/minimal.yaml my-experiment/experiment.yaml
chmod 644 my-experiment/experiment.yaml
printf 'ALICE_TOKEN=%s\n' "$(openssl rand -hex 32)" > my-experiment/keys.env
chmod 600 my-experiment/keys.env
```

The second line lets the controller keep its last readings. Your nodes and apps do not change.

Open `my-experiment/experiment.yaml` and say which values you want to read and what they mean. This fits
node 3 of the example network:

```yaml
controllers:
  - name: lab
    origin: "http://aic_server:8000"
    nodes: [3]
    metrics:
      - {field: amp1_target_gain, name: gain, unit: dB, time: sent}
```

`time: sent` says that the node measures anew for every message. Without `metrics` the model can still
look at values with the app's tools. Those have no unit and no time, are often `null` because an app
reads each message only once, and never count as evidence.

Then set the address and the name of your model. If it needs a
key, add `api_key_env: MODEL_KEY` below the model and a line `MODEL_KEY=...` to `keys.env`. The address
must then start with `https://`, because a key needs https, or an endpoint on this machine. Then check
the file, start the service and ask how it is:

```sh
export AGENTIC_EXPERIMENT=$PWD/my-experiment
export AGENTIC_CONTROLLER_NETWORK=$(docker network ls --format '{{.Name}}' | grep aic_network)
aic() { docker compose -f agentic_orchestrator/compose.experiment.yaml "$@"; }
aic run --rm --build agentic_orchestrator --check
aic up --build --detach
aic exec agentic_orchestrator python -I -S /main.py --status
```

`--check` starts nothing. It prints the parts and stages that this file would run, or the setting that
is wrong. In `--status`, `"ready": true` means that the controller was found. If it says `No status` right
after the start, wait a few seconds and ask again.

Now say what you want. The first line is your token, and the rest is your request:

```sh
token() { sed -n 's/^ALICE_TOKEN=//p' my-experiment/keys.env; }
{ token; echo "Watch the gain of node 3"; } | aic exec -T agentic_orchestrator python -I -S /main.py --say
```

The answer has `"state": "active"`. The model chooses read-only tools, reads the node and answers, and
does so again every minute. `--status` shows the last answers. Stop with `aic down`, which keeps the
stored state.

If your request does not name a node, the model may propose one. The goal is then only a draft with the
note `check-target`, and you activate it. If the request is not clear, you get a question back and no
goal is made.

## What happens in one review

```
you: plain words, or a goal that you write out
        |
      [intent] --> goal --> what is known about the network, and new readings
                                |
        +-----------------------+
        v
  [correlation] -> [skills] -> REASONER <-> [read-only tools]
                                  |
                                  v
                             [planning] -> [twin] -> [assurance] -> [governance] -> suggestion
                                                                                        |
        next review  <-  [learning]  <-  [evaluation] by later readings  <-  you, the guard or [execution]
```

Stages in brackets are optional. The rest is always there: goals, discovery of the network, readings,
the reasoner and the loop. The reasoner can be a model or a fixed rule.

## Ready-made files

Copy one of these and change it.

| File | Stages that are on | For |
|---|---|---|
| [`config/minimal.yaml`](config/minimal.yaml) | `intent`, `tools`, `reasoner` | ask in plain words and let the model read |
| [`experiments/reasoning.yaml`](experiments/reasoning.yaml) | `reasoner` | only the judgement of a model, with goals that you write out |
| [`experiments/assurance.yaml`](experiments/assurance.yaml) | `reasoner`, `assurance` | a second model checks the first one |
| [`experiments/manual.yaml`](experiments/manual.yaml) | `intent`, `tools`, `reasoner`, `planning`, `assurance`, `governance`, `evaluation` | rules and people, and no model at all |
| [`experiments/direct.yaml`](experiments/direct.yaml) | `intent`, `reasoner`, `planning`, `execution`, `evaluation` | the Orchestrator acts by itself, step after step |
| [`experiments/full.yaml`](experiments/full.yaml) | all but `execution` | everything together, and you carry it out |

The last five read a metric `gain`, so the controller must keep its readings, as in the quick start and
the [main README](../README.md#optional-observation-export). `manual.yaml`, `direct.yaml` and `full.yaml` name a DUMMY app and operation.
Put your own there.

[`config/defaults.yaml`](config/defaults.yaml) lists every setting with its default and a short
explanation. Your file needs only what differs from it.

## The stages

Turn a stage on with `enabled: true` and off with `false`. `mode` says who does the work: `llm` asks a
model, `deterministic` uses fixed rules, and `manual` waits for an operator.

| Stage | What it does | Modes | Needs |
|---|---|---|---|
| `intent` | makes a goal from plain words | `llm`, `deterministic`, `manual` | |
| `tools` | reads more through the controller's MCP tools | `llm`, `deterministic`, `manual` | reasoner, unless manual |
| `reasoner` | judges the evidence of a goal | `llm`, `deterministic` | |
| `planning` | suggests one of the operations that you list | `llm`, `deterministic`, `manual` | reasoner |
| `twin` | asks a separate simulation about a suggestion | `llm`, `deterministic`, `manual` | planning |
| `assurance` | gives an independent second opinion | `llm`, `deterministic`, `manual` | reasoner, and planning if manual |
| `governance` | applies your policies, or asks a person | `deterministic`, `manual` | planning |
| `execution` | carries out a suggestion, or hands it to the guard | `direct`, `guard` | planning, and evaluation if direct |
| `memory` | keeps earlier results and notes for later reviews | none | reasoner |
| `skills` | gives reviewed guides to the models | `llm`, `deterministic`, `manual` | reasoner |
| `correlation` | compares readings of related nodes | none | reasoner |
| `evaluation` | judges what came of a suggestion | `llm`, `deterministic`, `manual` | planning |
| `learning` | writes lessons from outcomes to the memory | none | evaluation, memory |

A stage that is off is not built, not loaded and not contacted. A stage without what it needs is
refused at the start with the name of the setting. "Off" never means "approved": a suggestion shows
which reviews it had.

A goal starts by itself only with `activation: automatic` and only if `planning`, `twin`, `assurance`,
`governance` and `execution` are off. In all other cases you activate it.

### Models

Every stage uses the model `default` unless it names another one. Stages with the same model share one
connection and one budget.

```yaml
models:
  default:
    endpoint: "https://models.example.com/v1/chat/completions"
    model: example-model
    api_key_env: MODEL_KEY
    timeout: 15
  small:
    endpoint: "http://model:8080/v1/chat/completions"
    model: small-model
    tool_calls: false       # this endpoint does not know tools
    timeout: 10
  reviewer:
    endpoint: "http://other:8080/v1/chat/completions"
    model: another-model
    timeout: 15
stages:
  intent: {model: small}
  assurance: {model: reviewer}
```

To reach only the HTTPS model above through an HTTP proxy, add `proxy_env: MODEL_PROXY`
under `models.default`. Supply `MODEL_PROXY` as an HTTP origin such as `http://proxy:8080`
without credentials, path or query. The proxy sees the destination. The service verifies the
model hostname and certificate using the runtime trust store before sending the key or data.
A missing or invalid proxy setting, denied CONNECT or TLS failure stops that route. It never
falls back to a direct connection or follows a redirect. The model timeout includes setup.

For Compose, add `environment: [MODEL_KEY, MODEL_PROXY]` to the `agentic_orchestrator`
service in a local Compose override. Supply both variables from the launching shell.
Use the same override for `--check` and startup. Keep values out of the YAML and logs.

Recreate the service after changing the proxy. Remove `proxy_env` to restore direct access.
Without that setting, even a process-wide HTTPS proxy variable has no effect on the model.
Controller REST and MCP requests always stay direct.

- **Budget:** `budgets` limits tokens, cost and reviews of one session. A model with a price needs a
  `cost_micros` above 0. If the budget is used up, no model is asked any more.
- **Time:** keep `review.timeout` longer than the timeout of the reasoner's model. The check tells you.
- **Failure:** the review ends without advice and is tried again. `reasoner.fallback: deterministic`
  lets a fixed rule answer instead.
- **Keys:** `keys.env` or a file named with `api_key_file`. The file with the settings never holds a key.

### Suggestions

A suggestion can only be one of the operations that you list, with values inside your limits.

```yaml
stages:
  planning:
    mode: deterministic
    operations:
      - app: Demo
        operation: tune_once
        purpose: Set the gain once
        limits: {gain: {low: 10, high: 60}}
        values: {gain: 50}                          # deterministic: these values
        when: [{metric: gain, below: 45}]           # deterministic: in this case
        expect: [{metric: gain, low: 45, high: 55}] # what should be measured afterwards
```

You can also hand one in with `suggest`, in any mode. It goes through the same reviews.

### Twins

A twin runs in its own container and is reached over a socket. `adapter: mock` knows only the reference
cases of its profile and is good for a first try. What a twin says is always marked as simulated and is
never evidence. `needed: true` stops every suggestion that it does not support. The
[DUMMY twin](SHADOW.md) shows the container and the shared socket directory.

### Let the Orchestrator act

```yaml
persistence: {outcomes: /outcomes, execution: /execution}
stages:
  execution:
    enabled: true
    mode: direct
    per_hour: 4
    stop_after_failures: 1
  evaluation: {enabled: true, window: 60}
```

The Orchestrator then calls the app's MCP tool itself, waits for the readings that follow, and uses the
result for its next suggestion. You do not report `applied`. A model still only suggests. Fixed code
decides whether to call.

**What it may do.** It calls only operations that you list under `planning.operations`, at the listed
nodes, with values inside `limits`. Every input needs a limit, or a fixed value in `values`. The
operation must be one that the app offers with `@agent_controlled`. `--check` prints all that may be
carried out.

**Direct commands.** With `commands: true` it also calls the listed commands of an app, such as `set_gain`
for `SET_GAIN`. List them under `planning.operations` like an operation, with a limit for every input. A
command goes through the same checks of the controller, but it passes by the logic that you wrote into
an `@agent_controlled` function. So look at these checks first: without a `@command_validator` for the
command any value passes, the policy blocks nothing by default, and the default arbitration lets
everything through. If a check refuses a command, it counts as a failure, and `executions` shows why.

**What comes first.** Your twin, assurance and governance stay optional. Those that are on must let the
suggestion through. A refusal counts here even with `refusal: mark`. What you hand in with `suggest` goes the same way. With `governance.mode: manual` you approve each one, and the Orchestrator then
carries it out. The app, the controller's validators, policies and arbitration check the call as always.

**When it stops.**

| `reason` | What happened | What to do |
|---|---|---|
| `failures` | an operation failed, was refused by the app or the controller, or no reading shows what came of it | look at `outcomes`, then `resume` |
| `unknown-answer` | nobody knows whether the call arrived. It is never sent again | look at the node, then `resume` |
| `stopped` | an operator said `{"action": "stop"}` | `resume` |
| `too-often` | the limit per hour is reached | nothing, it goes on later |
| `observation-running` | the last change at this node is still being observed | nothing |
| `goal-holds` | the measurable limits of the goal already hold | nothing |
| `still-holds` | the same was just done, it worked, and the values are still as expected | nothing |
| `not-admitted` | the assurance did not agree | look at the reason, or do it yourself |
| `not-an-operation`, `no-limit` | it is a direct command and `commands` is off, or an input has no limit | change the file or do it yourself |

`stop` works at once and also after a restart. It cannot call back what was already sent. An answer
that says "queued" is no success. Only later readings count.

**Before you use it on real equipment:** try it with DUMMY nodes. Use narrow limits and low counts. Make
`evaluation.window` longer than the node needs to show a change. Other apps can change the same value,
and nothing reserves a node for the Orchestrator. There is no automatic undo.

### Hand over to the guard

```yaml
stages:
  execution:
    enabled: true
    mode: guard
    socket: /run/actions/actions.sock
    actions: [{name: tune-3, operation: Demo_tune_once, node: 3}]
```

The Orchestrator writes a request for the action that the [guard's own file](GUARDED.md) calls `tune-3`,
with the resource `node:lab:3`. You find it in `--status` below the stage `execution`. Give it to the guard and
approve it there. The guard needs its own reviewer and calls the app at most once. Report it afterwards
with `applied`. Add `compose.assurance.yaml` and `compose.guarded.yaml` to the compose files. If
the guard is missing or stops, nothing is carried out. The Orchestrator never takes its place.

### Outcomes and lessons

After you carried out a suggestion, report it with `applied`. The Orchestrator reports its own. The service then reads the expected
metrics for `evaluation.window` seconds and says `success`, `partial`, `failure` or `unknown`. Your
report alone is no success. The cause stays "unconfirmed", and `doubts` names what else could explain
the values. The next review knows the outcome, and the fixed rule does not suggest again what failed
last time.

With `learning`, each outcome becomes a lesson in the memory. Nothing changes a rule, a model or a
setting by itself.

### When to look

```yaml
review:
  trigger: change                 # or period, or request
  changes: {gain: {low: 1, high: 5}}
  interval: 30
  timeout: 45
  achieved: stop
```

If every limit of a goal can be measured, for example `gain >= 45`, the goal ends once they have held in
`steady` reviews in a row. Other words are for the model only.

### Keep the state

```yaml
persistence:
  goals: /state
  context: /context
  journal: /journal
  memory: /memory
  outcomes: /outcomes
  execution: /execution       # only with execution.mode: direct
```

Compose has a volume for each of them. Without this block everything stays in memory and is gone after a
restart. A damaged file stops the start. It is never repaired or replaced silently.

## Requests of an operator

`--say` takes plain words. Everything else is one line of JSON after the token:

```sh
ask() { { token; cat; } | aic exec -T agentic_orchestrator python -I -S /agentic_orchestrator/goal_lifecycle/goal_client.py; }
echo '{"action": "list"}' | ask
```

```json
{"action": "activate", "goal": "goal-1", "revision": 1, "request_id": "r2"}
{"action": "suggest", "goal": "goal-1", "app": "Demo", "operation": "tune_once", "values": {"gain": 50}}
{"action": "approve", "candidate": "ID of the suggestion"}
{"action": "applied", "candidate": "ID of the suggestion"}
```

An action exists only while its stage is on. You see and change only your own goals and nodes.

| Action | What it does | Fields |
|---|---|---|
| `intent` | makes a goal from plain words | `text`, `request_id`, optional `resource` |
| `draft` | makes a goal that you write out, see [operator intake](README.md#optional-operator-intake) | |
| `propose` | the same with your own trace IDs | |
| `revise` | changes a goal | |
| `activate` | starts a goal | `goal`, `revision`, `request_id` |
| `cancel` | ends a goal | `goal`, `revision`, `request_id` |
| `revoke` | ends a goal that should not have existed | `goal`, `revision`, `request_id` |
| `show` | shows a goal | `goal` |
| `list` | lists your goals | |
| `review` | looks at a goal soon | `goal` |
| `context` | shows what is known about the network | optional `since`, `until` |
| `tools` | lists the read-only tools (`tools.mode: manual`) | |
| `tool` | uses one of them | `tool`, `arguments` |
| `suggest` | hands in a suggestion | `goal`, `app`, `operation`, `values`, optional `purpose`, `origin` |
| `suggestions` | lists the open ones and what stopped them | |
| `simulations` | lists the results of twins | |
| `simulate` | asks the twin (`twin.mode: manual`) | `candidate` |
| `compare` | says what its result means: `supports`, `contradicts` or `unknown` | `candidate`, `verdict` |
| `verdict` | your review of a suggestion (`assurance.mode: manual`) | `candidate`, `verdict` |
| `approve` | agrees to a suggestion (`governance.mode: manual`). Only the execution stage would then carry it out | `candidate` |
| `reject` | refuses it | `candidate` |
| `applied` | reports that you carried it out | `candidate`, optional `at`, `receipt` |
| `outcomes` | lists what came of them | |
| `evaluate` | your own judgement, kept beside the readings | `candidate`, `outcome`, optional `text` |
| `stop` | ends an observation without a result. With `execution.mode: direct` and without a `candidate` it stops the Orchestrator from acting | `candidate` |
| `resume` | lets it act again (`execution.mode: direct`) | |
| `executions` | lists what it carried out and why it is stopped (`execution.mode: direct`) | |
| `proposals` | lists what a learning strategy proposes | |
| `rule` | notes your decision. You make the change yourself in the file | `id`, `ruling`: `accept` or `reject` |
| `note` | adds something you know about a node | `goal`, `text`, optional `seconds` |
| `notes` | lists the notes and lessons | |
| `forget` | removes one | `id` |
| `skills` | lists the guides and where they fit | |
| `use` | chooses guides for a goal (`skills.mode: manual`) | `goal`, `skills` |

## If something is wrong

| You see | Do this |
|---|---|
| `Invalid configuration: stages.twin.enabled: needs stages.planning` | the text names the setting. Change it and run `--check` again |
| `expected a regular file that others cannot write to` | `chmod 644 experiment.yaml` |
| `the secret cannot be read` | the variable is missing in `keys.env`, or the container's user cannot read the file |
| `AGENTIC_CONFIG replaces AGENTIC_...` | use the file or the earlier settings, not both |
| `"ready": false` | the controller cannot be reached. Check `origin` and the name of the network |
| `planning` says `not-offered` | the app does not run or does not offer the operation. Its `node_id` must list its nodes, and `controllers.nodes` must have all of them |
| suggestions are withheld with `not-reviewed` | a policy needs a review of a stage that is off or had no answer |
| the controller ends right after the start | a node was not registered yet. Start it again |

## Upgrade and go back

- **No change needed:** the service stays off unless you start it. The environment settings and JSON
  files of earlier versions work as before, and so do your nodes, apps and stored goals.
- **Move to one file:** write the YAML, remove the `AGENTIC_...` variables that it replaces, and start
  with `compose.experiment.yaml`. The service refuses a mix of both. The guarded examples stay with
  their own files.
- **Turn it off:** `enabled: false` in the file, or `AGENTIC_ORCHESTRATOR_ENABLED=false` in your shell.
  The shell wins.
- **Go back:** stop the service and rebuild from the earlier revision. Earlier versions can read
  the goals. They ignore the volumes for memory and outcomes.

## Extend it

Trusted code can add a memory store, a twin adapter, a source of skills or a learning strategy with
`Extensions` in [`runtime/extensions.py`](runtime/extensions.py). A file can name such an addition but
never brings code itself. For this you build your own small start script and image.

Planner cooperation, commitments, workflows and the skill catalogue stay local libraries and are no
stages. See the [README](README.md).
