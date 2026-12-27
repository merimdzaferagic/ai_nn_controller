# Bilateral command acknowledgments

## Controller-wide impact statement

This change adds an optional command-result path across the controller, register,
broker, and controlled-entity components.  Existing applications and nodes remain
fire-and-forget by default: a command requests an acknowledgment only when both the
application opts in and the targeted node advertises `command_acknowledgments = True`
at registration.  An application opts in by setting `command_acknowledgments = True`
or by defining its own `on_command_result(cls, result)` classmethod.  Consequently,
mixed-version deployments continue to send the existing command envelope without
waiting, retrying, or changing command handling.

The feature adds broker ports 5564 (node PUSH to broker PULL) and 5565 (broker PUB to
controller SUB), registration capability metadata, bounded in-memory command receipts,
REST/MCP receipt queries, and a control-loop callback for terminal results.  A node
returns an ACK only after its handler reports success; a false return or exception is a
terminal NACK.  Pending tracked receipts become `timed_out` after five seconds by
default; no automatic retry is performed.  The controller drops malformed, mismatched,
or unknown results and reports them diagnostically.  Nodes reserve each idempotency key
before execution and cache completed outcomes, so a duplicate tracked command is not
applied again and instead republishes the cached result.

The result channel (5564/5565) is unauthenticated, like the existing command and
measurement ports: any process that can reach port 5564 can publish a result for a
known correlation ID.  Keep these ports on a trusted network.

Acceptance requires unit coverage for envelope compatibility, bilateral negotiation,
outcome handling, duplicate replay, receipt transitions and timeout, plus a Docker run
that observes a real command receipt.  External validation remains required against
each production node distribution that claims the capability.

## Protocol

Commands retain the existing envelope and gain the optional top-level field
`ack_requested`, defaulting to `false`.  A tracked command carries a generated
correlation ID and idempotency key.  The node publishes this result envelope on its
normal node topic:

```json
{
  "schema": "v1",
  "message_type": "command_result",
  "source": "91",
  "target": "aic_controller",
  "correlation_id": "<receipt-id>",
  "lineage_id": "",
  "idempotency_key": "<receipt-id>",
  "payload": {"status": "acknowledged", "reason": null, "details": {"applied_value": 7}}
}
```

`status` is either `acknowledged` or `nacked`.  Controller receipt states are
`pending`, `acknowledged`, `nacked`, `timed_out`, and `sent` (the immediate terminal
state for fire-and-forget delivery).  Receipt IDs are correlation IDs.

## Application and agent API

`add_command()` returns the ID that the command's receipt, wire correlation ID and
`CommandResult.command_id` will use. Queue entries remain `(name, payload)` tuples, and
entries appended to `send_commands` directly receive an ID at dispatch. A command that is
refused before dispatch has no receipt.

Results are asynchronous.  The generated control REST endpoint and MCP control tools
return immediately with `status` (`pending` for a tracked command, `sent` otherwise)
and the full `receipt`.  Callers obtain the final state with:

- `GET /apps/{AppName}/commands/{receipt_id}` and
  `GET /apps/{AppName}/commands?status=...&limit=...`;
- MCP tools `{AppName}_get_command_result` and `{AppName}_list_command_results`
  (generated for apps that declare control functions).

An opted-in application additionally receives each terminal tracked result through
`on_command_result(result)` on its own control-loop thread, never from the ZMQ listener
thread.  `result` is a `CommandResult(command_id, node_id, command_name, status, reason,
details)` whose `command_id` equals the receipt ID; `result["field"]` reads any field of
the underlying receipt (for example `result["delivery_mode"]`).  Callback delivery waits
for the next running app cycle; pausing defers callbacks without suspending the timeout
clock.  Stopping an app discards its queued callbacks, and results that complete while it
is stopped are not queued for its next run.  Their receipts remain queryable.  A callback
that raises is a fatal app error and stops the app.

## Lifecycle and limits

The receipt store holds at most 1,000 entries by default and retains terminal receipts
for one hour.  It first removes expired terminal receipts, then the oldest terminal
receipt.  If every retained receipt is pending, a new command is rejected clearly
rather than silently losing state.  These defaults are configurable with
`AIC_MAX_COMMAND_RECEIPTS`, `AIC_COMMAND_RECEIPT_TTL_SECONDS`, and
`AIC_COMMAND_ACK_TIMEOUT_SECONDS`.  An application can override the timeout for its own
commands with a positive `command_ack_timeout_seconds` class attribute.  A background
thread expires pending receipts approximately every 250 ms, independently of app state.

The node accepts a legacy boolean return from `handle_command`, or a
`CommandOutcome(success, reason, details)`.  `None` is treated as a NACK.  Exceptions
are logged on the node and represented as a terminal NACK without exposing a traceback.
`NODE_MAX_PENDING_COMMANDS` (default 200) bounds both the node socket queue and its
idempotency cache.

## Validation boundary

The framework contract tests cover envelope compatibility, opt-in, receipt transitions,
callback queueing, and node idempotency reservation.  With the repository Docker stack
running, `./scripts/demo_command_acknowledgments.sh` starts the demo node and app on that
stack's network and prints the receipt queries for one ACK and one NACK; see
`docs/examples/command_ack_demo.rst`.
