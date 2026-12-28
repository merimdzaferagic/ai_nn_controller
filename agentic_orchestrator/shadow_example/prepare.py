"""Writes the configuration of the DUMMY shadow example into a new directory.

python prepare.py DIRECTORY [CONTROLLER_ORIGIN]
"""

import hashlib
import json
from pathlib import Path
import secrets
import sys

NODE, RESOURCE, APP, FIELD = "3", "node:3", "NetworkApp1", "amp1_target_gain"
FOREVER = 4102444800  # 2100
SPACE = {"environment_type": "synthetic", "environment_id": "lab"}


def coordinator(origin=None):
    """Read a constant, or node 3 of a controller. Then use every optional part."""
    source = {"source_id": "meter", "producer": "dummy", **SPACE, "trusted_time": True,
              "metrics": [{"key": "gain", "type": "number", "unit": "dB",
                           "max_age": 15 if origin else 5}],
              "resources": [{"node": NODE, "resource": RESOURCE}]}
    if origin:
        source["resources"][0]["app"] = APP
        reader = {"type": "rest", "source": source, "options": {
            "origin": origin, "fields": {"gain": FIELD}, "sampled_on_send": True}}
    else:
        reader = {"type": "fixture", "source": source, "options": {
            "values": [{"metric": "gain", "node": NODE, "value": 5}]}}
    return {
        "version": 1, "environment": {"type": "synthetic", "id": "lab"},
        "sources": [reader], "needs": [{"resource": RESOURCE, "metrics": ["gain"]}],
        "policies": {"trigger": {"name": "period", "options": {"every": 2}}},
        "reasoning": {"provider": {"name": "mock"}, "fallback": {"name": "deterministic"}},
        "twins": [{
            "name": "sim", "type": "socket", "options": {"path": "/run/twin/twin.sock"},
            "profile": {
                "twin": "dummy-twin", "version": "1.0.0", "simulation": "dummy-simulation",
                **SPACE, "resources": [RESOURCE], "fidelity": "toy",
                "calibration": "dummy-calibration-1", "calibrated_at": 0,
                "expires_at": FOREVER, "limitations": "DUMMY. Models nothing real.",
                "inputs": {"gain": {"unit": "dB", "low": 0, "high": 50}},
                "outputs": {"score": {"unit": "points", "low": 0, "high": 100,
                                      "uncertainty": 1}},
                "cases": [{"inputs": {"gain": 3}, "outputs": {"score": 6},
                           "tolerance": 0.5}]}}],
        "assurance": {"type": "socket",
                      "options": {"path": "/run/assurance/assurance.sock"}},
        "journal": {"path": "/journal", "window": 60, "expect": {
            RESOURCE: [{"metric": "gain", "unit": "dB", "low": 0, "high": 50}]}}}


def rules():
    """The reviewer's own file. In real use somebody else writes it."""
    return {"version": 1, "rules": [{
        "policy": "operator-draft-1", "revision": "r1", **SPACE, "resources": [RESOURCE],
        "decisions": ["review"], "expires_at": FOREVER,
        "limits": [{"metric": "gain", "unit": "dB", "low": 0, "high": 50, "max_age": 15}]}]}


def operators(token):
    return {"version": 1, "operators": [{
        "name": "alice", "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "scopes": [{"environment": "lab", "resource": RESOURCE}]}]}


def prepare(directory, origin=None):
    """Create the files. An existing directory is refused, so nothing is replaced."""
    root = Path(directory)
    token = secrets.token_urlsafe(32)
    root.mkdir(mode=0o755)
    for name, document in (("config/coordinator.json", coordinator(origin)),
                           ("config/operators.json", operators(token)),
                           ("rules/rules.json", rules())):
        path = root / name
        path.parent.mkdir(mode=0o755, exist_ok=True)
        path.write_text(json.dumps(document, indent=2) + "\n")
        path.chmod(0o644)
        path.parent.chmod(0o755)
    secret = root / "alice.token"
    secret.touch(mode=0o600)
    secret.write_text(token + "\n")


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    prepare(*sys.argv[1:])
