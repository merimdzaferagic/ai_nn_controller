"""An example of trusted code that shows what came of the turns. Runs inside the container.

It first adds a fresh reading to every run that is still open, as in the shadow example. Only
such a reading says how a run ended.
"""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agentic_orchestrator.context.feedback import ContextFeedback  # noqa: E402
from agentic_orchestrator.context.storage import open_feedback  # noqa: E402
from agentic_orchestrator.goal_lifecycle.storage import FileStore  # noqa: E402
from agentic_orchestrator.observation.metrics import load_file  # noqa: E402
from agentic_orchestrator.retrieval.journal import NAMESPACE, Journal  # noqa: E402
from agentic_orchestrator.shadow_example.feedback import main as add_readings  # noqa: E402


def main(folder="/config"):
    loop, reviews = (load_file(f"{folder}/{name}.json", 65536) for name in ("coordinator", "reviews"))
    add_readings(f"{folder}/coordinator.json")
    kept, own = loop["journal"], reviews["feedback"]
    # The same limits as the service. Smaller ones would delete what it keeps.
    journal = Journal(FileStore(kept["path"], name="journal.json", namespace=NAMESPACE),
                      **{k: kept[k] for k in ("runs", "keep") if k in kept})
    feedback = ContextFeedback(tuple(loop["environment"][k] for k in ("type", "id")), journal,
                               open_feedback(own["path"]),
                               **{k: own[k] for k in ("episodes", "keep") if k in own})
    for told in feedback.history():
        print(json.dumps({"run": told.episode.run, "goal": told.episode.goal, "node": told.episode.node,
                          "action": told.episode.action, "skills": dict(told.episode.skills),
                          "verdict": told.verdict, "receipt": told.receipt, "outcome": told.outcome}))
    for lesson in feedback.lessons():
        print(json.dumps({"lesson": lesson.name, "node": lesson.node, "counts": dict(lesson.counts)}))


if __name__ == "__main__":
    main(*sys.argv[1:])
