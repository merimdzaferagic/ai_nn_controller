"""Earlier import path and command for twin_adapter.twin. Both names give one module."""

import sys

if __name__ == "__main__":
    from runpy import run_module

    run_module("agentic_orchestrator.twin_adapter.twin", run_name="__main__")
else:
    from .twin_adapter import twin as _module

    sys.modules[__name__] = _module
