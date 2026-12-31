"""Typed, immutable settings that are read from plain data.

Each field of a settings class says how its value is checked. An error names the place of a
setting and what it needs. It never repeats the value, because that could be a secret.
"""

from dataclasses import MISSING, dataclass, field, fields
import json
import math
import re

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MAX_ITEMS = 64
MAX_DATA = 1 << 16
_SECRET = "(set)"


class Invalid(ValueError):
    """One setting that cannot be used. The text is safe to print."""

    def __init__(self, where, message):
        super().__init__(f"{where or 'file'}: {message}")
        self.where = where


@dataclass(frozen=True, slots=True)
class Data:
    """Nested plain data for one module, which checks it itself. Kept as text, so nobody changes it."""

    text: str = "{}"

    @property
    def value(self):
        return json.loads(self.text)

    def __bool__(self):
        return self.text not in ("{}", "[]")


def option(check, default=MISSING, *, secret=False, key=False):
    """A field. A secret is hidden when the settings are shown. A key names an entry of a table."""
    return field(default=default, metadata={"check": check, "secret": secret, "key": key})


def build(cls, value, where=""):
    """Return an instance of the class from a mapping. Unknown and missing names are refused."""
    if type(value) is not dict:
        raise Invalid(where, "expected names with values")
    known, found = {f.name: f for f in fields(cls)}, {}
    for name, item in value.items():
        if name not in known:
            shown = name if type(name) is str and NAME.fullmatch(name) else "?"
            raise Invalid(join(where, shown), getattr(cls, "ELSEWHERE", {}).get(name, "unknown setting"))
        found[name] = known[name].metadata["check"](item, join(where, name))
    for name, f in known.items():
        if name not in found and f.default is MISSING:
            raise Invalid(join(where, name), "this setting is needed")
    try:
        return cls(**found)
    except Invalid as exc:    # a rule for several fields
        raise Invalid(join(where, exc.where), str(exc).partition(": ")[2]) from None


def join(where, name):
    return f"{where}.{name}" if where and name else where or name


def show(settings):
    """Return the settings as plain data without secrets and without the places of secrets."""
    if isinstance(settings, Data):
        return settings.value
    if isinstance(settings, tuple):
        entries = [show(item) for item in settings]
        key = next((f.name for item in settings if hasattr(item, "__dataclass_fields__")
                    for f in fields(item) if f.metadata["key"]), None)
        return {entry.pop(key): entry for entry in entries} if key else entries
    if not hasattr(settings, "__dataclass_fields__"):
        return settings
    return {f.name: _SECRET if f.metadata["secret"] and getattr(settings, f.name) is not None
            else show(getattr(settings, f.name)) for f in fields(settings)}


# Checks. Each one takes the value and its place, and returns the checked value.

def _refuse(condition, where, message):
    if condition:
        raise Invalid(where, message)


def flag(value, where):
    _refuse(type(value) is not bool, where, "expected true or false")
    return value


def one_of(*words):
    def check(value, where):
        _refuse(type(value) is not str or value not in words, where, f"expected one of {', '.join(words)}")
        return value
    return check


def exactly(number):
    def check(value, where):
        _refuse(type(value) is not int or value != number, where, f"expected {number}")
        return value
    return check


def count(least, most):
    def check(value, where):
        _refuse(type(value) is not int or not least <= value <= most, where,
                f"expected a whole number from {least} to {most}")
        return value
    return check


def number(least, most):
    def check(value, where):
        _refuse(type(value) not in (int, float) or not math.isfinite(value) or not least <= value <= most,
                where, f"expected a number from {least} to {most}")
        return value
    return check


def matching(pattern, what):
    pattern = re.compile(pattern) if type(pattern) is str else pattern

    def check(value, where):
        _refuse(type(value) is not str or not pattern.fullmatch(value), where, f"expected {what}")
        return value
    return check


def node(value, where):
    """A node may be written as a number. The rest of the service uses its text."""
    value = str(value) if type(value) is int else value
    return name(value, where)


def text(most):
    def check(value, where):
        _refuse(type(value) is not str or not value.strip() or len(value) > most, where,
                f"expected text of at most {most} characters")
        return value
    return check


def optional(check):
    return lambda value, where: None if value is None else check(value, where)


def part(cls):
    return lambda value, where: build(cls, value, where)


def items(check, *, unique=None, most=MAX_ITEMS):
    """A list. unique names the field that no two entries may share, or is "" for the entries."""
    def read(value, where):
        _refuse(type(value) is not list or len(value) > most, where, f"expected a list of at most {most} entries")
        found = tuple(check(item, f"{where}[{at}]") for at, item in enumerate(value))
        if unique is not None:
            keys = [getattr(item, unique) if unique else item for item in found]
            _refuse(len(set(keys)) != len(keys), where, "repeated entry")
        return found
    return read


def table(cls, most=MAX_ITEMS):
    """A mapping from names to entries. The name goes into the key field of the class."""
    key = next(f.name for f in fields(cls) if f.metadata["key"])

    def read(value, where):
        _refuse(type(value) is not dict or len(value) > most, where, f"expected at most {most} names with values")
        found = []
        for label, item in value.items():
            _refuse(not NAME.fullmatch(label), join(where, "?"), "expected a name")
            _refuse(type(item) is not dict or key in item, join(where, label), "expected names with values")
            found.append(build(cls, {**item, key: label}, join(where, label)))
        return tuple(found)
    return read


def data(kind):
    """Nested data of the given type, for a module that has its own checks."""
    def read(value, where):
        _refuse(type(value) is not kind, where, "expected " + ("a list" if kind is list else "names with values"))
        encoded = json.dumps(value, separators=(",", ":"))
        _refuse(len(encoded) > MAX_DATA, where, "too much data")
        return Data(encoded)
    return read


name = matching(NAME, "a name of letters, digits, dots, dashes and underscores")
path = matching(r"/[A-Za-z0-9._/-]{1,254}", "an absolute path")
