"""Earlier import path for catalogue.skill_catalogue. Both names give one module."""

import sys

from .catalogue import skill_catalogue as _module

sys.modules[__name__] = _module
