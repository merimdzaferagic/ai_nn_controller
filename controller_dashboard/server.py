# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""The local page. Loopback only, GET and HEAD only."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from urllib.parse import parse_qs, urlsplit

STATIC = Path(__file__).with_name("static")
FILES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/app.js": ("app.js", "text/javascript; charset=utf-8"),
         "/style.css": ("style.css", "text/css; charset=utf-8")}
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin", "Connection": "close"}


class _Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version, sys_version = "controller-dashboard", ""

    def do_GET(self):
        try:
            host = urlsplit("//" + self.headers.get("Host", "")).hostname
            url = urlsplit(self.path)
        except ValueError:
            return self._send(400, b"Bad request\n")
        # Another website can point its own name at 127.0.0.1, but cannot fake these headers.
        if host not in ("127.0.0.1", "localhost", "::1"):
            return self._send(403, b"Open this page through 127.0.0.1 or localhost\n")
        if url.path == "/api/snapshot" and not url.netloc:
            if self.headers.get("Sec-Fetch-Site", "none") not in ("same-origin", "none"):
                return self._send(403, b"Cross-site request refused\n")
            query = parse_qs(url.query)
            if "refresh" in query:
                self.server.poller.refresh()
            body = json.dumps(self.server.poller.snapshot(query.get("app", [None])[0])).encode()
            return self._send(200, body, "application/json")
        if url.path in FILES and not url.netloc:
            name, kind = FILES[url.path]
            return self._send(200, (STATIC / name).read_bytes(), kind)
        self._send(404, b"Not found\n")

    do_HEAD = do_GET

    def _refuse(self):
        self._send(405, b"This page is read-only\n", allow="GET, HEAD")

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse

    def _send(self, status, body, kind="text/plain; charset=utf-8", allow=None):
        self.send_response(status)
        for name, value in HEADERS.items():
            self.send_header(name, value)
        if allow:
            self.send_header("Allow", allow)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def log_message(self, *args):
        """Requests can contain app names, so nothing is logged."""


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        """A browser that closes early is not worth a traceback."""


class DashboardServer:
    def __init__(self, poller, port):
        self._poller = poller
        self._http = _Server(("127.0.0.1", port), _Handler)
        self._http.poller = poller
        self.address = self._http.server_address
        self.port = self.address[1]
        self._thread = None

    def start(self):
        self._poller.start()
        self._thread = threading.Thread(target=self._http.serve_forever, args=(0.1,), daemon=True)
        self._thread.start()

    def stop(self):
        if self._thread:
            self._http.shutdown()
            self._thread.join()
        self._http.server_close()
        self._poller.stop()
