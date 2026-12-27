"""Earlier import path for reasoning.scheduler. Both names give one module."""

import sys

from .reasoning import scheduler as _module

sys.modules[__name__] = _module
