"""The command line of the image: name the file, check it, or ask a running service how it is.

    main.py [--config FILE]                start the service
    main.py [--config FILE] --check        show what this file would run, and start nothing
    main.py --status [PID]                 ask the service with this process ID, 1 in a container
    main.py --say [PID]                    send a request in plain words. Give your token on the first
                                           line of the standard input, and the words after it
"""

import argparse
import json
import socket
import sys

from ..config.legacy import CONFIG, chosen
from ..config.resolve import describe, load

ADDRESS = "\0agentic_orchestrator.inspection.%d"
WAIT = 5


def prepared(env):
    """Return the settings and the class that plans them. A ValueError says what is wrong, without values."""
    try:
        settings = load(chosen(env))
    except OSError:
        raise ValueError("the file cannot be read") from None
    from .experiment import Experiment
    return settings, Experiment


def refuse(why):
    print(f"Invalid configuration: {why}", file=sys.stderr)
    return 2


class Command:
    """One command line. env is what the service will read, with the file that was named."""

    def __init__(self, words, env):
        parser = argparse.ArgumentParser(prog="main.py", description="Agentic Orchestrator", allow_abbrev=False)
        parser.add_argument("--config", metavar="FILE", help=f"the configuration file, instead of {CONFIG}")
        only = parser.add_mutually_exclusive_group()
        only.add_argument("--check", action="store_true", help="show what the file would run, and start nothing")
        only.add_argument("--status", nargs="?", type=int, const=1, metavar="PID", help="ask a running service")
        only.add_argument("--say", nargs="?", type=int, const=1, metavar="PID", help="send words to a running service")
        self._asked = parser.parse_args(words)
        self.env = dict(env) | ({CONFIG: self._asked.config} if self._asked.config is not None else {})

    def run(self):
        """Return the exit code, or None if the service should start."""
        if self._asked.status is not None:
            return self._status(self._asked.status)
        if self._asked.say is not None:
            from ..goal_lifecycle.goal_client import main
            return main(["", str(self._asked.say)], sys.stdin, plain=True)
        return self._check() if self._asked.check else None

    def _check(self):
        if CONFIG not in self.env:
            return refuse(f"name a file with --config or {CONFIG}")
        try:
            settings, build = prepared(self.env)
            experiment = build(settings, env=self.env)
            experiment.verify()
        except ValueError as exc:    # these texts name settings, never values
            return refuse(exc)
        print(json.dumps({"valid": True, "enabled": settings.enabled, **experiment.plan(),
                          "settings": describe(settings)}, indent=2))
        return 0

    @staticmethod
    def _status(number):
        try:
            with socket.socket(socket.AF_UNIX) as line:
                line.settimeout(WAIT)
                line.connect(ADDRESS % number)
                found = b"".join(iter(lambda: line.recv(65536), b""))
            print(json.dumps(json.loads(found), indent=2))
        except (OSError, ValueError):
            print("No status. The service is not running, or the file does not say inspection: true", file=sys.stderr)
            return 1
        return 0
