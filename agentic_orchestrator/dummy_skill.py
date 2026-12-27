"""Earlier import path and command for workflows.dummy_skill. Both names give one module."""

import sys

if __name__ == "__main__":
    from runpy import run_module

    run_module("agentic_orchestrator.workflows.dummy_skill", run_name="__main__")
else:
    from .workflows import dummy_skill as _module

    sys.modules[__name__] = _module
