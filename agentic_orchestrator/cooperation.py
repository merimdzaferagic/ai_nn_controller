"""Earlier import path for coordination.cooperation. Both names give one module."""

import sys

from .coordination import cooperation as _module

sys.modules[__name__] = _module
