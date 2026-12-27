"""Earlier import path for agentic_orchestrator.dummy_exercise.dummy_reconciliation. Both names give one module."""

import sys

from agentic_orchestrator.dummy_exercise import dummy_reconciliation as _module

if __name__ != "__main__":
    sys.modules[__name__] = _module
