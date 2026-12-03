# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Secret-safe values and output helpers for framework integrations."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit


REDACTED = "<redacted>"
_SENSITIVE_KEYS = frozenset({
    "password", "passwd", "secret", "client_secret", "token", "access_token",
    "refresh_token", "api_key", "authorization", "cookie", "set_cookie",
})


class Secret:
    """A string value that is hidden by normal string and repr conversion."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = str(value)

    def reveal(self) -> str:
        """Return the plaintext value at the external-service boundary."""
        return self._value

    @classmethod
    def from_env(cls, name: str, *, required: bool = True):
        """Load ``NAME`` or ``NAME_FILE`` as a secret.

        ``required=False`` is for optional credentials such as an alternative
        client-secret authentication path.  Normal non-secret configuration
        should keep using :func:`os.getenv`.
        """
        if not name:
            raise ValueError("Secret environment variable name must not be empty")
        file_name = f"{name}_FILE"
        # Compose commonly forwards an intentionally blank optional variable.
        # Treat it as absent so a sibling ``*_FILE`` setting remains usable.
        value = os.environ.get(name) or None
        file_path = os.environ.get(file_name) or None
        if value is not None and file_path is not None:
            raise ValueError(f"Set only one of {name} or {file_name}")
        if file_path is not None:
            try:
                value = Path(file_path).read_text(encoding="utf-8")
            except OSError as exc:
                raise ValueError(f"Unable to read secret file for {name}") from exc
            value = value.removesuffix("\r\n").removesuffix("\n")
        if value is None:
            if required:
                raise ValueError(f"Required secret {name} is not set; set {name} or {file_name}")
            return None
        return cls(value)

    def __str__(self) -> str:
        return REDACTED

    def __repr__(self) -> str:
        return "Secret(<redacted>)"


def is_sensitive_key(key: object) -> bool:
    """Return whether a mapping key is a conventional credential field."""
    normalized = str(key).strip().lower().replace("-", "_")
    return normalized in _SENSITIVE_KEYS


def redact_for_log(value):
    """Recursively sanitize values before they are emitted in structured logs."""
    if isinstance(value, Secret):
        return REDACTED
    if isinstance(value, Mapping):
        redacted = {}
        for key, item in value.items():
            if is_sensitive_key(key):
                redacted[key] = REDACTED
            else:
                redacted[key] = redact_for_log(item)
        return redacted
    if isinstance(value, list):
        return [redact_for_log(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_for_log(item) for item in value)
    return value


def format_http_error(status_code, reason, url) -> str:
    """Format a concise HTTP failure without response bodies or URL authority."""
    path = urlsplit(str(url)).path or "/"
    return f"{status_code} {str(reason or '').strip()} ({path})"
