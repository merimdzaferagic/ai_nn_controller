# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""GET-only access to a fixed list of controller paths."""

from __future__ import annotations

import http.client
import json
import math
import time
from urllib.parse import quote, urlsplit

MAX_RECEIPTS = 50


class ReadError(Exception):
    """``kind`` is unreachable, refused, missing, http or invalid."""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def _finite(text):
    value = float(text)
    return value if math.isfinite(value) else text


class ControllerReader:
    def __init__(self, address, timeout=3.0, max_bytes=1 << 20):
        try:
            parts = urlsplit(address)
            port = parts.port
        except ValueError:
            raise ValueError("The controller address is not a valid URL") from None
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("The controller address must look like http://127.0.0.1:8000")
        if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
            raise ValueError("The controller address cannot contain credentials, a query or a fragment")
        if any(ord(char) <= 32 or ord(char) > 126 for char in address):
            raise ValueError("The controller address contains characters that are not allowed")
        self.source = address.rstrip("/")
        self._connection = (http.client.HTTPSConnection if parts.scheme == "https"
                            else http.client.HTTPConnection)
        self._host, self._port, self._prefix = parts.hostname, port, parts.path.rstrip("/")
        self._timeout, self._max_bytes = timeout, max_bytes

    def apps(self):
        return self._get("/apps")

    def metrics(self):
        return self._get("/metrics")

    def info(self, app):
        return self._get(self._app_path(app) + "/info")

    def measurements(self, app):
        return self._get(self._app_path(app) + "/measurements")

    def commands(self, app):
        return self._get(self._app_path(app) + "/commands?limit=%d" % MAX_RECEIPTS)

    @staticmethod
    def _app_path(app):
        try:
            encoded = quote(app, safe="")
        except UnicodeEncodeError:
            encoded = ""
        # A proxy may decode %2F and then resolve dot segments, so refuse those names.
        if not encoded or {".", ".."} & set(app.split("/")):
            raise ReadError("invalid", "App name cannot be used in a request")
        return "/apps/" + encoded

    def _get(self, path):
        connection = self._connection(self._host, self._port, timeout=self._timeout)
        deadline = time.monotonic() + self._timeout
        try:
            # http.client neither follows redirects nor reads proxy settings.
            connection.request("GET", self._prefix + path,
                               headers={"Accept": "application/json", "Connection": "close"})
            response = connection.getresponse()
            status = response.status
            body = self._body(response, deadline) if status == 200 else b""
        except (OSError, http.client.HTTPException) as error:
            reason = "Timed out" if isinstance(error, TimeoutError) else "Connection failed"
            raise ReadError("unreachable", reason) from None
        finally:
            connection.close()
        if status != 200:
            kind = {401: "refused", 403: "refused", 404: "missing", 405: "missing"}.get(status, "http")
            raise ReadError(kind, "HTTP %d" % status)
        try:
            return json.loads(body, parse_float=_finite, parse_constant=str)
        except (ValueError, RecursionError):
            raise ReadError("invalid", "The answer is not valid JSON") from None

    def _body(self, response, deadline):
        chunks, size = [], 0
        while True:
            chunk = response.read1(65536)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if size > self._max_bytes:
                raise ReadError("invalid", "The answer is too large")
            if time.monotonic() > deadline:
                raise TimeoutError
        if response.length:
            raise http.client.IncompleteRead(b"", response.length)
        return b"".join(chunks)
