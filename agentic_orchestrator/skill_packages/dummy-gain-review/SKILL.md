---
schema: ai-nnc-skill/1
id: dummy-gain-review
version: 1.0.0
owner: example-author
scope: synthetic-fixture/node:3
environment: synthetic
provenance: fixture-v1
capabilities: advise, compute
input: gain:integer:1..10
output: review:boolean
max-samples: 4
evaluator: dummy-gain-cases@1.0.0
handler: dummy-gain-threshold@1.0.0
---
# DUMMY gain review

This is a DUMMY example for a fabricated score. A registered Python handler
does the arithmetic. This file only describes it.

## When to use

You have current synthetic evidence for node 3 and want a repeatable flag.

## Inputs and outputs

Each sample is one unitless integer from 1 to 10. The output `review` is true
at 5 or above.

## Checks

The handler must reproduce six fixed reference cases before its output is
shown. A separate reviewer must approve this exact version before the output
counts as guidance.

## Limits

The scores are invented. This text approves nothing and changes no device.
