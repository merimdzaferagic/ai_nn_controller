# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Command line: ``python -m controller_dashboard``."""

from __future__ import annotations

import argparse
import signal
import sys
import threading

from .poller import Poller
from .server import DashboardServer
from .upstream import ControllerReader


def _port(text):
    value = int(text)
    if not 0 <= value <= 65535:
        raise ValueError
    return value


def main():
    parser = argparse.ArgumentParser(
        prog="python -m controller_dashboard",
        description="Read-only page showing a controller's apps, samples and stored command receipts. "
                    "It is available on this machine only.")
    parser.add_argument("--controller", default="http://127.0.0.1:8000", metavar="URL",
                        help="controller API address (default: %(default)s)")
    parser.add_argument("--port", type=_port, default=8090,
                        help="local port for the page (default: %(default)s, 0 picks a free one)")
    options = parser.parse_args()
    try:
        reader = ControllerReader(options.controller)
    except ValueError as error:
        parser.error(str(error))
    try:
        server = DashboardServer(Poller(reader), options.port)
    except OSError as error:
        print("Cannot use port %d: %s" % (options.port, error.strerror), file=sys.stderr)
        return 1
    done = threading.Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: done.set())
    server.start()
    print("Dashboard: http://127.0.0.1:%d  Controller: %s  Stop with Ctrl+C."
          % (server.port, reader.source), flush=True)
    while not done.wait(1):     # A plain wait() would ignore Ctrl+C on Windows.
        pass
    server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
