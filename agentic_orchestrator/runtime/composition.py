"""Select goal and retrieval backends from trusted configuration."""

from ..goal_lifecycle.goals import GoalBook
from ..goal_lifecycle.storage import FileStore, PersistentGoalBook
from ..retrieval.memory import Exact, Namespace, Retrieval, _absolute, _decode, _file


def _local(records):
    return lambda: records


def _snapshot(records, path):
    if records:
        raise ValueError("conflicting sources")
    location = _absolute(path)
    return lambda: _file(location)


def _persistent(clock, assignments, directory):
    return PersistentGoalBook(clock, assignments, FileStore(_absolute(directory)))


_GOALS = {"memory": GoalBook, "file": _persistent}
_SOURCES = {"memory": _local, "file": _snapshot}


def configure(env, clock, assignments, records=()) -> tuple[GoalBook, Retrieval | None]:
    """Trusted setup only. Validate retrieval before opening any checkpoint."""
    directory = env.get("AGENTIC_ORCHESTRATOR_STORE")
    goal = env.get("AGENTIC_GOAL_BACKEND", "memory" if directory is None else "file")
    if goal not in _GOALS or (goal == "file") != (directory is not None):
        raise ValueError("invalid goal store configuration")

    raw = env.get("AGENTIC_MEMORY", '{"backend":"off"}')
    if len(raw) > 4096:
        raise ValueError("oversized configuration")
    options = _decode(raw)
    backend = options.pop("backend", "memory")
    memory = None
    if backend == "off":
        if options or records:
            raise ValueError("unexpected disabled settings")
    else:
        if type(backend) is not str or backend not in _SOURCES:
            raise ValueError("unknown source")
        try:
            space = Namespace(*(options.pop(k) for k in (
                "orchestrator", "environment_type", "environment_id")))
            read = _SOURCES[backend](records, **options)
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid source configuration") from exc
        memory = Exact(space, read, clock)

    args = () if directory is None else (directory,)
    return _GOALS[goal](clock, assignments, *args), memory
