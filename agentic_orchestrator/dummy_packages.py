"""Earlier import path and command for catalogue.dummy_packages. Both names give one module."""

import sys

if __name__ == "__main__":
    from runpy import run_module

    run_module("agentic_orchestrator.catalogue.dummy_packages", run_name="__main__")
else:
    from .catalogue import dummy_packages as _module

    sys.modules[__name__] = _module
