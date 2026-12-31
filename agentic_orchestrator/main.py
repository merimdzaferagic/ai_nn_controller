"""Entry point for the standalone Agentic Orchestrator. Off unless explicitly enabled."""

import os
import sys


def _find():
    from pathlib import Path

    # Isolated Python omits the script directory. Load only image code.
    sys.path.append(str(Path(__file__).resolve().parent.parent))


def main():
    env = os.environ
    if sys.argv[1:]:
        _find()
        from agentic_orchestrator.runtime.command import Command

        command = Command(sys.argv[1:], env)
        code = command.run()
        if code is not None:
            return code
        env = command.env
    # A configuration file has its own switch. "false" here turns off either of them.
    named = "AGENTIC_CONFIG" in env
    enabled = env.get("AGENTIC_ORCHESTRATOR_ENABLED", "true" if named else "false")
    if enabled == "false":
        print("Agentic Orchestrator disabled")
        return 0
    if enabled != "true":
        print("AGENTIC_ORCHESTRATOR_ENABLED must be true or false", file=sys.stderr)
        return 2

    _find()
    from agentic_orchestrator.runtime.service import Service

    return Service(env).run()


if __name__ == "__main__":
    sys.exit(main())
