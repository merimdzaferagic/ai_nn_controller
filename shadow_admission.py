"""Earlier import path for agentic_orchestrator.assurance.shadow_admission. Both names give one module."""

import sys

from agentic_orchestrator.assurance import shadow_admission as _module

if __name__ != "__main__":
    sys.modules[__name__] = _module
