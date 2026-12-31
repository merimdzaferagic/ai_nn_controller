"""Reads secrets from where the settings point. The settings and the errors never hold one."""

import os
import re
import stat

from .fields import Invalid

MAX_SECRET = 4096
_SECRET = re.compile(r"[!-~]+")


def secret(where, *, file=None, variable=None, env=None):
    """Return a secret from a file or an environment variable, without surrounding space."""
    try:
        if file is None:
            found = (os.environ if env is None else env)[variable]
        else:
            handle = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with open(handle, "rb") as stream:
                mode = os.fstat(handle).st_mode
                if not stat.S_ISREG(mode) or mode & 0o022:
                    raise Invalid(where, "the secret needs a regular file that others cannot write to")
                found = stream.read(MAX_SECRET + 1).decode("ascii")
    except (KeyError, OSError, UnicodeDecodeError):
        raise Invalid(where, "the secret cannot be read") from None
    found = found.strip()
    if len(found) > MAX_SECRET or not _SECRET.fullmatch(found):
        raise Invalid(where, "the secret is empty or has unexpected characters")
    return found
