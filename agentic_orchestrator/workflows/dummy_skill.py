"""DUMMY synthetic advisory example. No optical control or live input route."""

from dataclasses import asdict, replace
import json
import sys

from ..observation.evidence import Evidence, _number
from .skills import Lesson, configure


# Independent local fixture. Never populated from a stock frame.
SAMPLE = Evidence("synthetic", "synthetic-fixture", "dummy-amp1", "dummy-sample",
                  "node:3", "measurement", 100, 105, "fixture-v1", gain=6)


def assess(sample, *, now):
    """Trusted fixture only. Vary the integer score, never the evidence contract."""
    if type(sample) is not Evidence:
        return {"DUMMY": "abstain"}
    try:
        sample.validate(now)
    except ValueError:
        return {"DUMMY": "abstain"}
    if (type(now) is not int or type(sample.gain) is not int or not 1 <= sample.gain <= 10
            or sample != replace(SAMPLE, gain=sample.gain)):
        return {"DUMMY": "abstain"}

    # A fixed hypothesis, not a learned threshold or a proposed gain setting.
    lesson = Lesson("gain-review", "1.0.0", "synthetic-fixture/node:3",
                    sample.provenance, sample.observed_at, 5)
    report = configure("synthetic").submit(lesson, now=now)
    if report.status != "verified":
        return {"DUMMY": "abstain"}
    return {"DUMMY": "review" if sample.gain >= lesson.cutoff else "observe",
            "report": asdict(report)}


def stock(frame):
    """Recognize one saved broker frame for diagnostics only. Always abstain."""
    if len(frame) <= 4096 and frame.startswith(b"3;"):
        try:
            event = json.loads(frame[2:])
            if (event["source"] == "3" and event["message_type"] == "measurement"
                    and _number(event["payload"]["amp1_target_gain"])):
                return {"DUMMY": "abstain", "reason": "unqualified Amp1 target"}
        except (ValueError, KeyError, TypeError, RecursionError):
            pass
    return {"DUMMY": "abstain", "reason": "invalid frame"}


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        result = {"DUMMY": "disabled"}
    elif args == ["--fixture"]:
        result = assess(SAMPLE, now=101)
    elif args == ["--stock"]:
        result = stock(sys.stdin.buffer.readline(4097))
    else:
        sys.exit("DUMMY expects --fixture or --stock")
    print(json.dumps(result, sort_keys=True))
