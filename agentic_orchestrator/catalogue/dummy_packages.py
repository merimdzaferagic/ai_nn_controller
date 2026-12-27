"""DUMMY Markdown packages, synthetic only. Example of trusted embedding code."""

from dataclasses import asdict
import json
from pathlib import Path
import sys

from ..workflows.dummy_skill import SAMPLE
from .skill_catalogue import Allowed, Evaluator, Handler, configure

_SCOPE = "synthetic-fixture/node:3"
_ROOT = Path(__file__).resolve().parents[1] / "skill_packages"

# Review a file, then pin its digest here: sha256sum skill_packages/*/SKILL.md
ALLOWED = (
    Allowed("dummy-gain-notes", "1.0.0", _SCOPE,
            "3a94d266521fbe5b1ae90fe5dc2878d98a3a206658fabc4b6f6ef98bb998f3c7"),
    Allowed("dummy-gain-review", "1.0.0", _SCOPE,
            "87f29d0fa19c3de3f5bfaed6f32878c0717a885271554cb4d3212ac94873d3f4"),
)


def _threshold(sample):
    return {"review": sample["gain"] >= 5}


HANDLERS = (Handler("dummy-gain-threshold", "1.0.0", _SCOPE, _threshold),)
# Expected values are written out, never derived from the handler.
EVALUATORS = (
    Evaluator("manual-review", "1.0.0"),
    Evaluator("dummy-gain-cases", "1.0.0", (
        (2, {"review": False}), (8, {"review": True}), (3, {"review": False}),
        (4, {"review": False}), (5, {"review": True}), (7, {"review": True}),
    )),
)


def catalogue(mode="off"):
    return configure(mode, root=str(_ROOT), allowed=ALLOWED, evaluators=EVALUATORS,
                     handlers=HANDLERS, reviewer="reviewer")


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        result = {"DUMMY": "disabled"}
    elif args == ["--fixture"]:
        book = catalogue("synthetic")
        result = {"packages": [asdict(item) for item in book.discover(now=101)],
                  "DUMMY": asdict(book.run("dummy-gain-review", "1.0.0", _SCOPE, (SAMPLE,), now=101))}
    else:
        sys.exit("DUMMY expects --fixture")
    print(json.dumps(result, sort_keys=True))
