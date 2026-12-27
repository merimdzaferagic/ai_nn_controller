"""Earlier import path for observation.inspection. Both names give one module."""

import sys

from .observation import inspection as _module

sys.modules[__name__] = _module
