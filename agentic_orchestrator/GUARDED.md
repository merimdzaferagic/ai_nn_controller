# Running one approved action

This optional part runs an action that the Orchestrator recommended and an operator approved.
Each action runs at most once, through a normal control app. A later reading decides whether it
worked. It is off by default, and it changes nothing in the controller, nodes or other apps.

The example uses DUMMY nodes. The same code works with any node adapter, see
[Your own equipment](#your-own-equipment). It has been tested with dummy nodes only.

```mermaid
flowchart LR
  subgraph service [Agentic Orchestrator]
    review[Admitted review] --> request[Action request]
  end
  request -- "read" --> operator([Operator])
  operator -- "approve, then run<br/>with an own token" --> guard
  subgraph own [Guard, own container]
    guard[Checks] --> ledger[(Ledger)]
  end
  guard -- "still valid?" --> service
  guard -- "objection?" --> assurance[["Independent reviewer"]]
  guard -- "one operation, once" --> app
  subgraph controller [Controller]
    app[App checks again] -- "its own command" --> path[Validator, policy, arbitration]
    export["GET /observations"]
  end
  path --> node[Node adapter]
  node -- readings --> export
  export -- "later reading" --> guard
```

## Who may do what

| Part | May | May not |
| --- | --- | --- |
| Orchestrator, model, skill, twin | recommend | approve or send |
| Independent reviewer | object | approve or send |
| Operator with an approval token | approve one exact request, run, cancel, stop | change the request |
| Guard | call one listed operation once | build a command, retry or undo |
| App | queue its own command | accept an unknown value, or an action twice |

No setting starts an action. Each one needs a configured app, a fresh admission by the reviewer
and its own approval. Tokens of the goal intake do not work here.

## Run the example

You need Docker Compose and Python 3.11 or later. Run these commands in the repository root. The
root compose file publishes the ports of Redis, the register and the broker on your computer.

1. Start the example app with its two DUMMY nodes. Node 92 acknowledges commands, node 93 does
   not:

   ```sh
   docker compose -p aic-dummy -f docker-compose.yml \
     -f control_applications/guarded_action_example/docker-compose.yml up --build -d guarded_action_app
   ```

2. Write the configuration to a new directory:

   ```sh
   python agentic_orchestrator/guarded/prepare.py ./guarded
   ```

3. Join only the service and the guard to the controller's network, with a file of your own:

   ```sh
   cat > guarded/network.yaml <<'YAML'
   services:
     agentic_orchestrator:
       network_mode: !reset null
       networks: [controller]
     action_guard:
       network_mode: !reset null
       networks: [controller]
   networks:
     controller:
       name: aic-dummy_aic_network
       external: true
   YAML
   ```

4. Create an empty ledger once, then start the service, reviewer and guard:

   ```sh
   export AGENTIC_ORCHESTRATOR_ENABLED=true
   export AGENTIC_SHADOW_CONFIG="$PWD/guarded/config" AGENTIC_ASSURANCE_RULES="$PWD/guarded/rules"
   export AGENTIC_GUARD_CONFIG="$PWD/guarded/guard"
   A=agentic_orchestrator/compose
   export COMPOSE_FILE=$A.yaml:$A.assurance.yaml:$A.journal.yaml:$A.shadow.yaml:$A.guarded.yaml:$PWD/guarded/network.yaml
   docker compose -p aic-guarded build
   docker compose -p aic-guarded run --rm action_guard init /ledger
   docker compose -p aic-guarded up -d
   start_app='import http.client; c = http.client.HTTPConnection("guarded_action_app", 8002)
   c.request("PUT", "/apps/GuardedActionDemo/state", "{\"state\": \"running\"}", {"Content-Type": "application/json"})
   print(c.getresponse().read().decode())'
   docker compose -p aic-guarded exec -T action_guard python -c "$start_app"
   ```

   The last command starts the app through the controller's API. An app is stopped until then.

5. Draft and activate a goal as the operator alice:

   ```sh
   goal() { cat guarded/alice.token - | docker compose -p aic-guarded exec -T agentic_orchestrator \
     python -I -S /agentic_orchestrator/goal_lifecycle/goal_client.py; }
   goal <<'JSON'
   {"action": "draft", "goal": "goal-1", "request_id": "r1", "environment": "lab",
    "resource": "node:92", "text": "Raise the level to 5", "constraints": [],
    "priority": 10, "budget": 50, "freshness_seconds": 60,
    "expires_at": "2099-01-01T00:00:00+00:00"}
   JSON
   goal <<'JSON'
   {"action": "activate", "goal": "goal-1", "request_id": "r2", "revision": 1}
   JSON
   ```

6. After a few seconds, save the newest action request and read it:

   ```sh
   docker compose -p aic-guarded exec -T agentic_orchestrator python -c '
   import json, socket
   link = socket.socket(socket.AF_UNIX)
   link.connect("\0agentic_orchestrator.inspection.1")
   results = json.load(link.makefile())["reviews"]["results"]
   print(json.dumps([r["action"] for r in results if r.get("action")][-1], indent=2))' > guarded/request.json
   cat guarded/request.json
   ```

7. As bob, resolve the action and inspect the target alongside the request.

   ```sh
   guard() { cat guarded/bob.token - | docker compose -p aic-guarded exec -T action_guard \
     python -I -S /client.py; }
   python -c 'import json
   print(json.dumps({"action":"resolve","name":json.load(open("guarded/request.json"))["action"]}))' \
     | guard > guarded/target.json
   cat guarded/target.json
   ```

   Check the environment, controller, app, operation, node, resource, limits and readback fields.
   Only if they match your intent, approve the saved pair for two minutes and run it.

   ```sh
   python -c 'import json, time; print(json.dumps({"action": "approve",
     "target": json.load(open("guarded/target.json"))["target"],
     "request": json.load(open("guarded/request.json")), "expires_at": time.time() + 120}))' | guard
   ID=$(python -c 'import json; print(json.load(open("guarded/request.json"))["id"])')
   echo "{\"action\": \"run\", \"id\": \"$ID\"}" | guard
   sleep 5
   echo "{\"action\": \"show\", \"id\": \"$ID\"}" | guard | tee guarded/result.json
   ```

   `outcome` is `satisfied`, and `readings` has the level that the node reported afterwards.

8. Give the receipt and a fresh reading to the outcome journal:

   ```sh
   docker compose -p aic-guarded exec -T agentic_orchestrator python -I -S - "$(cat guarded/result.json)" \
     < agentic_orchestrator/guarded/record.py
   docker compose -p aic-guarded exec -T agentic_orchestrator python -I -S - \
     < agentic_orchestrator/shadow_example/feedback.py
   ```

9. Stop everything. `-v` also deletes the goals, the journal and the ledger:

   ```sh
   docker compose -p aic-guarded down -v
   unset COMPOSE_FILE
   docker compose -p aic-dummy -f docker-compose.yml \
     -f control_applications/guarded_action_example/docker-compose.yml down -v
   ```

## Requests to the guard

`client.py` reads the approval token on the first line and one JSON request after it.

| Request | Effect |
| --- | --- |
| `{"action": "resolve", "name": NAME}` | Shows this approver the current target of an allowed action. Grants no approval. |
| `{"action": "approve", "request": {...}, "target": {...}, "expires_at": T}` | Approves this exact request and resolved target until `T`, or until it expires itself. |
| `{"action": "run", "id": ID}` | Checks everything again and sends it once. |
| `{"action": "show", "id": ID}` | Shows the state, receipt, readings and outcome. |
| `{"action": "cancel", "id": ID}` | Ends an approval that was not sent, also while `run` is checking it. |
| `{"action": "stop"}` | Ends open approvals across restarts. A call past its final stop check can still arrive. |
| `{"action": "resume"}` | Allows new approvals after a stop. |
| `{"action": "list"}` | Lists the actions and says whether the guard is stopped. |

Approval requires the exact `guard-target/1` returned by `resolve`. The guard rechecks it
before dispatch, including after restart. An older client without a target cannot approve.
On upgrade the guard cancels pending entries without a binding and keeps their IDs for replay
protection. Keep the upgraded ledger with the upgraded guard. Do not roll back to a stale copy.
A controller address identifies the configured endpoint only. Secure its network and DNS separately.

Any approver may stop and resume. `unavailable` means that the ledger could not be written. A `stop`
or `cancel` then holds only until the guard restarts, so repeat it until the reply says `"ok": true`. A refused `run` leaves the approval open until it expires, so
you can fix the cause and try again. Nothing was sent. The reasons are:

| Reason | Meaning |
| --- | --- |
| `unconfirmed` | The Orchestrator does not confirm the request. The goal was changed or withdrawn, a reading is missing, the request expired, or the service was restarted or lost. |
| `deny`, `abstain`, `no-verdict` | The reviewer objects, cannot judge, or does not answer. |
| `no-reading`, `already-met` | There is no fresh reading, or it is already as expected. Then no reading could show an effect. |
| `old-evidence` | The evidence expired during the checks. |
| `not-an-operation` | The configured operation is not one that checks actions, or a command has taken its name. |
| `environment`, `unknown-action`, `parameters`, `expectation` | The guard's configuration changed after the approval. |
| `target-changed` | The approved mapping no longer matches. Check the configuration before reviewing a new request. |
| `approver` | The person who approved it may no longer approve this action. |
| `busy` | Another action is being checked or has no outcome yet. |
| `clock` | The clock is behind a time that the guard has already seen. See [below](#what-the-results-mean). |

## What the results mean

- `delivery` is `queued` when the app accepted the action, `refused` when it did not, and
  `unknown` when no clear reply arrived.
- `receipt` is what the controller says about the command. An acknowledgement never counts as
  success. A node without acknowledgements only gets `sent`.
- `outcome` comes from readings that were taken after the action was sent. `satisfied` means that all
  were as expected, `partial` only some, and `failed` none. `not-sent` means that the app refused it,
  or that somebody stopped the guard just before the call.
- `unknown` means that nobody can say: there was no recent reading at the end of the `window`, the
  controller or the guard stopped before that, or `delivery` is `unknown` and no effect was seen. The
  effect can still come. Set `window` to several times the interval between the node's messages.

An action is written to the ledger as submitted before the app is called. So a lost reply, a crash
or a restart can leave it unknown, but it is never sent twice. There is no retry and no undo. Look
at the equipment, then approve a new request if you need one. If the ledger is missing or damaged,
the guard does not start. Create a new one only when you know what the old one contained.

If the host's clock jumps ahead, open approvals expire. After you correct the clock, the guard answers
`clock` to `approve` and `run` until real time has caught up, also after a restart. `stop` still works.
If you cannot wait, start with a new ledger. It does not know the earlier actions, so first check
that every earlier request has expired and that no action is still open.

## Your own equipment

The guard knows only apps and readings, so your node adapter needs no change.

1. Copy `control_applications/guarded_action_example/`. Set your nodes, safe limits and command in
   `aic_app.py` and `commands.py`. Keep `one_shot.py`. It refuses unknown values, expired actions
   and repeated IDs inside the app's loop. The operation needs a name that no command has: the
   controller makes a tool `set_level` for a command `SET_LEVEL`, and it would replace yours.
2. Set `AIC_OBSERVATIONS_PER_NODE` for the controller. The node must send its measurements with
   the time, as `NodeRunner` does.
3. List the operation in `guard.json` under `actions`, with its limits and the readings that show
   its effect. Offer it under `actions` in `coordinator.json`.
4. Name the environment `physical` in all files. An approval for a synthetic environment is not
   valid there.
5. Try it on one device first, with a person present and a known way to restore it.

### Before you connect real equipment

**The controller's API has no login.** Whoever can reach it can send commands without the guard
and without any approval. Put the API on a restricted network that only trusted computers and
people can reach, and do not publish its port. The guard protects only its own path.

Also note these limits:

- Another app can change the same value. By default the controller accepts the last command. The
  guard does not reserve a node.
- The reviewer judges the goal and its evidence. It does not see the action or its values. Those are
  checked against the limits in `guard.json`, and by the person who approves them.
- The goal is confirmed last, right before the action is sent. A withdrawal in the few seconds after
  that comes too late.
- An action runs at most once, not exactly once. It can stay unknown.
- The guard trusts its host, its configuration and everybody who holds an approval token.
- Readings are compared by the clocks of the node and the guard. Keep them synchronized.
- A reading in the expected range does not prove that this action caused it.

## Turn it off

Leave out `compose.guarded.yaml` and remove `actions` from `coordinator.json`. The rest works as
before. To keep the history, do not delete the volume `guard_ledger`.
