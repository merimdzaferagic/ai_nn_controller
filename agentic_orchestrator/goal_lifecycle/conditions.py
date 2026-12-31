"""Limits of a goal that can be measured, for example "gain >= 45". Other words are not interpreted."""

from dataclasses import dataclass
import math
import operator
import re

_FORM = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]{0,63})\s*(>=|<=|>|<|=)\s*(-?[0-9]+(?:\.[0-9]+)?)\s*(\S{1,64})?\s*")
_HOW = {">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt, "=": operator.eq}


@dataclass(frozen=True, slots=True)
class Condition:
    metric: str
    how: str
    value: float


def conditions(constraints, units):
    """Return a Condition for every constraint, or None if one of them is not measurable, or there is none.

    units maps the known metrics to their units. A stated unit must be exactly that one.
    """
    found = []
    for words in constraints:
        match = _FORM.fullmatch(words)
        if not match or match[1] not in units or match[4] not in (None, units[match[1]]) or not math.isfinite(float(match[3])):
            return None
        found.append(Condition(match[1], match[2], float(match[3])))
    return tuple(found) or None


def met(found, values):
    """Say whether all of them hold. None means that a value is missing or is not a number."""
    if any(type(values.get(c.metric)) not in (int, float) for c in found):
        return None
    return all(_HOW[c.how](values[c.metric], c.value) for c in found)
