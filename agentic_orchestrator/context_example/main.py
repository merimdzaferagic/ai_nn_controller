"""Starts the service with one DUMMY skill. An example of trusted code, run in the container.

The service itself has no skills. Trusted code hands it a factory for each skill that a
configuration may name.
"""

from math import ceil
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from agentic_orchestrator.catalogue.consultant import ContextSkillConsultant  # noqa: E402
from agentic_orchestrator.catalogue.skill_catalogue import (  # noqa: E402
    Allowed, Approval, Evaluator, Handler, configure)

NAME, VERSION, SCOPE = "dummy-gain-check", "1.0.0", "lab/node:flow:94"
# Review the file, then pin its digest here: sha256sum skills/*/SKILL.md
DIGEST = "5e8773b11383996da94c7c9673868eb15ce4044850bd095276e89f36e5a4f0cc"
HANDLER = Handler("dummy-gain-threshold", "1.0.0", SCOPE, lambda sample: {"high": sample["gain"] > 50})
EVALUATOR = Evaluator("dummy-gain-cases", "1.0.0", (
    (0, {"high": False}), (50, {"high": False}), (51, {"high": True}), (100, {"high": True})))


def gain_check(selector, context):
    """Build the consultant. In real use somebody else approves the skill, for an hour at most."""
    now = ceil(time.time())
    book = configure("synthetic", root=str(HERE / "skills"), reviewer="reviewer",
                     allowed=(Allowed(NAME, VERSION, SCOPE, DIGEST),),
                     evaluators=(EVALUATOR,), handlers=(HANDLER,))
    identity = book.select(NAME, VERSION, SCOPE, now=now).identity
    book.approve(Approval(identity, "reviewer", now, now + 3600), now=now)
    return ContextSkillConsultant(book, selector, context, provenance="fixture-v1")


SKILLS = {NAME: gain_check}


def main():
    enabled = os.getenv("AGENTIC_ORCHESTRATOR_ENABLED", "false")
    if enabled == "false":
        print("Agentic Orchestrator disabled")
        return 0
    if enabled != "true":
        print("AGENTIC_ORCHESTRATOR_ENABLED must be true or false", file=sys.stderr)
        return 2
    from agentic_orchestrator.runtime.service import Service
    return Service(os.environ, skills=SKILLS).run()


if __name__ == "__main__":
    sys.exit(main())
