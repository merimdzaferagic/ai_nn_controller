"""An example of trusted code that completes the journal. Runs inside the container.

It reads the configured sources again and gives each fresh reading to the runs that are
still open. Nothing was sent, so this shows only that the expected condition held later.
"""

import asyncio
import json
import sys

sys.path.insert(0, "/")

from agentic_orchestrator.goal_lifecycle.storage import FileStore  # noqa: E402
from agentic_orchestrator.observation.metrics import MetricObservation, load_file  # noqa: E402
from agentic_orchestrator.observation.rest import rest_sources  # noqa: E402
from agentic_orchestrator.observation.sources import Selection, SourceRegistry  # noqa: E402
from agentic_orchestrator.retrieval.journal import NAMESPACE, Journal  # noqa: E402


async def readings(entries):
    origins = {e["options"]["origin"] for e in entries if e["type"] == "rest"}
    registry = SourceRegistry({"rest": rest_sources(origins)})
    found = []
    for source in registry.configure(json.dumps({"version": 1, "sources": entries})):
        try:
            found += await source.read(Selection())
        finally:
            await source.close()
    return [r for r in found if type(r) is MetricObservation]


def main(path="/config/coordinator.json"):
    document = load_file(path, 65536)
    kept = document["journal"]
    # The same limits as the service. Smaller ones would delete its runs.
    journal = Journal(FileStore(kept["path"], name="journal.json", namespace=NAMESPACE),
                      **{k: kept[k] for k in ("runs", "keep") if k in kept})
    fresh = asyncio.run(readings(document["sources"]))
    for entry in journal.entries():
        if entry.state == "unknown":
            for reading in fresh:
                reason = journal.observe(entry.run.run, reading, entry.run.correlation)
                print(entry.run.run, reading.observation_id, reason)


if __name__ == "__main__":
    main(*sys.argv[1:])
