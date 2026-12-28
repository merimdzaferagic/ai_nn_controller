"""Send one operator request to the goal intake in the same container.

Standard input holds the token on the first line and a JSON request after it, so
neither appears in a process list. Prints the reply. Exits 0 if it was accepted.
"""

import json
import socket
import sys

ADDRESS = "\0agentic_orchestrator.goals.%d"
MAX_INPUT = 16384
MAX_REPLY = 1 << 20


def main(argv, stdin):
    try:
        raw = stdin.read(MAX_INPUT + 1)
        token, _, request = raw.partition("\n")
        if len(raw) > MAX_INPUT:
            raise ValueError
        line = json.dumps({"version": 1, "token": token.strip(), "request": json.loads(request)})
        address = ADDRESS % (int(argv[1]) if len(argv) > 1 else 1)
    except (ValueError, RecursionError):
        print('{"error": "invalid", "ok": false}')
        return 1
    try:
        with socket.socket(socket.AF_UNIX) as link:
            link.settimeout(15)
            link.connect(address)
            link.sendall(line.encode() + b"\n")
            with link.makefile("rb") as stream:
                reply = json.loads(stream.readline(MAX_REPLY))
    except (OSError, ValueError):
        print('{"error": "unavailable", "ok": false}')
        return 1
    print(json.dumps(reply, sort_keys=True))
    return 0 if reply.get("ok") is True else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv, sys.stdin))
