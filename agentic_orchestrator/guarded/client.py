"""Send one request to the action guard in the same container.

Standard input holds the approval token on the first line and a JSON request after it, so
neither appears in a process list. Prints the reply. Exits 0 if it was accepted.
"""

import json
import socket
import sys

ADDRESS = "\0agentic_guard.%d"


def main(argv, stdin):
    try:
        token, _, request = stdin.read(65536).partition("\n")
        line = json.dumps({"version": 1, "token": token.strip(), "request": json.loads(request)})
        address = ADDRESS % (int(argv[1]) if len(argv) > 1 else 1)
    except (ValueError, RecursionError):
        print('{"error": "invalid", "ok": false}')
        return 1
    try:
        with socket.socket(socket.AF_UNIX) as link:
            link.settimeout(30)
            link.connect(address)
            link.sendall(line.encode() + b"\n")
            with link.makefile("rb") as stream:
                reply = json.loads(stream.readline())
    except (OSError, ValueError):
        # A run may have started. Ask with "show" before anything else.
        print('{"error": "unavailable", "ok": false}')
        return 1
    print(json.dumps(reply, sort_keys=True))
    return 0 if reply.get("ok") is True else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv, sys.stdin))
