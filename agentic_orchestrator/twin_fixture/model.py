"""One disposable, offline Amp1 score experiment per container."""

import json
import re
import sys
from hashlib import sha256
from pathlib import Path


def predict(instance, frame):
    if not re.fullmatch(r"twin-[0-9a-f]{32}", instance) or len(frame) > 4096:
        raise ValueError
    # Match the entire canonical request, including types and the launch identity.
    for seed, score in ((1, 6), (2, 7)):
        case = dict(version=1, instance=instance, environment="twin",
                    source="amp1-toy-v1", action="raise-score", seed=seed, score=score)
        if frame == (json.dumps(case, sort_keys=True) + "\n").encode():
            config = Path("/config.json").read_bytes()
            return dict(case, prediction=score + json.loads(config)["increment"],
                        model_sha=sha256(Path(__file__).read_bytes()).hexdigest(),
                        config_sha=sha256(config).hexdigest())
    raise ValueError


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2 or set(p.name for p in Path("/sys/class/net").iterdir()) != {"lo"}:
            raise ValueError
        print(json.dumps(predict(sys.argv[1], sys.stdin.buffer.read(4097)), sort_keys=True))
    except (OSError, ValueError):
        sys.exit("invalid twin environment or request")
