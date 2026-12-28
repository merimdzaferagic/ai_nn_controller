"""Writes the configuration of the DUMMY guarded example into a new directory.

python prepare.py DIRECTORY [CONTROLLER_ORIGIN]
"""

import hashlib
import json
from pathlib import Path
import secrets
import sys

ORIGIN = "http://guarded_action_app:8002"
APP, NODES = "GuardedActionDemo", (92, 93)
FOREVER = 4102444800  # 2100
SPACE = {"environment_type": "synthetic", "environment_id": "lab"}
WANTED = {"metric": "level", "unit": "points", "low": 4.5, "high": 5.5}


def coordinator(origin):
    source = {"source_id": "meter", "producer": "dummy", **SPACE, "trusted_time": True,
              "metrics": [{"key": "level", "type": "number", "unit": "points", "max_age": 15}],
              "resources": [{"node": str(n), "resource": f"node:{n}", "app": APP}
                            for n in NODES]}
    return {
        "version": 1, "environment": {"type": "synthetic", "id": "lab"},
        "sources": [{"type": "rest", "source": source, "options": {
            "origin": origin, "fields": {"level": "level"}, "sampled_on_send": True}}],
        "needs": [{"resource": f"node:{n}", "metrics": ["level"]} for n in NODES],
        "policies": {"trigger": {"name": "period", "options": {"every": 2}}},
        "assurance": {"type": "socket",
                      "options": {"path": "/run/assurance/assurance.sock"}},
        "journal": {"path": "/journal", "window": 600,
                    "expect": {f"node:{n}": [WANTED] for n in NODES}},
        "actions": {"path": "/run/actions/actions.sock", "lifetime": 300, "offers": {
            f"node:{n}": {"action": f"set-level-{n}", "parameters": {"level": 5},
                          "expect": [WANTED]} for n in NODES}}}


def guard(origin, token):
    return {
        "version": 1, "environment": {"type": "synthetic", "id": "lab"},
        "controller": origin, "orchestrator": "/run/actions/actions.sock",
        "assurance": "/run/assurance/assurance.sock", "window": 15,
        "approvers": [{"name": "bob", "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                       "actions": [f"set-level-{n}" for n in NODES]}],
        "actions": [{"name": f"set-level-{n}", "app": APP, "operation": "set_level_once",
                     "node": n, "resource": f"node:{n}", "parameters": {"level": {"low": 0, "high": 10}},
                     "readings": {"level": {"field": "level", "unit": "points"}}}
                    for n in NODES]}


def rules():
    """The reviewer's own file. In real use somebody else writes it."""
    return {"version": 1, "rules": [{
        "policy": "operator-draft-1", "revision": "r1", **SPACE,
        "resources": [f"node:{n}" for n in NODES], "decisions": ["review"],
        "expires_at": FOREVER,
        "limits": [{"metric": "level", "unit": "points", "low": 0, "high": 10, "max_age": 15}]}]}


def operators(token):
    return {"version": 1, "operators": [{
        "name": "alice", "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "scopes": [{"environment": "lab", "resource": f"node:{n}"} for n in NODES]}]}


def prepare(directory, origin=ORIGIN):
    """Create the files. An existing directory is refused, so nothing is replaced."""
    root = Path(directory)
    tokens = {name: secrets.token_urlsafe(32) for name in ("alice", "bob")}
    root.mkdir(mode=0o755)
    for name, document in (("config/coordinator.json", coordinator(origin)),
                           ("config/operators.json", operators(tokens["alice"])),
                           ("guard/guard.json", guard(origin, tokens["bob"])),
                           ("rules/rules.json", rules())):
        path = root / name
        path.parent.mkdir(mode=0o755, exist_ok=True)
        path.write_text(json.dumps(document, indent=2) + "\n")
        path.chmod(0o644)
        path.parent.chmod(0o755)
    for name, token in tokens.items():
        secret = root / f"{name}.token"
        secret.touch(mode=0o600)
        secret.write_text(token + "\n")


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    prepare(*sys.argv[1:])
