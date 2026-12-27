"""Earlier import path for workflows.skills. Both names give one module."""

import sys

from .workflows import skills as _module

sys.modules[__name__] = _module
