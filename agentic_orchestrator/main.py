"""Entry point for the standalone Agentic Orchestrator. Off unless explicitly enabled."""

import os
import sys


def main():
    enabled = os.getenv("AGENTIC_ORCHESTRATOR_ENABLED", "false")
    if enabled == "false":
        print("Agentic Orchestrator disabled")
        return 0
    if enabled != "true":
        print("AGENTIC_ORCHESTRATOR_ENABLED must be true or false", file=sys.stderr)
        return 2

    from pathlib import Path

    # Isolated Python omits the script directory. Load only image code.
    sys.path.append(str(Path(__file__).resolve().parent.parent))
    from agentic_orchestrator.runtime.service import Service

    return Service(os.environ).run()


if __name__ == "__main__":
    sys.exit(main())
