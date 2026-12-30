# The complete context example

This runs the [review loop](README.md#optional-review-loop) with the
[network context](CONTEXT.md) and DUMMY data. It finds out what two controllers offer, asks a
skill and a local model, compares the model's plan with a reviewed action, has an independent
reviewer judge the facts and keeps what came of it. **It sends no command.** Everything here is
off by default, and no stock app, node or controller changes.

```mermaid
flowchart LR
  subgraph apps [Two example controllers]
    flow["FlowDemo<br/>nodes 94, 95"]
    heat["HeatDemo<br/>node 96"]
  end
  operator([Operator]) -- goal --> loop
  subgraph service [Agentic Orchestrator]
    context[Network context] --> view[Small view of one node]
    loop[Review loop] -- review --> view
    view --> check[Checked answer]
    check -- "more readings or a skill" --> view
    check -- plan --> compare[Comparison with reviewed actions]
    loop --> compare
  end
  flow -- "GET only" --> context
  heat -- "GET only" --> context
  view <-- "view without names" --> model[["DUMMY model<br/>own network"]]
  loop <-- "digests and facts" --> reviewer[["Shadow assurance<br/>own container and rules"]]
  compare --> kept[(Journal and feedback)]
  compare --> person([A person reads it])
  kept -- history --> view
```

The model is a fixed rule behind the interface of a language model. It has never been tried with a
real one.

## Run it

You need Docker Compose 2.24 or later and Python 3.11 or later. Run these commands in the repository
root. The root compose file publishes the ports of Redis, the register and the broker on your computer.

1. Start the first app and the three DUMMY nodes. The second app comes later:

   ```sh
   export APPS="-p aic-context-apps -f docker-compose.yml -f control_applications/context_example/docker-compose.yml"
   docker compose $APPS up --build -d flow_app
   ```

2. Write the configuration to a new directory:

   ```sh
   python agentic_orchestrator/context_example/prepare.py ./context-example
   ```

3. Start the service, the reviewer and the model. Then start the app through the controller's own API,
   because an app is stopped until someone does:

   ```sh
   export AGENTIC_ORCHESTRATOR_ENABLED=true AGENTIC_CONTROLLER_NETWORK=aic-context-apps_aic_network
   export AGENTIC_CONTEXT_CONFIG="$PWD/context-example/config" AGENTIC_ASSURANCE_RULES="$PWD/context-example/rules"
   export AGENTIC_NETWORK_CONTEXT=/config/context.json AGENTIC_CONTEXT_REVIEWS=/config/reviews.json
   A=agentic_orchestrator/compose
   export COMPOSE_FILE=$A.yaml:$A.assurance.yaml:$A.journal.yaml:$A.context.yaml
   docker compose -p aic-context up --build -d
   start_app() { docker compose -p aic-context exec -T agentic_orchestrator python -c "
   import http.client
   c = http.client.HTTPConnection('$1', $2)
   c.request('PUT', '/apps/$3/state', '{\"state\": \"running\"}', {'Content-Type': 'application/json'})
   print(c.getresponse().read().decode())"; }
   start_app flow_app 8003 FlowDemo
   ```

4. Draft and activate a goal as the operator alice. A goal names the reference of its node:

   ```sh
   goal() { cat context-example/alice.token - | docker compose -p aic-context exec -T agentic_orchestrator \
     python -I -S /agentic_orchestrator/goal_lifecycle/goal_client.py; }
   set_goal() { goal <<JSON
   {"action": "draft", "goal": "$1", "request_id": "$1-a", "environment": "lab",
    "resource": "$2", "text": "Keep it steady", "constraints": [],
    "priority": 10, "budget": 50, "freshness_seconds": 60,
    "expires_at": "2099-01-01T00:00:00+00:00"}
   JSON
   goal <<JSON
   {"action": "activate", "goal": "$1", "request_id": "$1-b", "revision": 1}
   JSON
   }
   set_goal goal-1 node:flow:94
   ```

5. After a few seconds, look at the results:

   ```sh
   look() { docker compose -p aic-context exec -T agentic_orchestrator python -c '
   import json, socket
   link = socket.socket(socket.AF_UNIX)
   link.connect("\0agentic_orchestrator.inspection.1")
   print(json.dumps(json.load(link.makefile()), indent=1))'; }
   look
   ```

6. Let trusted code add a fresh reading, and see what came of it. Nothing was sent, so the gain has not
   moved and the outcome is `failed`:

   ```sh
   docker compose -p aic-context exec -T agentic_orchestrator \
     python -I -S /agentic_orchestrator/context_example/report.py
   ```

7. Start the second app, which comes from another area. The files already allow it, and the running service
   finds it on its own:

   ```sh
   docker compose $APPS up --build -d heat_app
   sleep 40
   start_app heat_app 8004 HeatDemo
   set_goal goal-2 node:heat:96
   ```

8. Replace the first app by an edition with another limit. A recommendation for the old version no longer
   stands. A new one is only `advisory`, because nobody has reviewed this version. Only one active goal
   for a node is reviewed at a time, so cancel the first one. Its revision is 2 since it was activated:

   ```sh
   DUMMY_EDITION=2 docker compose $APPS up -d flow_app
   sleep 40
   start_app flow_app 8003 FlowDemo
   goal <<'JSON'
   {"action": "cancel", "goal": "goal-1", "request_id": "goal-1-c", "revision": 2}
   JSON
   set_goal goal-3 node:flow:94
   ```

9. Stop everything. `-v` also deletes the goals, the journal and the feedback:

   ```sh
   docker compose -p aic-context down -v
   unset COMPOSE_FILE
   docker compose $APPS down -v
   ```

## Follow one review

Each entry in `reviews.results` of the inspection has these parts:

| Part | Where to see it |
| --- | --- |
| Questions to the model, and what became of its requests | `context.rounds` |
| Its last answer, with the records that it relied on | `context.answer` |
| What the plan amounts to | `context.recommendations[].recommendation`: `linked`, `advisory` or `abstained` |
| The verdict on the facts, without the model's words | `decision` |
| The configured request that the plan agrees with, or why there is none | `context.recommendations[].request`, `reason` |
| The run in the journal, and whether the turn was linked to it | `run`, `context.noted` |

`reviews.context` shows the state of this part. `unbound` says which metrics cannot be read and why, and
`open` lists the linked recommendations with the reason if one no longer stands.

A person reads the result. In this example nobody can carry out the request, because `actions` has no
socket. To let an operator approve and send one, you need the separate [guard](GUARDED.md).

## What is not known

* **Nothing is guessed.** The files do not say how node 96 is connected, so its view has no relation
  and its correlation is `unknown`. An app without a description is listed without a unit or meaning.
* **One controller is away.** The context is `partial`. With `"partial": true` reviews go on, and the view
  names the gaps. Without it there is no advice until everything has answered.
* **No context at all.** The review ends as `failed` with `context.reason` `no-context`. The loop tries
  again later. It never falls back to an answer without the context.
* **Unknown versions.** A changed operation keeps no reviewed meaning until you approve its new digest in
  the profile and in `actions`.

## Privacy

* The model gets short IDs instead of names, no address, no goal text (`goal_text` is false) and only the
  areas in `views.external.domains`. It does get the ID of the goal, the readings and their units.
* The log has IDs, states and reasons, but no values, names of apps or words of the model. The inspection is
  local and shows all of it, so limit who can enter the container.
* `/journal` and `/context-feedback` keep IDs, versions and outcomes, not the model's words. The journal also
  keeps the readings that were added. `docker compose down -v` deletes both.
* The skill and the model of this example run locally. If you configure a hosted model, its operator sees every
  view. See [Optional language model](README.md#optional-language-model).

## Limits

| Limit | Here | Setting |
| --- | --- | --- |
| Time for one answer | 15 s, below the loop's `timeout` of 20 s | `limits.seconds` |
| Questions and requests in one review | 3 and 4 | `limits.rounds`, `limits.requests` |
| Tokens and cost of the session | see `reviews.json` | `reasoning.budget` |
| Size of a view | 8192 bytes | `views` |
| Open recommendations | 32 | fixed |
| Kept episodes | 256 for 7 days | `feedback` |
| Memory and processes | 256 MB, 64 | `compose.context.yaml` |

The budget lasts until a restart. A change of the network does not renew it. When it is used up, the
fallback rule answers.

## If something does not work

| What you see | Reason and remedy |
| --- | --- |
| The service stops with exit code 2 | The message names the setting or the kind of file. A file must be readable by user 10001 and not writable by its group or others. |
| A goal has no result, or `counts` shows `stale` | Another active goal for the same node comes first. Cancel it. |
| `context.state` is `unavailable` | No controller answers. Check the network name and the origins in `context.json`. |
| The gap `no-instance` | Set `AIC_OBSERVATIONS_PER_NODE` on the controller. |
| `reviews.context.state` is `waiting` | No rule fits what is advertised. Look at `unbound`. |
| `reviews.context.state` is `failed` | The context names a controller that the loop does not read. |
| `context.reason` is `no-evidence` | There is no fresh sample. The node may be down. |
| `context.reason` is `stale` or `context-changed` | Something changed during the answer. It is asked again. With a `tolerant` trigger, a newer sample with about the same value does not end a turn. |
| `answer.tried` names the model with a reason | The model did not answer or its answer was refused, so the fallback did. |
| The verdict is `abstain` with `evidence` | The loop read a newer sample during the answer, and the reviewer judges only current ones. The next review can succeed. Use a longer `poll` in the loop's `limits` for a slow model. |
| A recommendation is `advisory` with `not-running` | Start the app, as in step 3. |
| The skill gives `not-approved` | An approval lasts an hour at most. Restart the example. |

## Upgrade, switch off and go back

* **Upgrade.** Build the new image. Without `AGENTIC_CONTEXT_REVIEWS` the loop, its log and its results are the
  same as before. No stored file changes its format.
  * The example has images of its own that contain its code, so no source file is mounted and the modes of your
    checkout do not matter. After a change to the code, create the containers again with `--build`, as in step 3.
    A file of your own that mounts code at the old places still works.
  * `AGENTIC_ORCHESTRATOR_ENABLED` must be `true` or `false`, as for the service itself. Before, the example took
    any other value for `false`. Now it stops with exit code 2.
  * The dummy model now ends by itself with exit code 0 when its container stops. An answer in progress gets
    two seconds.
* **Switch off.** Choose another `adviser` in `coordinator.json`, for example `deterministic`, and unset
  `AGENTIC_CONTEXT_REVIEWS`. If you also unset `AGENTIC_NETWORK_CONTEXT`, no controller is
  asked what it offers. Then create the container again:

  ```sh
  sed -i 's/"adviser": "context"/"adviser": "deterministic"/' context-example/config/coordinator.json
  unset AGENTIC_CONTEXT_REVIEWS AGENTIC_NETWORK_CONTEXT
  docker compose -p aic-context up -d agentic_orchestrator
  ```

* **Go back.** Do the same first, then start the earlier image. Goals and journal still work. It does not
  read `/context-feedback`, so you can keep or delete that volume.
