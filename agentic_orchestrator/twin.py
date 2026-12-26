"""Validate versioned replies from an isolated test worker.

The local profile and cases are fixed protocol fixtures. Only the worker
computes predictions. The adapter never dispatches an action.
"""

import json
import re
import sys
from dataclasses import asdict, dataclass


@dataclass(frozen=True, slots=True)
class Qualification:
    model_version: str
    model_sha: str
    config_sha: str
    actions: tuple[str, ...]
    score_range: tuple[int, int]
    environments: tuple[str, ...]
    calibration_source: str
    calibration_pair: tuple[int, int]
    calibrated_at: int
    expires_at: int
    fidelity: str
    uncertainty: int


# Local trust anchor for this exact synthetic fixture. Never supplied by a reply.
QUALIFICATION = Qualification(
    model_version="amp1-toy-v1",
    model_sha="995d89a15f18b45f316133f382d840d95dd8dfd11ed96baf5a41535eeb82cb1b",
    config_sha="66382d4b688139f198bfb446491a611e79430e6512ddf929c5abd5995438ba38",
    actions=("raise-score",), score_range=(5, 7), environments=("twin",),
    calibration_source="synthetic/amp1/calibration-v1", calibration_pair=(7, 6),
    calibrated_at=100, expires_at=105,
    fidelity="toy-only", uncertainty=1,
)
# Protocol fixtures keyed by seed. The worker cannot supply the expected value.
CASES = {1: (6, 8), 2: (7, 4)}


def request(instance, seed):
    if (type(instance) is not str or not re.fullmatch(r"twin-[0-9a-f]{32}", instance)
            or type(seed) is not int or seed not in CASES):
        raise ValueError("invalid instance or scenario")
    return dict(version=1, instance=instance, environment="twin",
                source=QUALIFICATION.model_version, action="raise-score",
                seed=seed, score=CASES[seed][0])


def abstain(reason):
    return {"status": "abstain", "reason": reason, "authorized": False}


def compare(instance, seed, reply, *, now, profile=QUALIFICATION):
    """Use trusted local context and fixture seconds, never reply-provided time or scope."""
    if (type(profile) is not Qualification or profile != QUALIFICATION
            or type(profile.uncertainty) is not int
            or type(now) is not int or not profile.calibrated_at <= now < profile.expires_at):
        return abstain("unqualified or expired calibration")
    profile = QUALIFICATION
    try:
        case = request(instance, seed)
    except ValueError:
        return abstain("unknown experiment")
    if type(reply) is not dict:
        return abstain("missing reply")
    predicted = reply.get("prediction")
    expected_reply = dict(case, prediction=predicted, model_sha=profile.model_sha,
                          config_sha=profile.config_sha)
    if (type(predicted) is not int or not 1 <= predicted <= 10
            or reply.keys() != expected_reply.keys()
            or any(type(reply[k]) is not type(v) or reply[k] != v
                   for k, v in expected_reply.items())):
        return abstain("invalid reply or mismatched provenance")

    low, high = profile.score_range
    if (case["action"] not in profile.actions or case["environment"] not in profile.environments
            or not low <= case["score"] <= high):
        return abstain("out of scope")

    expected = CASES[seed][1]
    baselines = {"hold": case["score"], "fixed": 5}
    report = dict(case, prediction=predicted, expected=expected, baselines=baselines,
                  qualification=asdict(profile), calibration_age=now - profile.calibrated_at,
                  authorized=False)
    if abs(predicted - expected) > profile.uncertainty:
        return report | abstain("independent fixture disagrees")
    if predicted - profile.uncertainty <= max(baselines.values()):
        return report | abstain("no clear advantage")
    return report | {"status": "hypothetical", "recommendation": "review only"}


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def main(args):
    if not args:
        return {"status": "disabled"}
    try:
        operation, instance, scenario = args
        seed = int(scenario)
        if operation == "request":
            return request(instance, seed)
        if operation == "review":
            frame = sys.stdin.buffer.read(4097)
            if len(frame) <= 4096:
                reply = json.loads(frame.decode(), object_pairs_hook=unique_fields)
                return compare(instance, seed, reply, now=101)
    except (ValueError, RecursionError, OSError):
        pass
    return abstain("invalid input or unavailable twin")


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:]), sort_keys=True))
