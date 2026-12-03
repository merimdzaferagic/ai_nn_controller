# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Contract tests for file-backed secrets and safe framework output."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRAMEWORK_PACKAGE = ROOT / "controller_components" / "ai_nn_controller"
framework_namespace = types.ModuleType("ai_nn_controller")
framework_namespace.__path__ = [str(FRAMEWORK_PACKAGE)]
sys.modules.setdefault("ai_nn_controller", framework_namespace)

from ai_nn_controller.observability import structured_log
from ai_nn_controller.plugin_framework import Secret, format_http_error


def test_secret_redacts_normal_string_and_repr_access():
    secret = Secret("hunter2")
    assert secret.reveal() == "hunter2"
    assert str(secret) == "<redacted>"
    assert repr(secret) == "Secret(<redacted>)"


def test_secret_from_env_resolves_direct_file_and_optional_values(monkeypatch, tmp_path):
    monkeypatch.setenv("P3_DIRECT", "direct-value")
    secret_file = tmp_path / "secret"
    secret_file.write_text("file-value\n", encoding="utf-8")
    monkeypatch.setenv("P3_FILE_FILE", str(secret_file))
    assert Secret.from_env("P3_DIRECT").reveal() == "direct-value"
    assert Secret.from_env("P3_FILE").reveal() == "file-value"
    assert Secret.from_env("P3_OPTIONAL", required=False) is None


def test_secret_from_env_rejects_missing_conflicting_and_unreadable_values(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="P3_MISSING"):
        Secret.from_env("P3_MISSING")
    monkeypatch.setenv("P3_CONFLICT", "direct")
    monkeypatch.setenv("P3_CONFLICT_FILE", str(tmp_path / "secret"))
    with pytest.raises(ValueError, match="P3_CONFLICT_FILE"):
        Secret.from_env("P3_CONFLICT")
    monkeypatch.setenv("P3_UNREADABLE_FILE", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="P3_UNREADABLE"):
        Secret.from_env("P3_UNREADABLE")


def test_structured_log_redacts_exact_sensitive_keys_without_false_positives(capsys):
    secret = Secret("hunter2")
    structured_log(
        "secret_contract",
        direct_secret=secret,
        password="password-value",
        token_count=4,
        nested={"child_secret": secret, "api_key": "api-value", "safe": 1},
        items=[secret, {"authorization": "Bearer token", "safe": 2}],
    )
    record = json.loads(capsys.readouterr().out)
    rendered = json.dumps(record)
    assert "hunter2" not in rendered
    assert "password-value" not in rendered
    assert "api-value" not in rendered
    assert "Bearer token" not in rendered
    assert record["direct_secret"] == "<redacted>"
    assert record["nested"]["child_secret"] == "<redacted>"
    assert record["password"] == "<redacted>"
    assert record["nested"]["api_key"] == "<redacted>"
    assert record["token_count"] == 4
    assert record["items"][0] == "<redacted>"


def test_http_error_omits_authority_query_and_body():
    summary = format_http_error(
        400, "Bad Request", "http://internal.example:8080/tmf-api/models?access_token=token"
    )
    assert summary == "400 Bad Request (/tmf-api/models)"
