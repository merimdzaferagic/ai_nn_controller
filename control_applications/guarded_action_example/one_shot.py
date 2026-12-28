# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""A helper for apps that run approved actions. Copy it into your app and list your limits.

The app checks every action again, inside its own loop, before it queues a command. The
controller's validator, policy and arbitration then apply as they do for every command.
"""

import math
import re
import time

_ID = re.compile(r"[0-9a-f]{64}")
MAX_LIFETIME = 3600


class _Refused(Exception):
    pass


class OneShot:
    """Accepts an action ID once, before it expires and only with allowed values.

    nodes lists the nodes that it may act on. parameters gives each parameter either
    {"low", "high"} for a number or {"choices"} for a string. IDs are kept in memory until
    their action has expired. After a restart of the app only the guard's ledger is left.
    """

    def __init__(self, nodes, parameters, *, clock=time.time, capacity=1024):
        self._nodes, self._parameters = frozenset(nodes), dict(parameters)
        self._clock, self._capacity = clock, capacity
        self._seen = {}  # action: when it expires

    def run(self, arguments, queue):
        """Call queue(node_id, parameters) at most once. It returns the command's ID."""
        try:
            node_id, parameters = self._check(dict(arguments))
        except _Refused as exc:
            return {"status": "refused", "reason": str(exc)}
        return {"status": "queued", "command": queue(node_id, parameters)}

    def _check(self, arguments):
        action, node_id, expires_at = (arguments.pop(k, None)
                                       for k in ("action", "node_id", "expires_at"))
        now = self._clock()
        if type(action) is not str or not _ID.fullmatch(action):
            raise _Refused("no action ID")
        if not self._number(expires_at) or not now < expires_at <= now + MAX_LIFETIME:
            raise _Refused("expired or without a valid end")
        if type(node_id) is not int or node_id not in self._nodes:
            raise _Refused("node not allowed")
        if arguments.keys() != self._parameters.keys():
            raise _Refused("unexpected parameters")
        for name, allowed in self._parameters.items():
            value = arguments[name]
            if not (type(value) is str and value in allowed["choices"] if "choices" in allowed
                    else self._number(value) and allowed["low"] <= value <= allowed["high"]):
                raise _Refused(f"{name} not allowed")
        self._seen = {key: end for key, end in self._seen.items() if now < end}
        if action in self._seen:
            raise _Refused("repeated action")
        if len(self._seen) >= self._capacity:
            raise _Refused("too many actions")
        self._seen[action] = expires_at  # before queueing, so a failure cannot repeat it
        return node_id, arguments

    @staticmethod
    def _number(value):
        return type(value) in (int, float) and math.isfinite(value)
