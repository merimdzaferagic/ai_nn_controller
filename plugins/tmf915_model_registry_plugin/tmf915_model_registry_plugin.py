# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""
Tmf915ModelRegistryPlugin - AIC model-registry adapter for TMF915.

The plugin talks to the TMF915 AI Management API and lets AIC applications
drive an MLflow-backed model lifecycle through TMF915:

    MLflow logged model -> TMF915 AiModelSpecification -> AiModel deployment.
"""

from __future__ import annotations

import os
import json as _json
import threading
import time
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler
from urllib.request import build_opener
from urllib.parse import urljoin
from urllib.parse import urlparse
from urllib.parse import urlunparse
from urllib.parse import urlencode
from urllib.request import Request

from ai_nn_controller.plugin_framework import (
    ModelRegistryPlugin,
    Secret,
    aic_plugin,
    format_http_error,
)


class Tmf915Error(RuntimeError):
    """Raised when TMF915 or Keycloak returns an unexpected response."""


class _HttpResponse:
    def __init__(self, *, url: str, status_code: int, reason: str, content: bytes):
        self.url = url
        self.status_code = status_code
        self.reason = reason
        self.content = content
        self.text = content.decode("utf-8", errors="replace")

    def json(self):
        return _json.loads(self.text)


class _NoRedirect(HTTPRedirectHandler):
    """Surface redirects instead of following them.

    urlopen follows redirects by default and replays the original headers at
    the new location, which would hand the bearer token to whatever host the
    redirect names. TMF915 does not redirect in normal operation, so treating
    one as a response the caller can see is both safer and more informative.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HttpSession:
    """Tiny requests-like session backed by urllib for minimal dependencies."""

    def __init__(self):
        self._opener = build_opener(_NoRedirect)

    def request(self, method: str, url: str, **kwargs):
        headers = dict(kwargs.pop("headers", {}) or {})
        timeout = kwargs.pop("timeout", None)
        json_payload = kwargs.pop("json", None)
        data = kwargs.pop("data", None)
        params = kwargs.pop("params", None)
        if kwargs:
            raise TypeError(f"unsupported HTTP options: {', '.join(sorted(kwargs))}")

        if params:
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}{urlencode(params)}"

        body = None
        if json_payload is not None:
            body = _json.dumps(json_payload).encode("utf-8")
            headers.setdefault("Content-Type", "application/json;charset=utf-8")
        elif data is not None:
            body = urlencode(data).encode("utf-8") if isinstance(data, dict) else data

        request = Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return _HttpResponse(
                    url=url,
                    status_code=response.status,
                    reason=response.reason,
                    content=response.read(),
                )
        except HTTPError as exc:
            return _HttpResponse(
                url=url,
                status_code=exc.code,
                reason=exc.reason,
                content=exc.read(),
            )

    def close(self) -> None:
        return


@aic_plugin(name="Tmf915ModelRegistry", plugin_type="model_registry")
class Tmf915ModelRegistryPlugin(ModelRegistryPlugin):
    """TMF915 model lifecycle adapter using the TMF915 REST API."""

    _session: Any = None
    _base_url: str = ""
    _token_url: str = ""
    _client_id: str = ""
    _username: str = ""
    _password: Secret | None = None
    _token_host_header: str = ""
    _endpoint_host_override: str = ""
    _timeout_seconds: float = 10.0
    _docker_host: str = ""
    _token: str | None = None
    _token_expires_at: float = 0.0
    _last_error: str | None = None

    # One plugin class is shared by every app that requires it, and the demo
    # apps poll deployments from worker threads, so session setup and token
    # minting must not interleave.
    _lock = threading.RLock()

    @classmethod
    def connect(cls) -> None:
        with cls._lock:
            if cls._session is not None:
                return
            cls._connect_locked()

    @classmethod
    def _connect_locked(cls) -> None:
        required = ("TMF915_BASE_URL", "TMF915_TOKEN_URL", "TMF915_CLIENT_ID", "TMF915_USERNAME")
        missing = [name for name in required if not os.getenv(name, "").strip()]
        password = Secret.from_env("TMF915_PASSWORD", required=False)
        if password is None or not password.reveal():
            missing.append("TMF915_PASSWORD")
        if missing:
            message = "TMF915 configuration is incomplete; set " + ", ".join(missing)
            cls._last_error = message
            raise ValueError(message)
        cls._base_url = cls._env("TMF915_BASE_URL").rstrip("/")
        cls._token_url = cls._env("TMF915_TOKEN_URL")
        cls._client_id = cls._env("TMF915_CLIENT_ID")
        cls._username = cls._env("TMF915_USERNAME")
        cls._password = password
        cls._token_host_header = cls._env("TMF915_TOKEN_HOST_HEADER", "")
        cls._endpoint_host_override = cls._env("TMF915_ENDPOINT_HOST_OVERRIDE", "")
        cls._timeout_seconds = cls._env_float("TMF915_TIMEOUT_SECONDS", 10.0)
        cls._docker_host = cls._env("TMF915_DOCKER_HOST")

        cls._session = _HttpSession()
        cls._token = None
        cls._token_expires_at = 0.0
        cls._last_error = None

    @classmethod
    def disconnect(cls) -> None:
        with cls._lock:
            if cls._session is not None:
                cls._session.close()
            cls._session = None
            cls._token = None
            cls._token_expires_at = 0.0

    @classmethod
    def is_healthy(cls) -> bool:
        try:
            cls.health()
            return True
        except Exception as exc:
            cls._last_error = str(exc)
            return False

    @classmethod
    def health(cls) -> dict[str, Any]:
        """Return TMF915 health response."""
        cls._ensure_connection()
        response = cls._session.request(  # type: ignore[union-attr]
            "GET",
            cls._url("/tmf-api/health"),
            timeout=cls._timeout_seconds,
        )
        return cls._handle_response(response)

    @classmethod
    def last_error(cls) -> str | None:
        return cls._last_error

    @classmethod
    def load_model(cls, name: str, version: str | None = None):
        """ModelRegistryPlugin-compatible lookup of an AiModelSpecification."""
        return cls.find_specification(name=name, version=version)

    @classmethod
    def save_model(cls, name: str, model, metrics: dict | None = None) -> dict[str, Any]:
        """
        Create a TMF915 AiModelSpecification from a structured payload.

        This is only for direct TMF915 specification creation. MLflow users
        should log externally, then call :meth:`wait_for_specification` for the
        specification TMF915 creates from that metadata.
        """
        if not isinstance(model, dict):
            raise TypeError(
                "save_model only accepts a TMF915 AiModelSpecificationCreate dict; "
                "for MLflow, log the model externally and call wait_for_specification()"
            )

        payload = dict(model)
        payload.setdefault("name", name)
        if metrics:
            characteristics = list(payload.get("specCharacteristic") or [])
            for key, value in metrics.items():
                characteristics.append({
                    "name": f"metric_{key}",
                    "valueType": "string",
                    "value": str(value),
                })
            payload["specCharacteristic"] = characteristics
        return cls.create_specification(payload)

    @classmethod
    def create_specification(cls, payload: dict[str, Any]) -> dict[str, Any]:
        return cls._request("POST", "/tmf-api/AiM/v4/aiModelSpecification", json=payload)

    @classmethod
    def list_specifications(cls, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """Return one TMF915 specification page. Use find/wait helpers for catalog lookup."""
        if limit < 1 or offset < 0:
            raise ValueError("limit must be positive and offset must not be negative")
        specs = cls._request(
            "GET",
            "/tmf-api/AiM/v4/aiModelSpecification",
            params={"limit": limit, "offset": offset},
        )
        if not isinstance(specs, list):
            raise Tmf915Error(f"expected list from aiModelSpecification, got {type(specs).__name__}")
        return specs

    @classmethod
    def find_specification(
        cls,
        *,
        name: str,
        version: str | None = None,
        limit: int = 100,
        max_pages: int = 50,
    ) -> dict[str, Any] | None:
        if limit < 1:
            raise ValueError("limit must be positive")
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        matches: list[dict[str, Any]] = []
        offset = 0
        for page_number in range(max_pages):
            page = cls.list_specifications(limit=limit, offset=offset)
            matches.extend(
                spec for spec in page
                if spec.get("name") == name and (version is None or str(spec.get("version")) == str(version))
            )
            if len(page) < limit:
                break
            offset += len(page)
        else:
            # A server that ignores `offset` returns a full page forever. This
            # runs synchronously inside application code, so stop rather than
            # spin.
            raise Tmf915Error(
                f"TMF915 aiModelSpecification paging did not terminate within "
                f"{max_pages} pages of {limit}; the server may be ignoring "
                f"offset. Raise max_pages if the catalog is genuinely larger."
            )
        if not matches:
            return None
        return sorted(matches, key=lambda item: str(item.get("lastUpdate") or item.get("id") or ""))[-1]

    @classmethod
    def wait_for_specification(
        cls, *, name: str, version: str | None = None, timeout_seconds: float = 300.0, poll_seconds: float = 5.0
    ) -> dict[str, Any]:
        """Worker/background convenience. Do not call from process() or synchronous MCP handlers."""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() <= deadline:
            specification = cls.find_specification(name=name, version=version)
            if specification:
                return specification
            time.sleep(poll_seconds)
        raise TimeoutError(f"timed out waiting for TMF915 AiModelSpecification name={name!r}")

    @classmethod
    def create_model(cls, payload: dict[str, Any]) -> dict[str, Any]:
        """Advanced escape hatch for a fully structured TMF915 AiModel payload."""
        if not isinstance(payload, dict):
            raise TypeError("payload must be a TMF915 AiModelCreate dict")
        return cls._request("POST", "/tmf-api/AiM/v4/aiModel", json=payload)

    @classmethod
    def start_deployment(
        cls,
        *,
        specification_id: str,
        name: str | None = None,
        description: str | None = None,
        docker_host: str | None = None,
        platform: str | None = None,
        software: list[dict[str, Any]] | None = None,
        extra_characteristics: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Create a reserved TMF915 deployment and return immediately.

        ``platform`` and ``software`` describe the serving runtime. They
        default to MLflow on Docker, matching the TMF915 reference stack, and
        can be overridden per call or through ``TMF915_DEPLOY_PLATFORM``,
        ``TMF915_DEPLOY_SOFTWARE_ID``, ``TMF915_DEPLOY_SOFTWARE_NAME`` and
        ``TMF915_DEPLOY_SOFTWARE_VERSION``.
        """
        if not specification_id:
            raise ValueError("specification_id is required")

        configured_docker_host = docker_host or cls._configured_docker_host()
        if not configured_docker_host:
            raise ValueError("TMF915_DOCKER_HOST is required when starting a TMF915 deployment")

        # MLflow on Docker is the default because that is what the TMF915
        # reference stack runs, but it is not the only thing TMF915 can serve,
        # so the runtime descriptor is configurable rather than hardcoded.
        characteristics = [
            cls._characteristic("platform", platform or cls._env("TMF915_DEPLOY_PLATFORM", "mlflow")),
            cls._characteristic("dockerHost", configured_docker_host),
        ]
        characteristics.extend(extra_characteristics or [])

        payload: dict[str, Any] = {
            "state": "reserved",
            "aiModelSpecification": {"id": specification_id},
            "software": software or [{
                "id": cls._env("TMF915_DEPLOY_SOFTWARE_ID", "mlflow-runtime"),
                "name": cls._env("TMF915_DEPLOY_SOFTWARE_NAME", "MLflow"),
                "softwareVersion": cls._env("TMF915_DEPLOY_SOFTWARE_VERSION", "2.x"),
            }],
            "serviceCharacteristic": characteristics,
        }
        if name:
            payload["name"] = name
        if description:
            payload["description"] = description

        return cls.create_model(payload)

    @classmethod
    def deploy_model(cls, **kwargs) -> dict[str, Any]:
        """Compatibility alias for :meth:`start_deployment`; it never waits for an image build."""
        return cls.start_deployment(**kwargs)

    @classmethod
    def deploy_and_wait(cls, **kwargs) -> dict[str, Any]:
        """Advanced blocking convenience; run outside process() and synchronous agent/MCP handlers."""
        timeout_seconds = float(kwargs.pop("timeout_seconds", 300.0))
        poll_seconds = float(kwargs.pop("poll_seconds", 5.0))
        model = cls.start_deployment(**kwargs)
        return cls.wait_for_state(model["id"], timeout_seconds=timeout_seconds, poll_seconds=poll_seconds)

    @classmethod
    def get_model(cls, model_id: str) -> dict[str, Any]:
        if not model_id:
            raise ValueError("model_id is required")
        return cls._request("GET", f"/tmf-api/AiM/v4/aiModel/{model_id}")

    @classmethod
    def list_models(cls, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """Return one TMF915 model page.

        Paged like :meth:`list_specifications`; without an ``offset`` this
        silently returned only the first page.
        """
        if limit < 1 or offset < 0:
            raise ValueError("limit must be positive and offset must not be negative")
        models = cls._request(
            "GET",
            "/tmf-api/AiM/v4/aiModel",
            params={"limit": limit, "offset": offset},
        )
        if not isinstance(models, list):
            raise Tmf915Error(f"expected list from aiModel, got {type(models).__name__}")
        return models

    @classmethod
    def wait_for_state(
        cls,
        model_id: str,
        *,
        desired_state: str = "active",
        timeout_seconds: float = 300.0,
        poll_seconds: float = 5.0,
    ) -> dict[str, Any]:
        """Worker/background convenience; never call from process() or synchronous MCP handlers."""
        deadline = time.monotonic() + timeout_seconds
        desired = desired_state.lower()
        last_model: dict[str, Any] | None = None

        while time.monotonic() <= deadline:
            last_model = cls.get_model(model_id)
            state = str(last_model.get("state") or "").lower()
            if state == desired:
                return last_model
            if state in {"designed", "inactive", "terminated"} and state != desired:
                raise Tmf915Error(
                    f"model {model_id} reached terminal state {state!r} "
                    f"while waiting for {desired_state!r}"
                )
            time.sleep(poll_seconds)

        raise TimeoutError(
            f"timed out waiting for model {model_id} to reach {desired_state}; "
            f"last state={last_model.get('state') if last_model else 'unknown'}"
        )

    @classmethod
    def invoke_model(
        cls,
        model: dict[str, Any],
        payload: dict[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        """Invoke the serving endpoint named by a TMF915 model record.

        This is the safe form: the endpoint comes from the model TMF915
        returned, not from the caller. For an endpoint URL you hold yourself,
        see :meth:`invoke_endpoint`, which is an advanced API.
        """
        if isinstance(model, str):
            raise TypeError(
                "invoke_model takes a TMF915 model record; pass an endpoint URL "
                "to invoke_endpoint() instead, and read its warning first"
            )
        if not isinstance(model, dict):
            raise TypeError("model must be a TMF915 AiModel dict")
        cls._ensure_connection()
        endpoint = cls.endpoint_for(model)
        if not endpoint:
            raise ValueError("model endpoint is not available")
        return cls.invoke_endpoint(endpoint, payload, timeout_seconds=timeout_seconds)

    @classmethod
    def invoke_endpoint(
        cls,
        endpoint: str,
        payload: dict[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        """Advanced API: POST JSON to an arbitrary serving URL.

        Unsafe to expose. This POSTs wherever it is told from inside the
        controller's network, so binding it to an MCP tool, or passing it a
        URL derived from agent or user input, is a server-side request forgery
        primitive. Prefer :meth:`invoke_model`, and if you must accept a URL,
        validate it against an allow-list you control first.
        """
        cls._ensure_connection()
        if not isinstance(payload, dict):
            raise TypeError("payload must be a JSON object accepted by the model endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            raise ValueError("endpoint must be a non-empty URL")

        response = cls._session.request(  # type: ignore[union-attr]
            "POST",
            endpoint,
            json=payload,
            timeout=cls._timeout_seconds if timeout_seconds is None else float(timeout_seconds),
            headers={"Content-Type": "application/json"},
        )
        return cls._handle_response(response)

    @classmethod
    def retire_model(cls, model_id: str, *, destructive: bool = False, delete_record: bool = False) -> dict[str, Any]:
        """Destructively stop serving a model. TMF915 removes its image; cold redeploy is expected."""
        if not model_id:
            raise ValueError("model_id is required")
        if not destructive:
            raise ValueError(
                "retire_model is destructive: TMF915 removes the serving image and a cold redeploy is expected; "
                "call retire_model(..., destructive=True) to confirm"
            )
        model = cls._request("PATCH", f"/tmf-api/AiM/v4/aiModel/{model_id}", json={"state": "inactive"})
        if delete_record:
            cls._request("DELETE", f"/tmf-api/AiM/v4/aiModel/{model_id}", expected_empty=True)
            return {"id": model_id, "model": model, "deleted": True}
        return {"id": model_id, "model": model, "deleted": False}

    @classmethod
    def endpoint_for(cls, model: dict[str, Any]) -> str | None:
        cls._ensure_connection()
        characteristics = cls.characteristics(model)
        endpoint = characteristics.get("endpoint")
        if not endpoint or not cls._endpoint_host_override:
            return endpoint
        parsed = urlparse(endpoint)
        if parsed.hostname not in {"localhost", "127.0.0.1"}:
            return endpoint
        netloc = cls._endpoint_host_override
        if parsed.port and ":" not in netloc:
            netloc = f"{netloc}:{parsed.port}"
        return urlunparse(parsed._replace(netloc=netloc))

    @classmethod
    def characteristics(cls, entity: dict[str, Any], key: str = "serviceCharacteristic") -> dict[str, Any]:
        result: dict[str, Any] = {}
        for item in entity.get(key) or []:
            if isinstance(item, dict) and item.get("name"):
                result[str(item["name"])] = item.get("value")
        return result

    @classmethod
    def _request(
        cls,
        method: str,
        path: str,
        *,
        expected_empty: bool = False,
        **kwargs,
    ):
        cls._ensure_connection()
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault("Accept", "application/json;charset=utf-8")
        if kwargs.get("json") is not None:
            headers.setdefault("Content-Type", "application/json;charset=utf-8")

        url = cls._url(path)
        # GET/HEAD are the only methods safe to replay blindly. A retried POST
        # could create a second AiModel; a retried PATCH/DELETE could act on a
        # record the first attempt already changed.
        idempotent = method.upper() in {"GET", "HEAD"}
        attempts = max(1, cls._retry_attempts()) if idempotent else 1
        backoff = cls._retry_backoff_seconds()

        refreshed = False
        attempt = 0
        while True:
            headers["Authorization"] = f"Bearer {cls._access_token(force=refreshed)}"
            try:
                with cls.obs.observe(f"tmf915.{method.lower()}"):
                    response = cls._session.request(  # type: ignore[union-attr]
                        method,
                        url,
                        timeout=cls._timeout_seconds,
                        headers=headers,
                        **kwargs,
                    )
            except Exception as exc:
                # A timeout can occur after the server applied a write but
                # before its response arrived. Only replay safe read methods.
                attempt += 1
                if not idempotent or attempt >= attempts:
                    cls._last_error = (
                        f"TMF915 {method} failed: "
                        f"{format_http_error('network', type(exc).__name__, url)}"
                    )
                    raise Tmf915Error(cls._last_error) from exc
                cls._sleep_backoff(backoff, attempt)
                continue

            # A 401 on a token we believed valid means the server disagrees:
            # revoked session, restarted Keycloak, or clock skew. Mint a fresh
            # one and try once more. This is safe for any method, because a
            # rejected request was not applied.
            if response.status_code == 401 and not refreshed:
                refreshed = True
                continue

            if response.status_code >= 500 and idempotent:
                attempt += 1
                if attempt < attempts:
                    cls._sleep_backoff(backoff, attempt)
                    continue

            return cls._handle_response(response, expected_empty=expected_empty)

    @classmethod
    def _retry_attempts(cls) -> int:
        return cls._env_int("TMF915_RETRY_ATTEMPTS", 3)

    @classmethod
    def _retry_backoff_seconds(cls) -> float:
        return cls._env_float("TMF915_RETRY_BACKOFF_SECONDS", 0.5)

    @staticmethod
    def _sleep_backoff(backoff: float, attempt: int) -> None:
        if backoff > 0:
            time.sleep(backoff * attempt)

    @classmethod
    def _access_token(cls, *, force: bool = False) -> str:
        cls._ensure_connection()
        with cls._lock:
            return cls._mint_token_locked(force=force)

    @classmethod
    def _mint_token_locked(cls, *, force: bool = False) -> str:
        now = time.monotonic()
        if not force and cls._token and now < cls._token_expires_at - 30:
            return cls._token

        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if cls._token_host_header:
            headers["Host"] = cls._token_host_header

        with cls.obs.observe("tmf915.authenticate"):
            response = cls._session.request(  # type: ignore[union-attr]
                "POST",
                cls._token_url,
                data={
                    "grant_type": "password",
                    "client_id": cls._client_id,
                    "username": cls._username,
                    "password": cls._password.reveal(),
                },
                timeout=cls._timeout_seconds,
                headers=headers,
            )
        data = cls._handle_response(response)
        token = data.get("access_token")
        if not token:
            raise Tmf915Error("Keycloak token response did not include access_token")
        cls._token = token
        cls._token_expires_at = now + float(data.get("expires_in") or 300)
        return token

    @classmethod
    def _handle_response(cls, response, *, expected_empty: bool = False):
        if not 200 <= response.status_code < 300:
            cls._last_error = cls._error_summary(response)
            raise Tmf915Error(cls._last_error)
        if expected_empty or response.status_code == 204 or not response.content:
            cls._last_error = None
            return None
        try:
            result = response.json()
        except ValueError as exc:
            cls._last_error = format_http_error(
                response.status_code, "Invalid JSON response", response.url
            )
            raise Tmf915Error(cls._last_error) from exc
        cls._last_error = None
        return result

    @classmethod
    def _error_summary(cls, response) -> str:
        """Expose status, reason, and path only; never upstream response bodies."""
        return format_http_error(response.status_code, response.reason, response.url)

    @classmethod
    def _url(cls, path: str) -> str:
        return urljoin(cls._base_url + "/", path.lstrip("/"))

    @classmethod
    def _ensure_connection(cls) -> None:
        if cls._session is None:
            cls.connect()

    @classmethod
    def _configured_docker_host(cls) -> str:
        cls._ensure_connection()
        return cls._docker_host

    @staticmethod
    def _characteristic(name: str, value: Any, value_type: str = "string") -> dict[str, Any]:
        return {"name": name, "valueType": value_type, "value": value}

    @staticmethod
    def _env(name: str, default: str = "") -> str:
        return os.getenv(name, default)

    @staticmethod
    def _env_int(name: str, default: int) -> int:
        value = os.getenv(name)
        if value in (None, ""):
            return default
        try:
            return int(value)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer, got {value!r}") from exc

    @staticmethod
    def _env_float(name: str, default: float) -> float:
        value = os.getenv(name)
        if value in (None, ""):
            return default
        try:
            return float(value)
        except ValueError as exc:
            raise ValueError(f"{name} must be a number, got {value!r}") from exc
