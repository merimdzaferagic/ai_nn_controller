"""Earlier import path for goal_lifecycle.storage. Both names give one module."""

import sys

from .goal_lifecycle import storage as _module

sys.modules[__name__] = _module
