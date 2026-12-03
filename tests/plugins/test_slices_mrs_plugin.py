# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

import importlib.util
import sys
import types
from contextlib import contextmanager
import json
from unittest.mock import MagicMock

import pytest


if importlib.util.find_spec("requests") is None:
    requests_stub = types.ModuleType("requests")

    class RequestException(Exception):
        pass

    class Session:
        def close(self):
            return None

    requests_stub.RequestException = RequestException
    requests_stub.Session = Session
    sys.modules["requests"] = requests_stub


from plugin_loader import load_plugin


def load_plugin_module():
    return load_plugin("slices_mrs_plugin", "SlicesMRS")


def clear_mrs_env(monkeypatch):
    for name in (
        "MRS_BASE_URL", "MRS_TOKEN_URL", "MRS_CLIENT_ID", "MRS_CLIENT_SECRET",
        "MRS_CLIENT_SECRET_FILE", "MRS_USERNAME", "MRS_PASSWORD", "MRS_PASSWORD_FILE",
        "MRS_UPLOAD_PATH", "MRS_VERIFY_SSL", "MRS_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_stage_metadata_overwrites_json_without_http_configuration(monkeypatch, tmp_path):
    boto3 = pytest.importorskip("boto3")

    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    plugin.disconnect()
    monkeypatch.setenv("AWS_ENDPOINT", "http://storage.test:9000")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "access")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    secret_file = tmp_path / "secret"
    secret_file.write_text("secret\n")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY_FILE", str(secret_file))
    factory = MagicMock()
    client = factory.return_value
    monkeypatch.setattr(boto3, "client", factory)

    for count in (1, 2):
        assert plugin.stage_metadata({"count": count}, object_name="sine-dataset.json") == {
            "bucket": "mrsmetadata", "object_name": "sine-dataset.json",
        }
    assert client.put_object.call_count == 2
    upload = client.put_object.call_args.kwargs
    assert upload["Bucket"] == "mrsmetadata"
    assert upload["Key"] == "sine-dataset.json"
    assert upload["ContentType"] == "application/json"
    assert json.loads(upload["Body"]) == {"count": 2}
    assert factory.call_args.kwargs["aws_secret_access_key"] == "secret"
    assert factory.call_args.kwargs["config"].retries["total_max_attempts"] == 3
    assert client.close.call_count == 2
    assert plugin._session is None


def test_staging_failures_are_sanitized_before_observation(monkeypatch):
    boto3 = pytest.importorskip("boto3")
    from botocore.exceptions import ClientError

    plugin = load_plugin_module().SlicesMRSPlugin
    monkeypatch.setenv("AWS_ENDPOINT", "http://private-host:9000")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "access")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    for name in ("AWS_ACCESS_KEY_ID_FILE", "AWS_SECRET_ACCESS_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    factory = MagicMock()
    factory.return_value.put_object.side_effect = ClientError({
        "Error": {"Code": "AccessDenied", "Message": "http://private-host?password=secret"},
        "ResponseMetadata": {"HTTPStatusCode": 403},
    }, "PutObject")
    monkeypatch.setattr(boto3, "client", factory)
    observed = []

    @contextmanager
    def observe(*args, **kwargs):
        try:
            yield
        except Exception as exc:
            observed.append(str(exc))
            raise

    monkeypatch.setattr(plugin.obs, "observe", observe)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        plugin.stage_metadata({}, object_name="sine-dataset.json")
    assert observed == [plugin.last_error()]
    assert "private-host" not in observed[0]
    assert "secret" not in observed[0]
    assert factory.return_value.close.call_count == 1


def test_http_connect_does_not_require_s3_configuration(monkeypatch):
    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    monkeypatch.delenv("AWS_ENDPOINT", raising=False)
    monkeypatch.setenv("MRS_BASE_URL", "https://mrs.test")
    monkeypatch.setenv("MRS_TOKEN_URL", "https://login.test/token")
    monkeypatch.setenv("MRS_CLIENT_ID", "mini-dmi")
    monkeypatch.setenv("MRS_CLIENT_SECRET", "secret")
    plugin.connect()
    plugin.disconnect()


def test_sdk_configuration_errors_do_not_expose_endpoint(monkeypatch):
    boto3 = pytest.importorskip("boto3")
    plugin = load_plugin_module().SlicesMRSPlugin
    monkeypatch.setenv("AWS_ENDPOINT", "private-host?token=secret")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "demo")
        monkeypatch.delenv(name + "_FILE", raising=False)
    monkeypatch.setattr(boto3, "client", MagicMock(side_effect=ValueError("Invalid endpoint: private-host?token=secret")))
    with pytest.raises(RuntimeError, match="Metadata staging failed: ValueError"):
        plugin.stage_metadata({}, object_name="sine-dataset.json")
    assert "private-host" not in plugin.last_error()


def test_connect_fails_fast_without_mrs_configuration(monkeypatch):
    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    monkeypatch.delenv("AWS_ENDPOINT", raising=False)
    plugin.disconnect()

    try:
        plugin.connect()
    except RuntimeError as exc:
        assert "MRS_BASE_URL" in str(exc)
        assert "MRS_TOKEN_URL" in str(exc)
        assert "MRS_CLIENT_SECRET" in str(exc)
    else:
        raise AssertionError("expected missing MRS environment to fail")


def test_staging_only_startup_does_not_require_oauth(monkeypatch):
    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    monkeypatch.setenv("AWS_ENDPOINT", "http://storage.test:9000")
    plugin.connect()
    assert plugin.is_healthy()
    assert plugin._session is None
    with pytest.raises(RuntimeError, match="MRS_BASE_URL"):
        plugin.publish_bytes("snapshot.csv", b"", {})


def test_publish_bytes_authenticates_and_uses_constrained_upload_route(monkeypatch):
    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    monkeypatch.setenv("MRS_BASE_URL", "https://mrs.test/")
    monkeypatch.setenv("MRS_TOKEN_URL", "https://login.test/token")
    monkeypatch.setenv("MRS_CLIENT_ID", "mini-dmi")
    monkeypatch.setenv("MRS_CLIENT_SECRET", "secret")
    plugin.disconnect()

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"access_token": "token"} if not calls["requests"] else "dataset-42"

    class Session:
        def post(self, url, **kwargs):
            calls["token"] = (url, kwargs)
            return Response()

        def request(self, method, url, **kwargs):
            calls["requests"].append((method, url, kwargs))
            return Response()

        def close(self):
            return None

    calls = {"token": None, "requests": []}
    plugin.connect()
    plugin._session = Session()

    result = plugin.publish_bytes("wind.csv", b"ts,value\n1,2\n", {"identifier": "wind"})

    assert result["digital_object_id"] == "dataset-42"
    assert result["filename"] == "wind.csv"
    assert result["raw"] == "dataset-42"
    assert calls["token"][0] == "https://login.test/token"
    method, url, kwargs = calls["requests"][0]
    assert (method, url) == ("POST", "https://mrs.test/v0.2/digital-objects/upload")
    assert kwargs["headers"]["Authorization"] == "Bearer token"
    assert kwargs["data"]["metadata"] == '{"identifier": "wind"}'


def test_password_grant_is_supported(monkeypatch):
    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    monkeypatch.setenv("MRS_BASE_URL", "https://mrs.test")
    monkeypatch.setenv("MRS_TOKEN_URL", "https://login.test/token")
    monkeypatch.setenv("MRS_CLIENT_ID", "swagger")
    monkeypatch.setenv("MRS_USERNAME", "alice")
    monkeypatch.setenv("MRS_PASSWORD", "pw")

    config = plugin._read_config()
    assert config["client_secret"] is None
    assert config["password"].reveal() == "pw"
    assert config["username"] == "alice"
    assert config["verify_ssl"] is True


def _configured_plugin(monkeypatch):
    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    monkeypatch.setenv("MRS_BASE_URL", "https://mrs.test")
    monkeypatch.setenv("MRS_TOKEN_URL", "https://login.test/token")
    monkeypatch.setenv("MRS_CLIENT_ID", "mini-dmi")
    monkeypatch.setenv("MRS_CLIENT_SECRET", "secret")
    plugin.disconnect()
    plugin.connect()
    return plugin


class _TokenResponse:
    def __init__(self, token, expires_in=60):
        self._token = token
        self._expires_in = expires_in

    def raise_for_status(self):
        return None

    def json(self):
        return {"access_token": self._token, "expires_in": self._expires_in}


def test_token_is_reused_until_it_expires_then_reminted(monkeypatch):
    """A cached token used to live forever, so publication died on expiry."""
    plugin = _configured_plugin(monkeypatch)
    module = load_plugin_module()

    tokens = iter(["first", "second"])
    minted = []

    class Session:
        def post(self, url, **kwargs):
            token = next(tokens)
            minted.append(token)
            return _TokenResponse(token, expires_in=60)

        def close(self):
            return None

    plugin._session = Session()

    now = {"t": 1000.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: now["t"])

    assert plugin._authenticate() == "first"
    # Well inside the lifetime: the cached token is reused.
    now["t"] += 10
    assert plugin._authenticate() == "first"
    assert minted == ["first"]

    # Past expires_in minus the refresh skew: a new token is minted.
    now["t"] += 60
    assert plugin._authenticate() == "second"
    assert minted == ["first", "second"]


def test_token_endpoint_without_expires_in_still_expires(monkeypatch):
    plugin = _configured_plugin(monkeypatch)
    module = load_plugin_module()

    minted = []

    class Session:
        def post(self, url, **kwargs):
            minted.append(len(minted))

            class Response:
                def raise_for_status(self):
                    return None

                def json(self):
                    return {"access_token": f"token-{len(minted)}"}

            return Response()

        def close(self):
            return None

    plugin._session = Session()
    now = {"t": 0.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: now["t"])

    assert plugin._authenticate() == "token-1"
    now["t"] += 100
    assert plugin._authenticate() == "token-1"
    now["t"] += 1000
    assert plugin._authenticate() == "token-2"


def test_failed_authentication_clears_the_cached_token(monkeypatch):
    plugin = _configured_plugin(monkeypatch)

    class Session:
        def post(self, url, **kwargs):
            raise module_requests.RequestException("token endpoint down")

        def close(self):
            return None

    import requests as module_requests

    plugin._session = Session()
    plugin._access_token = "stale"
    plugin._token_expires_at = 0.0

    try:
        plugin._authenticate()
    except RuntimeError as exc:
        assert "authentication failed" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")

    assert plugin._access_token is None


def test_http_failure_is_observed_and_stored_without_authority_or_query(monkeypatch):
    plugin = _configured_plugin(monkeypatch)
    import requests

    class Response:
        status_code = 503
        reason = "Unavailable"
        url = "https://mrs.internal.example/private/upload?token=secret"

        def raise_for_status(self):
            error = requests.RequestException("unsafe full URL")
            error.response = self
            raise error

    class Session:
        def request(self, *args, **kwargs):
            return Response()

        def close(self):
            return None

    outcomes = []

    @contextmanager
    def observe(operation, **fields):
        try:
            yield
        except Exception:
            outcomes.append((operation, "failure"))
            raise
        else:
            outcomes.append((operation, "success"))

    plugin._session = Session()
    plugin._access_token = "cached"
    plugin._token_expires_at = float("inf")
    monkeypatch.setattr(plugin.obs, "observe", observe)

    try:
        plugin._request("GET", "/private/upload?token=secret")
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected HTTP failure")

    assert outcomes == [("mrs.request", "failure")]
    assert plugin.last_error() == "MRS GET failed: 503 Unavailable (/private/upload)"
    assert "mrs.internal.example" not in plugin.last_error()
    assert "secret" not in plugin.last_error()


def test_auth_http_failure_is_observed_and_sanitized(monkeypatch):
    plugin = _configured_plugin(monkeypatch)
    import requests

    class Response:
        status_code = 401
        reason = "Unauthorized"
        url = "https://identity.internal.example/token?client_secret=secret"

        def raise_for_status(self):
            error = requests.RequestException("unsafe full URL")
            error.response = self
            raise error

    class Session:
        def post(self, *args, **kwargs):
            return Response()

        def close(self):
            return None

    outcomes = []

    @contextmanager
    def observe(operation, **fields):
        try:
            yield
        except Exception:
            outcomes.append((operation, "failure"))
            raise

    plugin._session = Session()
    plugin._access_token = None
    monkeypatch.setattr(plugin.obs, "observe", observe)

    try:
        plugin._authenticate()
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected authentication failure")

    assert outcomes == [("mrs.authenticate", "failure")]
    assert plugin.last_error() == "MRS authentication failed: 401 Unauthorized (/token)"
    assert "identity.internal.example" not in plugin.last_error()
    assert "secret" not in plugin.last_error()


def test_publish_extracts_the_id_from_an_object_response():
    plugin = load_plugin_module().SlicesMRSPlugin

    assert plugin._digital_object_id("dataset-42") == "dataset-42"
    assert plugin._digital_object_id(7) == 7
    assert plugin._digital_object_id({"digitalObjectId": "do-1", "name": "x"}) == "do-1"
    assert plugin._digital_object_id({"id": 12}) == 12
    assert plugin._digital_object_id({"unexpected": "shape"}) is None


def test_status_reports_missing_required_configuration(monkeypatch):
    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    plugin.disconnect()

    status = plugin.status()
    assert status["state"] == "unhealthy"
    assert "MRS_BASE_URL" in status["detail"]


def test_secret_file_credentials_are_loaded(monkeypatch, tmp_path):
    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    secret_file = tmp_path / "mrs-secret"
    secret_file.write_text("file-secret\n", encoding="utf-8")
    monkeypatch.setenv("MRS_BASE_URL", "https://mrs.test")
    monkeypatch.setenv("MRS_TOKEN_URL", "https://login.test/token")
    monkeypatch.setenv("MRS_CLIENT_ID", "mini-dmi")
    monkeypatch.setenv("MRS_CLIENT_SECRET_FILE", str(secret_file))
    plugin.disconnect()
    plugin.connect()
    assert str(plugin._config["client_secret"]) == "<redacted>"
    assert plugin._config["client_secret"].reveal() == "file-secret"


def test_status_is_healthy_without_contacting_keycloak(monkeypatch):
    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    monkeypatch.setenv("MRS_BASE_URL", "https://mrs.test")
    monkeypatch.setenv("MRS_TOKEN_URL", "https://login.test/token")
    monkeypatch.setenv("MRS_CLIENT_ID", "mini-dmi")
    monkeypatch.setenv("MRS_CLIENT_SECRET", "secret")
    plugin.disconnect()

    class Session:
        def post(self, *args, **kwargs):
            raise AssertionError("status() must not mint a token")

        def close(self):
            return None

    plugin.connect()
    plugin._session = Session()

    assert plugin.status() == {"state": "healthy", "detail": None}
    assert plugin.is_healthy() is True


def test_bad_timeout_value_names_the_variable(monkeypatch):
    plugin = load_plugin_module().SlicesMRSPlugin
    clear_mrs_env(monkeypatch)
    monkeypatch.setenv("MRS_BASE_URL", "https://mrs.test")
    monkeypatch.setenv("MRS_TOKEN_URL", "https://login.test/token")
    monkeypatch.setenv("MRS_CLIENT_ID", "mini-dmi")
    monkeypatch.setenv("MRS_CLIENT_SECRET", "secret")
    monkeypatch.setenv("MRS_TIMEOUT_SECONDS", "thirty")

    try:
        plugin._read_config()
    except RuntimeError as exc:
        assert "MRS_TIMEOUT_SECONDS" in str(exc)
    else:
        raise AssertionError("expected a named error, not a bare ValueError")
