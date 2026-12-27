"""Earlier import path for observation.mcp. Both names give one module."""

import sys

from .observation import mcp as _module

sys.modules[__name__] = _module
