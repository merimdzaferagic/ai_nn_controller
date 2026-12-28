# The complete shadow example

This runs every optional part of the Agentic Orchestrator together, with DUMMY data. It
reads, reviews and records. It never sends a command, and no part of it can. Everything
here is off by default, and the controller, nodes and apps are not changed.

```mermaid
flowchart LR
  operator([Operator]) -- "draft, then activate" --> goals[Goal book]
  subgraph controller [Controller, optional]
    export["GET /observations"]
  end
  fixture[Constant fixture] -- readings --> evidence
  export -- readings --> evidence
  subgraph service [Agentic Orchestrator]
    goals --> planner
    evidence[Qualified evidence] --> planner[Triggers and planner]
    planner --> reasoner["Reasoner: fixed rules<br/>or a language model"]
    reasoner --> result[Checked result]
    result --> desk[Decision record]
    desk --> journal[(Outcome journal)]
  end
  result <-- "numbers" --> twin[["DUMMY twin<br/>own container"]]
  desk <-- "digests and facts" --> assurance[["Shadow assurance<br/>own container and rules"]]
  feedback([Trusted feedback code]) -- "fresh reading" --> journal
  result --> inspection[Local inspection and log]
```

There is no arrow back to the controller. The verdict of the assurance is one of `admit`,
`deny` and `abstain`, always with `"authorized": false`.

## Run it

You need Docker Compose and Python 3.11 or later. Run these commands in the repository
root. The example needs no controller, network, key or model.

1. Write the configuration to a new directory:

   ```sh
   python agentic_orchestrator/shadow_example/prepare.py ./shadow
   ```

2. Start the service, twin and reviewer. None of them has a network or an open port:

   ```sh
   export AGENTIC_ORCHESTRATOR_ENABLED=true
   export AGENTIC_SHADOW_CONFIG="$PWD/shadow/config" AGENTIC_ASSURANCE_RULES="$PWD/shadow/rules"
   export COMPOSE_FILE=agentic_orchestrator/compose.yaml:agentic_orchestrator/compose.twin.yaml:agentic_orchestrator/compose.assurance.yaml:agentic_orchestrator/compose.journal.yaml:agentic_orchestrator/compose.shadow.yaml
   docker compose -p aic-shadow up --build -d
   ```

3. Draft a goal as the operator alice, then activate it:

   ```sh
   goal() { cat shadow/alice.token - | docker compose -p aic-shadow exec -T agentic_orchestrator \
     python -I -S /agentic_orchestrator/goal_lifecycle/goal_client.py; }
   goal <<'JSON'
   {"action": "draft", "goal": "goal-1", "request_id": "r1", "environment": "lab",
    "resource": "node:3", "text": "Keep the gain steady", "constraints": [],
    "priority": 10, "budget": 50, "freshness_seconds": 60,
    "expires_at": "2099-01-01T00:00:00+00:00"}
   JSON
   goal <<'JSON'
   {"action": "activate", "goal": "goal-1", "request_id": "r2", "revision": 1}
   JSON
   ```

4. After a few seconds, look at the results:

   ```sh
   docker compose -p aic-shadow logs agentic_orchestrator
   docker compose -p aic-shadow exec -T agentic_orchestrator python -c '
   import socket
   link = socket.socket(socket.AF_UNIX)
   link.connect("\0agentic_orchestrator.inspection.1")
   print(link.makefile().read())'
   ```

5. Let trusted code add a fresh reading to the journal:

   ```sh
   docker compose -p aic-shadow exec -T agentic_orchestrator python -I -S - \
     < agentic_orchestrator/shadow_example/feedback.py
   ```

6. Stop everything. `-v` also deletes the goals and the journal:

   ```sh
   docker compose -p aic-shadow down -v
   ```

## Follow one review

Each result in the inspection's `reviews` and its `"audit": "review"` log line carry the
same IDs. The log leaves out what the twin and the reasoner said.

| Step | Where to see it |
| --- | --- |
| Goal and revision | `goal`, `revision`, and the intake's own log lines |
| Evidence | `evidence`: the observation IDs |
| Reasoning | `advice.cited`: the IDs that it relied on |
| Twin | `notes[].details.evidence`, with `simulated: true` and the limitations |
| Assurance | `decision.candidate`: goal, revision and evidence with their digests |
| Journal | `run`, which is the candidate's `id` |
| Outcome | the reading that `feedback.py` added to that run |

## Read from a controller

The controller must have `AIC_OBSERVATIONS_PER_NODE` set and run the example app
`NetworkApp1` with the example node 3. Give its address to `prepare.py`:

```sh
python agentic_orchestrator/shadow_example/prepare.py ./shadow http://aic_server:8000
```

Then add a compose file of your own that joins only the service to the controller's network,
here `aic_network` of the project `aic`:

```yaml
services:
  agentic_orchestrator:
    network_mode: !reset null
    networks: [controller]
networks:
  controller:
    name: aic_aic_network
    external: true
```

The service sends the controller only `GET /observations`. The twin and the reviewer stay
without a network.

## Turn parts off

Each part is separate. Remove its field from `coordinator.json` and leave out its compose
file, then restart:

| Part | Field | Without it |
| --- | --- | --- |
| Reasoner | `reasoning` | A fixed rule answers. |
| Twin | `twins` | Results have no `notes`. |
| Assurance | `assurance` | Results have no `decision`. |
| Journal | `journal` | Results have no `run`, and nothing is stored about them. |
| Loop | `AGENTIC_COORDINATOR` | Goals can be set, but nothing is read or reviewed. |

If a part fails, the others go on. A lost twin gives a note with a reason, and a lost
reviewer gives `abstain`. Without evidence the result is `observe`, which asks for a
reading.

To use a language model instead of the fixed rules, see
[Optional language model](README.md#optional-language-model). Skills need trusted Python
code, see [Skills](README.md#skills).
