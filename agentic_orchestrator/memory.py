"""Earlier import path for retrieval.memory and its setup in runtime.composition."""

from .goal_lifecycle.goals import GoalBook, _identifier
from .goal_lifecycle.storage import FileStore, PersistentGoalBook
from .observation.evidence import LIMIT, MAX_AGE, _number
from .retrieval.memory import (
    MAX_BYTES, NAMESPACE, VERSION, Exact, Namespace, Query, Reference, Retrieval,
    _absolute, _check, _decode, _file, _object,
)
from .runtime.composition import _GOALS, _SOURCES, _local, _persistent, _snapshot, configure
