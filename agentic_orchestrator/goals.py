"""Earlier import path for goal_lifecycle.goals. Both names give one module."""

import sys

from .goal_lifecycle import goals as _module

sys.modules[__name__] = _module
