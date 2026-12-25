# Advisory contracts

This optional schema prototype has no plugin entry point, runtime service or
configuration. Install with `python -m pip install ./plugins/advisory_contracts`
on Python 3.9+ or build its Dockerfile from the repository root. It uses the
controller's existing Pydantic 2 dependency. Run
`python -m pytest -q tests/plugins/test_advisory_contracts.py` from the root.

Select the expected type explicitly, for example
`Goal.model_validate_json(payload)`. Serialize with `record.model_dump_json()`.
Version 1.0 requires an explicit schema version and rejects unknown fields and
versions. Use the existing envelope's source, correlation_id and lineage_id
when deriving a record from a message. The record is a payload, with its own
schema version and validity interval independent of transport.

A Goal describes an objective with integer priority and explicit constraints.
A DecisionRecord cites a goal. An ActionIntent describes a proposal tied to
a decision. An Outcome assesses an intent against evidence. A transport ACK
does not establish an outcome. Text is inert and no record authorizes a tool
or command.

Expired records still decode. For a validated record, call
`eligible_for_review(record, now=clock, environment=env, resource_id=resource)`
with an aware datetime. The window includes creation and excludes expiry.
Review covers active goals, observed references, recommendations, proposals
and assessed outcomes. Decisions and outcomes require an explicit evidence
array. An empty array records absence. An unknown reference retains its
identity. Neither counts as support. Every cited observation must itself
be current and in scope. Review does not resolve IDs, validate policy,
interpret constraints or confer operational permission.
