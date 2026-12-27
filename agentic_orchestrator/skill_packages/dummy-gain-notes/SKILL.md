---
schema: ai-nnc-skill/1
id: dummy-gain-notes
version: 1.0.0
owner: example-author
scope: synthetic-fixture/node:3
environment: synthetic
provenance: fixture-v1
capabilities: advise
input: gain:integer:1..10
output: review:boolean
max-samples: 1
evaluator: manual-review@1.0.0
---
# DUMMY gain notes

This is a DUMMY example for a fabricated score. It has no handler and runs
nothing.

## When to use

A person wants written guidance for reading the toy gain score of node 3.

## Inputs and outputs

One unitless integer from 1 to 10. The reader decides whether to review it.

## Guidance

Scores of 5 or more are worth a second look. Treat lower scores as a reason
to keep observing. If the reading is stale or its source is unclear, stop.

## Limits

The scores are invented. This text approves nothing and changes no device.
