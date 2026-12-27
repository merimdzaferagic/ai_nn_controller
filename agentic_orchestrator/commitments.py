"""Earlier import path for coordination.commitments. Both names give one module."""

import sys

from .coordination import commitments as _module

sys.modules[__name__] = _module
