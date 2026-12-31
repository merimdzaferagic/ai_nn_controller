"""Turns one file into the settings of the service: profile first, then what the file says."""

import os
import stat

from .fields import Invalid, build, show
from .model import PROFILES, VERSION, Settings
from .reader import MAX_BYTES, read

__all__ = "Invalid", "describe", "load", "settings"


def _merged(base, change):
    """Lay the second mapping over the first one. Lists and single values are replaced."""
    if type(base) is not dict or type(change) is not dict:
        return change
    return base | {key: _merged(base[key], value) if key in base else value for key, value in change.items()}


def settings(document):
    """Check a document and return its settings. The same document always gives the same result."""
    if type(document) is not dict:
        raise Invalid("", "expected names with values")
    if "version" not in document or type(document["version"]) is not int or document["version"] != VERSION:
        raise Invalid("version", f"expected {VERSION}")
    profile = document.get("profile", "none")
    base = PROFILES.get(profile, {}) if type(profile) is str else {}
    return build(Settings, _merged(base, document))


def load(path):
    """Read a trusted file. Others must not be able to write to it."""
    if not os.path.isabs(path):
        raise Invalid("", "expected an absolute path")
    handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(handle, "rb") as stream:
        mode = os.fstat(handle).st_mode
        if not stat.S_ISREG(mode) or mode & 0o022:
            raise Invalid("", "expected a regular file that others cannot write to")
        return settings(read(stream.read(MAX_BYTES + 1)))


def describe(found):
    """Return the settings in use as plain data. Secrets and their places are left out."""
    return show(found)
