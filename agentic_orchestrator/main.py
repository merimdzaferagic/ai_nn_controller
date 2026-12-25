"""Observe-only lifecycle for the standalone Agentic Orchestrator."""

import os
import signal
import sys


def main():
    enabled = os.getenv("AGENTIC_ORCHESTRATOR_ENABLED", "false")
    if enabled == "false":
        print("Agentic Orchestrator disabled")
        return 0
    if enabled != "true":
        print("AGENTIC_ORCHESTRATOR_ENABLED must be true or false", file=sys.stderr)
        return 2

    directory = os.getenv("AGENTIC_ORCHESTRATOR_STORE")
    if directory is not None:
        from datetime import datetime, timezone
        from pathlib import Path

        # Isolated Python omits the script directory. Load only image code.
        sys.path.append(str(Path(__file__).resolve().parent.parent))
        from agentic_orchestrator.storage import FileStore, PersistentGoalBook

        try:
            if not Path(directory).is_absolute():
                raise ValueError("expected absolute store directory")
            PersistentGoalBook(lambda: datetime.now(timezone.utc), {}, FileStore(directory))
        except (OSError, ValueError):
            print("Goal store unavailable or incompatible", file=sys.stderr)
            return 1

    # Block shutdown signals before announcing readiness so none are lost.
    shutdown = {signal.SIGINT, signal.SIGTERM}
    signal.pthread_sigmask(signal.SIG_BLOCK, shutdown)
    print("Agentic Orchestrator running (observe-only)", flush=True)
    signal.sigwait(shutdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
