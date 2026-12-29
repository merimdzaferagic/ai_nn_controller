---
schema: ai-nnc-skill/1
id: dummy-gain-check
version: 1.0.0
owner: example-author
scope: lab/node:flow:94
environment: synthetic
provenance: fixture-v1
capabilities: advise, compute
input: gain:integer:0..100
output: high:boolean
max-samples: 4
evaluator: dummy-gain-cases@1.0.0
handler: dummy-gain-threshold@1.0.0
---
# DUMMY gain review

This is a DUMMY example for a fabricated number. A registered Python handler
does the arithmetic. This file only describes it.

## When to use

You have a current synthetic reading of the gain of node 94.

## Inputs and outputs

Each sample is one integer from 0 to 100. The output `high` is true above 50.

## Limits

The number is invented. This text approves nothing and changes no device.
