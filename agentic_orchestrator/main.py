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

    # Block shutdown signals before announcing readiness so none are lost.
    shutdown = {signal.SIGINT, signal.SIGTERM}
    signal.pthread_sigmask(signal.SIG_BLOCK, shutdown)
    print("Agentic Orchestrator running (observe-only)", flush=True)
    signal.sigwait(shutdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
