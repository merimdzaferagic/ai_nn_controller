"""DUMMY twin for the simulation adapter. Offline, stateless, and models nothing real.

It answers one JSON line per connection on a Unix socket and has no other interface.
"""

import json
import math
import os
from pathlib import Path
import signal
import socket
import sys

SELF = {"twin": "dummy-twin", "version": "1.0.0", "calibration": "dummy-calibration-1",
        "simulation": "dummy-simulation", "fidelity": "toy"}
MAX = 65536


def predict(run):
    """An invented rule: the score is twice the gain."""
    gain = run["gain"]
    if set(run) != {"gain"} or type(gain) not in (int, float) or not math.isfinite(gain):
        raise ValueError
    return {"score": {"value": 2 * gain, "uncertainty": 0.5}}


def answer(line):
    question = json.loads(line)
    if question["schema"] != "twin-request/1" or any(question[k] != v for k, v in SELF.items()):
        raise ValueError
    results = [predict(run) for run in question["runs"]]
    return dict(SELF, schema="twin-reply/1", id=question["id"], evidence=question["evidence"],
                outcome="result", results=results)


def serve(path):
    Path(path).unlink(missing_ok=True)  # left behind by a crash
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        os.chmod(path, 0o600)
        server.listen(4)
        print("DUMMY twin ready", flush=True)
        while True:
            link, _ = server.accept()
            with link:
                link.settimeout(2)
                try:
                    with link.makefile("rb") as stream:
                        line = stream.readline(MAX + 1)
                    if line.endswith(b"\n"):
                        link.sendall(json.dumps(answer(line)).encode() + b"\n")
                except (KeyError, OSError, RecursionError, TypeError, ValueError):
                    pass  # no reply


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    offline = "--any-network" in sys.argv or {
        p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}
    if len(sys.argv) < 2 or not offline:
        sys.exit("expected a socket path and no network")
    serve(sys.argv[1])
