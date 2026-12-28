"""Give the receipt of a guarded action to the outcome journal. An example of trusted code.

It runs inside the Orchestrator's container. The guard's "show" reply is its first argument.
A receipt shows that a request arrived, never that it worked. Readings do that.
"""

import json
import sys

sys.path.insert(0, "/")

from agentic_orchestrator.goal_lifecycle.storage import FileStore  # noqa: E402
from agentic_orchestrator.observation.metrics import load_file  # noqa: E402
from agentic_orchestrator.retrieval.journal import NAMESPACE, Journal, Receipt  # noqa: E402


def main(shown, path="/config/coordinator.json"):
    shown = json.loads(shown)
    if shown["command"] is None or shown["receipt"] is None:
        print("no receipt")
        return
    kept = load_file(path, 65536)["journal"]
    # The same limits as the service. Smaller ones would delete its runs.
    journal = Journal(FileStore(kept["path"], name="journal.json", namespace=NAMESPACE),
                      **{k: kept[k] for k in ("runs", "keep") if k in kept})
    run = shown["request"]["decision"]
    print(journal.receive(run, Receipt(
        shown["command"], "action-guard", "controller-receipts", run,
        shown["receipt"]["updated_at"], shown["receipt"]["status"] in ("acknowledged", "sent"))))


if __name__ == "__main__":
    main(*sys.argv[1:])
