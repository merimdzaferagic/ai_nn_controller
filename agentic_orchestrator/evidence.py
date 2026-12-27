"""Earlier import path for observation.evidence. Both names give one module."""

import sys

from .observation import evidence as _module

sys.modules[__name__] = _module
