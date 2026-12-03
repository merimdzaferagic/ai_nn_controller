# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""SLICES MRS dataset-publication plugin.

The MRS upload API stores searchable metadata in its registry and the payload
in object storage. The plugin also stages dataset metadata in shared S3 storage
for downstream consumers; it never embeds lab URLs or credentials.

Required configuration:
    MRS_BASE_URL             MRS backend base URL, for example https://mrs.example
    MRS_TOKEN_URL            Keycloak token endpoint
    MRS_CLIENT_ID            OAuth client id
    MRS_CLIENT_SECRET        Client secret (machine-to-machine), or
    MRS_USERNAME/MRS_PASSWORD Password-grant credentials

Optional configuration:
    MRS_UPLOAD_PATH          default /v0.2/digital-objects/upload
    MRS_VERIFY_SSL           default true; set false only for a trusted dev CA
    MRS_TIMEOUT_SECONDS      default 30
"""

from __future__ import annotations

import io
import json
import os
import threading
import time
from contextlib import closing
from typing import Any, Mapping

import requests

from ai_nn_controller.plugin_framework import AicPlugin, Secret, aic_plugin, format_http_error


_FALSE_VALUES = {"0", "false", "no"}


def _env_flag(name: str, *, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in _FALSE_VALUES


def _env_seconds(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"{name} must be a number of seconds, got {raw!r}"
        ) from exc


# Refresh this many seconds before the token actually expires, so a request
# issued just under the wire does not arrive with a dead token.
_TOKEN_EXPIRY_SKEW_SECONDS = 30.0

# Used when the token endpoint omits expires_in.
_DEFAULT_TOKEN_LIFETIME_SECONDS = 300.0


@aic_plugin(name="SlicesMRS", plugin_type="dataset_registry")
class SlicesMRSPlugin(AicPlugin):
    """Publish curated files and metadata to a SLICES MRS deployment."""

    _session: requests.Session | None = None
    _config: dict[str, Any] = {}
    _access_token: str | None = None
    _token_expires_at: float = 0.0
    _last_error: str | None = None

    # Publication runs from an application worker thread while the control
    # loop may also touch the plugin, so session setup and token minting must
    # not interleave.
    _lock = threading.RLock()

    @classmethod
    def connect(cls) -> None:
        with cls._lock:
            if cls._session is not None:
                return
            # A staging-only application needs no MRS/OAuth settings. AWS
            # credentials remain lazily validated by stage_metadata().
            if not os.getenv("MRS_BASE_URL", "").strip() and os.getenv("AWS_ENDPOINT", "").strip():
                return
            cls._connect_locked()

    @classmethod
    def _connect_locked(cls) -> None:
        cls._config = cls._read_config()
        cls._session = requests.Session()
        cls._access_token = None
        cls._token_expires_at = 0.0
        cls._last_error = None

    @classmethod
    def disconnect(cls) -> None:
        with cls._lock:
            if cls._session is not None:
                cls._session.close()
            cls._session = None
            cls._config = {}
            cls._access_token = None
            cls._token_expires_at = 0.0

    @classmethod
    def status(cls) -> dict[str, Any]:
        """Report configuration health without minting a token."""
        try:
            cls.connect()
        except Exception as exc:
            cls._last_error = str(exc)
            return {"state": "unhealthy", "detail": cls._last_error}
        return {"state": "healthy", "detail": None}

    @classmethod
    def is_healthy(cls) -> bool:
        """True when HTTP publication or metadata staging is configured."""
        return cls.status()["state"] == "healthy"

    @classmethod
    def last_error(cls) -> str | None:
        """Return the latest configuration, authentication, or upload error."""
        return cls._last_error

    @classmethod
    def stage_metadata(
        cls, metadata: Mapping[str, Any], *, object_name: str, bucket: str = "mrsmetadata"
    ) -> dict[str, str]:
        """Replace a shared JSON description without registering it in MRS.

        S3 configuration is resolved here only. HTTP publication does not
        require AWS configuration, and staging does not require OAuth.
        """
        with cls.obs.observe("mrs.stage_metadata"):
            return cls._stage_metadata(metadata, object_name=object_name, bucket=bucket)

    @classmethod
    def _stage_metadata(cls, metadata, *, object_name, bucket):
        import boto3
        from botocore.config import Config
        from botocore.exceptions import ClientError

        request_started = False
        try:
            if not isinstance(metadata, Mapping):
                raise TypeError("metadata must be a mapping")
            if not object_name or not bucket:
                raise ValueError("bucket and object_name must be nonempty")
            endpoint = os.getenv("AWS_ENDPOINT", "").strip()
            if not endpoint:
                raise RuntimeError("AWS_ENDPOINT is required for metadata staging")
            access_key = Secret.from_env("AWS_ACCESS_KEY_ID")
            secret_key = Secret.from_env("AWS_SECRET_ACCESS_KEY")
            payload = json.dumps(dict(metadata), ensure_ascii=False, allow_nan=False).encode("utf-8")
            request_started = True
            with closing(boto3.client(
                "s3", endpoint_url=endpoint,
                aws_access_key_id=access_key.reveal(),
                aws_secret_access_key=secret_key.reveal(),
                region_name=os.getenv("AWS_DEFAULT_REGION", "eu-central-1"),
                config=Config(s3={"addressing_style": "path"},
                              connect_timeout=5, read_timeout=10,
                              retries={"mode": "standard", "total_max_attempts": 3}),
            )) as client:
                client.put_object(Bucket=bucket, Key=object_name, Body=payload,
                                  ContentType="application/json")
            cls._last_error = None
            return {"bucket": bucket, "object_name": object_name}
        except Exception as exc:
            # Never expose botocore's URL, request, or response body through
            # app status or the job record. Keep only its HTTP status/code.
            detail = type(exc).__name__
            if isinstance(exc, ClientError):
                status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                detail = f"HTTP {status}" if status else "S3 request rejected"
            elif not request_started and isinstance(exc, (ValueError, TypeError, RuntimeError)):
                detail = str(exc)
            cls._last_error = f"Metadata staging failed: {detail}"
            raise RuntimeError(cls._last_error) from None

    @classmethod
    def publish_file(
        cls,
        file_path: str,
        metadata: Mapping[str, Any],
        *,
        content_type: str = "text/csv",
    ) -> dict[str, Any]:
        """Publish a curated local file and its MRS dataset metadata."""
        with open(file_path, "rb") as payload:
            return cls._publish(payload, os.path.basename(file_path), metadata, content_type)

    @classmethod
    def publish_bytes(
        cls,
        filename: str,
        payload: bytes,
        metadata: Mapping[str, Any],
        *,
        content_type: str = "text/csv",
    ) -> dict[str, Any]:
        """Publish in-memory curated data without creating an intermediate file."""
        if not filename:
            raise ValueError("filename must be non-empty")
        return cls._publish(io.BytesIO(payload), filename, metadata, content_type)

    @classmethod
    def get_dataset(cls, digital_object_id: str | int) -> dict[str, Any]:
        """Get a dataset record when the MRS deployment exposes the v0.2 route."""
        cls._ensure_connection()
        response = cls._request("GET", f"/v0.2/digital-objects/{digital_object_id}")
        return response.json()

    @classmethod
    def _publish(cls, payload, filename: str, metadata: Mapping[str, Any], content_type: str) -> dict[str, Any]:
        if not isinstance(metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        cls._ensure_connection()
        response = cls._request(
            "POST",
            cls._config["upload_path"],
            files={"file": (filename, payload, content_type)},
            data={"metadata": json.dumps(dict(metadata))},
        )
        body = response.json()
        result = {
            "digital_object_id": cls._digital_object_id(body),
            "filename": filename,
            "raw": body,
        }
        cls._last_error = None
        return result

    @staticmethod
    def _digital_object_id(body: Any) -> Any:
        """Pull the identifier out of an upload response.

        MRS returns the bare id for the v0.2 upload route, but this used to
        hand back the whole decoded body under the name digital_object_id, so
        a caller storing it as an audit reference stored an arbitrary object.
        """
        if isinstance(body, (str, int)):
            return body
        if isinstance(body, Mapping):
            for key in ("digitalObjectId", "digital_object_id", "id", "identifier"):
                if key in body:
                    return body[key]
        return None

    @classmethod
    def _request(cls, method: str, path: str, **kwargs):
        url = f"{cls._config['base_url']}{path}"
        headers = dict(kwargs.pop("headers", {}))

        for attempt in (0, 1):
            token = cls._authenticate(force=attempt == 1)
            headers["Authorization"] = f"Bearer {token}"
            try:
                with cls.obs.observe("mrs.request", method=method):
                    response = cls._session.request(
                        method, url, headers=headers, verify=cls._config["verify_ssl"],
                        timeout=cls._config["timeout_seconds"], **kwargs,
                    )
                    response.raise_for_status()
                return response
            except requests.RequestException as exc:
                # A 401 despite a token we believed valid means the server
                # rejected it early — revoked, restarted IdP, or clock skew.
                # Mint a fresh one and retry once, but only if the whole body
                # can be resent: replaying a half-consumed upload stream would
                # publish a truncated file, which is worse than failing.
                if attempt == 0 and cls._is_unauthorized(exc) and cls._rewind_payloads(kwargs):
                    continue
                cls._last_error = (
                    f"MRS {method} failed: {cls._safe_request_error(exc, url)}"
                )
                raise RuntimeError(cls._last_error) from exc

    @staticmethod
    def _is_unauthorized(exc: Exception) -> bool:
        response = getattr(exc, "response", None)
        return getattr(response, "status_code", None) == 401

    @staticmethod
    def _safe_request_error(exc: Exception, url: str) -> str:
        """Summarize a failed request without exposing URL authorities or bodies."""
        response = getattr(exc, "response", None)
        if response is None:
            return format_http_error("network", type(exc).__name__, url)
        return format_http_error(
            getattr(response, "status_code", "HTTP"),
            getattr(response, "reason", type(exc).__name__),
            getattr(response, "url", None) or url,
        )

    @staticmethod
    def _rewind_payloads(kwargs: dict[str, Any]) -> bool:
        """Rewind seekable upload streams. Return False if any cannot rewind."""
        streams = []
        for value in (kwargs.get("files") or {}).values():
            streams.append(value[1] if isinstance(value, tuple) and len(value) > 1 else value)
        body = kwargs.get("data")
        if hasattr(body, "read"):
            streams.append(body)

        for stream in streams:
            if not hasattr(stream, "seek") or not getattr(stream, "seekable", lambda: False)():
                return False
        for stream in streams:
            stream.seek(0)
        return True

    @classmethod
    def _authenticate(cls, *, force: bool = False) -> str:
        """Return a valid access token, minting a new one when the old expires.

        Args:
            force: Ignore the cached token even if it still looks valid. Used
                after a 401, which means the server disagrees with our clock.
        """
        with cls._lock:
            return cls._mint_token_locked(force=force)

    @classmethod
    def _mint_token_locked(cls, *, force: bool = False) -> str:
        if not force and cls._access_token and time.monotonic() < cls._token_expires_at:
            return cls._access_token

        data = {"client_id": cls._config["client_id"]}
        if cls._config["client_secret"]:
            data.update(
                grant_type="client_credentials",
                client_secret=cls._config["client_secret"].reveal(),
            )
        else:
            data.update(
                grant_type="password", username=cls._config["username"],
                password=cls._config["password"].reveal(),
            )
        requested_at = time.monotonic()
        try:
            with cls.obs.observe("mrs.authenticate"):
                response = cls._session.post(
                    cls._config["token_url"], data=data, verify=cls._config["verify_ssl"],
                    timeout=cls._config["timeout_seconds"],
                )
                response.raise_for_status()
            body = response.json()
            cls._access_token = body["access_token"]
        except requests.RequestException as exc:
            cls._access_token = None
            cls._token_expires_at = 0.0
            cls._last_error = (
                "MRS authentication failed: "
                f"{cls._safe_request_error(exc, cls._config['token_url'])}"
            )
            raise RuntimeError(cls._last_error) from exc
        except (KeyError, ValueError) as exc:
            cls._access_token = None
            cls._token_expires_at = 0.0
            cls._last_error = "MRS authentication failed: invalid token response"
            raise RuntimeError(cls._last_error) from exc

        try:
            lifetime = float(body.get("expires_in") or _DEFAULT_TOKEN_LIFETIME_SECONDS)
        except (TypeError, ValueError):
            lifetime = _DEFAULT_TOKEN_LIFETIME_SECONDS
        cls._token_expires_at = requested_at + max(0.0, lifetime - _TOKEN_EXPIRY_SKEW_SECONDS)
        return cls._access_token

    @classmethod
    def _ensure_connection(cls) -> None:
        with cls._lock:
            if cls._session is None:
                cls._connect_locked()

    @staticmethod
    def _read_config() -> dict[str, Any]:
        def required(name: str) -> str:
            value = os.getenv(name, "").strip()
            if not value:
                missing.append(name)
            return value

        missing: list[str] = []
        client_secret = Secret.from_env("MRS_CLIENT_SECRET", required=False)
        password = Secret.from_env("MRS_PASSWORD", required=False)
        if client_secret is not None and not client_secret.reveal().strip():
            client_secret = None
        if password is not None and not password.reveal():
            password = None
        config = {
            "base_url": required("MRS_BASE_URL").rstrip("/"),
            "token_url": required("MRS_TOKEN_URL"),
            "client_id": required("MRS_CLIENT_ID"),
            "client_secret": client_secret,
            "username": os.getenv("MRS_USERNAME", "").strip(),
            "password": password,
            "upload_path": os.getenv("MRS_UPLOAD_PATH", "/v0.2/digital-objects/upload"),
            "verify_ssl": _env_flag("MRS_VERIFY_SSL", default=True),
            "timeout_seconds": _env_seconds("MRS_TIMEOUT_SECONDS", 30.0),
        }
        if not config["client_secret"] and not (config["username"] and config["password"]):
            missing.append("MRS_CLIENT_SECRET (or both MRS_USERNAME and MRS_PASSWORD)")
        if missing:
            raise RuntimeError("SLICES MRS configuration is incomplete: missing " + ", ".join(missing))
        return config
