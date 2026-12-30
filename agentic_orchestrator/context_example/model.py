"""A DUMMY model behind the Chat Completions interface. A fixed rule answers, nothing is learned.

It knows only what the message says. It asks once for what it could still learn, and then
suggests the middle of the allowed range if a skill calls something high.

python model.py [HOST PORT]
"""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import signal
import sys
import threading

LARGEST = 1 << 20
GRACE = 2    # seconds for an answer in progress. Docker waits 10 before it kills.
STOP = {signal.SIGINT, signal.SIGTERM}


def answer(network):
    """Return the advice for one view of the network."""
    items = {}
    for item in network["items"]:
        items.setdefault(item["kind"], []).append(item)
    seen, measured, skills, notes = (items.get(k, []) for k in ("evidence", "measurement", "skill", "guidance"))
    said = {"decision": "review", "cites": [i["id"] for i in (*seen, *notes)], "uncertainty": 0.4,
            "rationale": "DUMMY rule. Nothing calls for a change.", "observations": [], "skills": [],
            "draft": None, "plan": []}
    asked = any("unknown" in item for item in (*measured, *skills)) or notes
    known = {i["metric"] for i in seen}
    wanted = [i["id"] for i in measured if i.get("quantity") not in known]
    if not asked and (skills or wanted):
        return said | {"decision": "observe", "rationale": "DUMMY rule. More can be known.",
                       "observations": wanted, "skills": [i["id"] for i in skills]}
    high = "true" in json.dumps(notes)
    usable = [o for o in items.get("operation", []) if o["access"] == "operation" and o.get("inputs")]
    if not high or not usable:
        return said
    return said | {"decision": "plan", "cites": [*said["cites"], usable[0]["id"]],
                   "rationale": "DUMMY rule. The skill calls the gain high.",
                   "plan": [{"operation": usable[0]["id"], "purpose": "Move to the middle of the range",
                             "inputs": [_value(i) for i in usable[0]["inputs"]]}]}


def _value(given):
    if given["type"] == "number" and {"minimum", "maximum"} <= given.keys():
        return (given["minimum"] + given["maximum"]) / 2
    return None    # left to a person


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= LARGEST:
                raise ValueError
            message = json.loads(self.rfile.read(size))["messages"][-1]["content"]
            text = json.dumps(answer(json.loads(message)["network"]))
        except (KeyError, TypeError, ValueError, IndexError):
            self.send_error(400)
            return
        body = json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": text}}],
            "usage": {"prompt_tokens": len(message) // 4 + 1, "completion_tokens": len(text) // 4 + 1}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Do not log what is asked."""


class Server(HTTPServer):
    """Answers one request at a time until a signal to stop."""

    def run(self):
        # The first process of a container gets no signal that it does not ask for. Another thread
        # serves, because shutdown() waits for it, and a client that stalls could hold it forever.
        serving = threading.Thread(target=self.serve_forever, daemon=True)
        serving.start()
        signal.sigwait(STOP)
        threading.Thread(target=self.shutdown, daemon=True).start()
        serving.join(GRACE)
        self.server_close()


if __name__ == "__main__":
    signal.pthread_sigmask(signal.SIG_BLOCK, STOP)    # before the first thread, so that none is lost
    host, port = sys.argv[1:] or ("127.0.0.1", "8080")
    Server((host, int(port)), Handler).run()
