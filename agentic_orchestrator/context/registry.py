"""Trusted registration for the replaceable parts of the network context."""

import time

from ..goal_lifecycle.goals import _identifier
from ..observation.metrics import _require
from ..observation.transport import _origin
from .discovery import ControllerDiscovery

MAX_SOURCES = 16


def controller_discovery(origins, tokens=()):
    """Return a factory limited to these origins and named token providers.

    Reviewed code chooses both. Configuration can only pick from the names given here.
    """
    allowed, tokens = tuple(origins), dict(tokens)
    for origin in allowed:
        _origin(origin)
    for name, provider in tokens.items():
        _identifier(name)
        _require(callable(provider), "invalid token provider")

    def make(options, clock=time.time):
        _require(type(options) is dict and options.get("origin") in allowed, "origin is not allowed")
        options, token = dict(options), None
        if "token" in options:
            token = tokens.get(options.pop("token"))
            _require(token, "unknown token")
        return ControllerDiscovery(options, clock, token=token)

    return make


class DiscoveryRegistry:
    """Kinds of discovery named by reviewed code. Configuration can only choose among them."""

    def __init__(self, factories=()):
        self._factories = {}
        for name, factory in dict(factories).items():
            _identifier(name)
            _require(callable(factory), "invalid kind of discovery")
            self._factories[name] = factory

    def configure(self, items, clock=time.time):
        """Return the sources described by a list of {type, options}."""
        _require(type(items) is list and len(items) <= MAX_SOURCES, "invalid discovery sources")
        built = []
        for item in items:
            _require(type(item) is dict and item.keys() == {"type", "options"}
                     and type(item["type"]) is str and item["type"] in self._factories,
                     "unknown kind of discovery")
            try:
                built.append(self._factories[item["type"]](item["options"], clock))
            except (AttributeError, KeyError, TypeError) as exc:
                raise ValueError("invalid discovery options") from exc
        _require(len({source.name for source in built}) == len(built), "repeated discovery source")
        return tuple(built)
