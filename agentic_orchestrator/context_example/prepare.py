"""Writes the configuration of the DUMMY context example into a new directory.

python prepare.py DIRECTORY [FLOW_ORIGIN HEAT_ORIGIN MODEL_ORIGIN]
"""

import hashlib
import json
from pathlib import Path
import secrets
import sys
from urllib.parse import urlsplit

ORIGINS = "http://flow_app:8003", "http://heat_app:8004", "http://dummy_model:8080"
FOREVER = 4102444800  # 2100
LAB = {"type": "synthetic", "id": "lab"}
SPACE = {"environment_type": "synthetic", "environment_id": "lab"}
NODES = {"flow": ("94", "95"), "heat": ("96",)}
FLOW, HEAT = "node:flow:94", "node:heat:96"
PLACES = [f"node:{name}:{node}" for name, nodes in NODES.items() for node in nodes]
UNITS = {"gain": "dB", "queue": "items", "warmth": "degrees"}
FIELDS = {"flow": ("gain", "queue"), "heat": ("warmth",)}
WANTED = {"metric": "gain", "unit": "dB", "low": 45, "high": 55}
# The reviewed input schema of the operation. The digest of a snapshot shows it.
OPERATION = "c74f7d086f4c79c71adad527118d5d9469e7883afeb480a6df2f19ca30072b79"
SKILL = "5e8773b11383996da94c7c9673868eb15ce4044850bd095276e89f36e5a4f0cc"


def _metric(name, **more):
    return {"key": name, "type": "number", "unit": UNITS[name], "max_age": 15} | more


def domains():
    return [{"name": "dummy-flow", "roles": ["relay"], "relations": ["link"],
             "quantities": {"gain": ["dB"], "queue": ["items"]}},
            {"name": "dummy-heat", "roles": ["room"], "quantities": {"warmth": ["degrees"]}}]


def profile(name):
    """Describe one controller. Nothing says how node 96 is connected, so that stays unknown."""
    app, domain = f"{name.capitalize()}Demo", f"dummy-{name}"
    role = {"flow": "relay", "heat": "room"}[name]
    found = {"schema": "network-profile/1", "profile": f"dummy-{name}", "revision": "1.0.0",
             "controller": name, **SPACE, "valid_from": 1767225600, "valid_until": 2050000000,
             "nodes": [{"node": node, "domain": domain, "role": role} for node in NODES[name]],
             "applications": [{"app": app, "domain": domain}],
             "metrics": [{"app": app, "node": node, "name": metric, "domain": domain,
                          "quantity": metric, "unit": UNITS[metric]}
                         for node in NODES[name] for metric in FIELDS[name]]}
    if name == "flow":
        found["operations"] = [{"app": app, "name": f"{app}_set_gain_once", "domain": domain,
                                "digest": OPERATION, "effect": "sets-gain"}]
        found["relations"] = [{"domain": domain, "kind": "link", "source": "94", "target": "95",
                               "directed": True}]
    return found


def context(origins, digests):
    return {"version": 1, "environment": LAB,
            "sources": [{"type": "controller", "options": {"name": name, "origin": origin}}
                        for name, origin in zip(NODES, origins)],
            "domains": domains(),
            "profiles": [{"path": f"/config/{name}-profile.json", "sha256": digests[name]}
                         for name in NODES],
            "limits": {"every": 10}}


def coordinator(origins):
    """The review loop. It reads on its own and never depends on the network context for a value."""
    return {
        "version": 1, "environment": LAB,
        "sources": [{"type": "rest", "source": {
            "source_id": f"{name}-meter", "producer": "dummy", **SPACE, "trusted_time": True,
            "metrics": [_metric(FIELDS[name][0])],
            "resources": [{"node": node, "resource": f"node:{name}:{node}"} for node in NODES[name]]},
            "options": {"origin": origin, "fields": {FIELDS[name][0]: FIELDS[name][0]},
                        "sampled_on_send": True}} for name, origin in zip(NODES, origins)],
        "needs": [{"resource": f"node:{name}:{node}", "metrics": [FIELDS[name][0]]}
                  for name in NODES for node in NODES[name]],
        # A model needs seconds. A newer sample with about the same value does not end its turn.
        "policies": {"trigger": {"name": "change", "options": {"low": 5, "high": 10, "tolerant": True}}},
        "adviser": "context", "limits": {"timeout": 20, "poll": 5},
        "assurance": {"type": "socket", "options": {"path": "/run/assurance/assurance.sock"}},
        "journal": {"path": "/journal", "window": 60, "expect": {FLOW: [WANTED]}},
        # Without a path nobody can fetch the request, so no guard can act on it.
        "actions": {"lifetime": 300, "offers": {
            FLOW: {"action": "set-gain-94", "parameters": {"gain": 50}, "expect": [WANTED]}}}}


def reviews(origins):
    """What the loop may do with the context."""
    app = urlsplit(origins[0])
    kinds = ["node", "evidence", "application", "measurement", "operation", "relation", "correlation",
             "skill", "guidance", "history"]
    return {
        "version": 1, "partial": True,
        "rules": {"version": 1, "readers": [{
            "source_id": f"{name}-context", "controller": name, "producer": "dummy", "trusted_time": True,
            "options": {"sampled_on_send": True},
            # A skill accepts only samples that end within five seconds.
            "metrics": [_metric(field, field=field, max_age=5) for field in FIELDS[name]]} for name in NODES]},
        "views": {"version": 1, "local": {"relations": ["link"]},
                  "external": {"kinds": kinds, "relations": ["link"], "domains": ["dummy-flow", "dummy-heat"]}},
        "correlations": {"version": 1, "units": [{"name": "dB", "dimension": "gain"}], "policies": [{
            "name": "neighbours", "method": "agreement", "options": {"tolerance": 10}, "window": 10,
            "max_age": 15, "terms": [
                {"name": "here", "metric": "gain", "unit": "dB"},
                {"name": "there", "metric": "gain", "unit": "dB", "relation": "link", "direction": "out"}]}]},
        "skills": {"version": 1, "skills": [{
            "skill": "dummy-gain-check", "version": "1.0.0", "scope": f"lab/{FLOW}", "sha256": SKILL,
            "handler": "dummy-gain-threshold@1.0.0", "domains": ["dummy-flow"], "outputs": ["high"],
            "capabilities": [{"kind": "measurement", "name": "gain", "app": "FlowDemo",
                              "means": {"unit": "dB"}}],
            "evidence": [{"metric": "gain", "unit": "dB"}]}]},
        "request": [f"{name}-context" for name in NODES],
        "reasoning": {"provider": {"name": "dummy-model"}, "fallback": {"name": "deterministic"}, "timeout": 5,
                      "allowance": {"input_tokens": 30000, "output_tokens": 1000, "cost_micros": 100000},
                      "budget": {"input_tokens": 5000000, "output_tokens": 200000, "cost_micros": 50000000}},
        "limits": {"seconds": 15, "rounds": 3, "requests": 4},
        "actions": {"version": 1, "actions": [{
            "target": {
                "schema": "guard-target/1", "approver": "bob", "environment": LAB,
                "controller": {"host": app.hostname, "port": app.port or 80},
                "orchestrator": "/run/actions/actions.sock", "assurance": "/run/assurance/assurance.sock",
                "window": 15, "action": {
                    "name": "set-gain-94", "app": "FlowDemo", "operation": "set_gain_once", "node": 94,
                    "resource": FLOW, "parameters": {"gain": {"low": 0, "high": 80}},
                    "readings": {"gain": {"field": "gain", "unit": "dB"}}}},
            "controller": "flow", "sha256": OPERATION, "effect": "sets-gain", "requires": ["gain"],
            "lifetime": 120,
            "expect": [{"metric": "gain", "unit": "dB", "parameter": "gain", "within": 5}]}]},
        "feedback": {"path": "/context-feedback", "history": True}}


def providers(origin):
    return {"version": 1, "providers": [{
        "name": "dummy-model", "type": "chat-completions", "origin": origin, "path": "/v1/chat/completions",
        "model": "dummy", "goal_text": False, "prices": {"input": 1, "output": 1}}]}


def rules():
    """The reviewer's own file. In real use somebody else writes it. It says nothing about heat."""
    return {"version": 1, "rules": [{
        "policy": "operator-draft-1", "revision": "r1", **SPACE,
        "resources": [f"node:flow:{node}" for node in NODES["flow"]], "decisions": ["review"],
        "expires_at": FOREVER,
        "limits": [{"metric": "gain", "unit": "dB", "low": 0, "high": 100, "max_age": 15}]}]}


def operators(token):
    return {"version": 1, "operators": [{
        "name": "alice", "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "scopes": [{"environment": "lab", "resource": place} for place in PLACES]}]}


def documents(token, origins=ORIGINS):
    """Return every file by its name."""
    profiles = {f"config/{name}-profile.json": profile(name) for name in NODES}
    digests = {name: hashlib.sha256(encode(profile(name))).hexdigest() for name in NODES}
    return {**profiles, "config/context.json": context(origins, digests),
            "config/coordinator.json": coordinator(origins), "config/reviews.json": reviews(origins),
            "config/providers.json": providers(origins[2]), "config/operators.json": operators(token),
            "rules/rules.json": rules()}


def encode(document):
    return (json.dumps(document, indent=2) + "\n").encode()


def prepare(directory, origins=ORIGINS):
    """Create the files. An existing directory is refused, so nothing is replaced."""
    root = Path(directory)
    token = secrets.token_urlsafe(32)
    root.mkdir(mode=0o755)
    for name, document in documents(token, origins).items():
        path = root / name
        path.parent.mkdir(mode=0o755, exist_ok=True)
        path.write_bytes(encode(document))
        path.chmod(0o644)
        path.parent.chmod(0o755)
    secret = root / "alice.token"
    secret.touch(mode=0o600)
    secret.write_text(token + "\n")


if __name__ == "__main__":
    if len(sys.argv) not in (2, 5):
        sys.exit(__doc__)
    prepare(sys.argv[1], tuple(sys.argv[2:]) or ORIGINS)
