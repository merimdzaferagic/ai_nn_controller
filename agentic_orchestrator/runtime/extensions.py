"""Ways to do a stage that trusted code adds to those that come with the service.

A configuration can name them like the built-in ones. It can never name a module, a class or a
path, so a file alone brings no code.
"""

from dataclasses import dataclass, field, fields

from ..goal_lifecycle.goals import _identifier
from ..observation.metrics import _require


@dataclass(frozen=True, slots=True)
class Extensions:
    """Each mapping goes from a name to a function that receives the settings of its stage.

    memory returns a store with transaction(), read(query) and write(key, value, tags).
    twin returns a Twin, which answers questions with ask(question).
    skills returns a Shelf, for example a CatalogueShelf with approved Markdown packages.
    learning returns a Strategy, which turns outcomes into lessons and proposals.
    """

    memory: dict = field(default_factory=dict)
    twin: dict = field(default_factory=dict)
    skills: dict = field(default_factory=dict)
    learning: dict = field(default_factory=dict)

    def __post_init__(self):
        for role in fields(self):
            table = getattr(self, role.name)
            _require(type(table) is dict and all(callable(make) for make in table.values()), f"invalid {role.name}")
            for name in table:
                _identifier(name)
