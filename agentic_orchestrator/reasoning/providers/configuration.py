"""Builds the external providers that one trusted file names. Nothing else can be reached."""

import re

from ...observation.metrics import _require, read_file
from ..reasoner import ProviderRegistry
from .chat_completions import ChatCompletions

VERSION = 1
MAX_PROVIDERS = 8
MAX_CREDENTIAL = 4096
TYPES = {"chat-completions": ChatCompletions}
_TOKEN = re.compile(r"[!-~]+")


def credential(path):
    """Return a reader for a secret file. It is read again for every request."""
    def read():
        token = read_file(path, MAX_CREDENTIAL).decode("ascii").strip()
        _require(_TOKEN.fullmatch(token), "invalid credential")
        return token

    read()  # refuse a missing or unsafe file at once
    return read


def configure(document, registry=None, types=TYPES):
    """Add the configured providers to a registry. The configuration cannot name code."""
    registry = ProviderRegistry() if registry is None else registry
    _require(type(document) is dict and document.keys() == {"version", "providers"}
             and type(document["version"]) is int and document["version"] == VERSION
             and type(document["providers"]) is list
             and 0 < len(document["providers"]) <= MAX_PROVIDERS, "invalid provider configuration")
    for entry in document["providers"]:
        try:
            options = dict(entry)
            name, kind = options.pop("name"), options.pop("type")
            path = options.pop("credential", None)
            provider = types[kind](**options, token=path and credential(path))
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid provider") from exc
        registry.register(name, lambda provider=provider: provider)
    return registry
