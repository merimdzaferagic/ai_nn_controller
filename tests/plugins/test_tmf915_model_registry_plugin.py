# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)



from plugin_loader import load_plugin


def load_plugin_module():
    return load_plugin("tmf915_model_registry_plugin", "Tmf915ModelRegistry")


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", reason="OK", url="http://test"):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text
        self.reason = reason
        self.url = url
        self.content = b"" if status_code == 204 else b"{}"

    def json(self):
        return self._json_data


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected request {method} {url}")
        return self.responses.pop(0)

    def close(self):
        self.closed = True


def configured_plugin(monkeypatch, responses):
    module = load_plugin_module()
    plugin = module.Tmf915ModelRegistryPlugin
    fake = FakeSession(responses)
    monkeypatch.setattr(module, "_HttpSession", lambda: fake)
    monkeypatch.setenv("TMF915_BASE_URL", "http://tmf.test")
    monkeypatch.setenv("TMF915_TOKEN_URL", "http://keycloak.test/token")
    monkeypatch.setenv("TMF915_CLIENT_ID", "client")
    monkeypatch.setenv("TMF915_USERNAME", "user")
    monkeypatch.setenv("TMF915_PASSWORD", "pass")
    monkeypatch.setenv("TMF915_DOCKER_HOST", "unix:///var/run/docker.sock")
    # Most tests are not about retry behaviour; opt them out so a 5xx surfaces
    # immediately and the fake session does not run out of responses.
    monkeypatch.setenv("TMF915_RETRY_ATTEMPTS", "1")
    monkeypatch.setenv("TMF915_RETRY_BACKOFF_SECONDS", "0")
    plugin.disconnect()
    return module, plugin, fake


def test_token_request_and_health(monkeypatch):
    _module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"ok": True}),
        ],
    )

    assert plugin.health() == {"ok": True}
    assert fake.calls == [("GET", "http://tmf.test/tmf-api/health", {"timeout": 10.0})]


def test_connect_fails_fast_without_required_environment(monkeypatch):
    module = load_plugin_module()
    plugin = module.Tmf915ModelRegistryPlugin
    for name in ("TMF915_BASE_URL", "TMF915_TOKEN_URL", "TMF915_CLIENT_ID", "TMF915_USERNAME", "TMF915_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    plugin.disconnect()
    try:
        plugin.connect()
    except ValueError as exc:
        assert "TMF915_BASE_URL" in str(exc)
    else:
        raise AssertionError("expected missing configuration failure")


def test_find_specification_pages_beyond_first_catalog_page(monkeypatch):
    _module, plugin, fake = configured_plugin(monkeypatch, [
        FakeResponse(json_data={"access_token": "token-1", "expires_in": 300}),
        FakeResponse(json_data=[{"id": "first", "name": "other"}]),
        FakeResponse(json_data=[{"id": "wanted", "name": "demo", "version": "2"}]),
        FakeResponse(json_data=[]),
    ])
    assert plugin.find_specification(name="demo", version="2", limit=1)["id"] == "wanted"
    assert fake.calls[2][2]["params"] == {"limit": 1, "offset": 1}


def test_list_and_find_specification_uses_authorization(monkeypatch):
    specs = [
        {"id": "old", "name": "demo", "version": "1", "lastUpdate": "2026-01-01"},
        {"id": "new", "name": "demo", "version": "1", "lastUpdate": "2026-01-02"},
        {"id": "other", "name": "other", "version": "1"},
    ]
    _module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "token-1", "expires_in": 300}),
            FakeResponse(json_data=specs),
        ],
    )

    found = plugin.find_specification(name="demo", version="1")

    assert found["id"] == "new"
    token_call = fake.calls[0]
    list_call = fake.calls[1]
    assert token_call[0] == "POST"
    assert token_call[1] == "http://keycloak.test/token"
    assert list_call[0] == "GET"
    assert list_call[1] == "http://tmf.test/tmf-api/AiM/v4/aiModelSpecification"
    assert list_call[2]["headers"]["Authorization"] == "Bearer token-1"
    assert list_call[2]["params"] == {"limit": 100, "offset": 0}


def test_deploy_model_payload(monkeypatch):
    _module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "token-1", "expires_in": 300}),
            FakeResponse(json_data={"id": "model-1", "state": "reserved"}),
        ],
    )

    result = plugin.deploy_model(specification_id="spec-1", name="demo-deploy")

    assert result == {"id": "model-1", "state": "reserved"}
    payload = fake.calls[1][2]["json"]
    assert payload["state"] == "reserved"
    assert payload["name"] == "demo-deploy"
    assert payload["aiModelSpecification"] == {"id": "spec-1"}
    characteristics = {item["name"]: item["value"] for item in payload["serviceCharacteristic"]}
    assert characteristics == {
        "platform": "mlflow",
        "dockerHost": "unix:///var/run/docker.sock",
    }


def test_retire_requires_explicit_destructive_confirmation(monkeypatch):
    _module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "token-1", "expires_in": 300}),
            FakeResponse(json_data={"id": "model-1", "state": "inactive"}),
            FakeResponse(status_code=204, json_data=None),
        ],
    )

    try:
        plugin.retire_model("model-1")
    except ValueError as exc:
        assert "destructive" in str(exc)
    else:
        raise AssertionError("expected destructive confirmation rejection")
    assert plugin.retire_model("model-1", destructive=True, delete_record=True)["deleted"] is True
    assert fake.calls[1][0] == "PATCH"
    assert fake.calls[1][2]["json"] == {"state": "inactive"}
    assert fake.calls[2][0] == "DELETE"


def test_http_error_sets_last_error(monkeypatch):
    module, plugin, _fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "token-1", "expires_in": 300}),
            FakeResponse(status_code=500, json_data={}, text="boom", reason="Server Error"),
        ],
    )

    try:
        plugin.list_models()
    except module.Tmf915Error as exc:
        assert "500 Server Error" in str(exc)
        assert "boom" not in str(exc)
    else:
        raise AssertionError("expected Tmf915Error")
    assert plugin.last_error() == "500 Server Error (/)"


def test_invoke_connects_on_first_call_and_uses_override_timeout(monkeypatch):
    _module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"predictions": [0.25]}),
        ],
    )

    result = plugin.invoke_endpoint(
        "http://endpoint.test/invocations",
        {"dataframe_split": {"columns": ["value_t"], "data": [[0.1]]}},
        timeout_seconds=2.5,
    )

    assert result == {"predictions": [0.25]}
    assert fake.calls[0][0] == "POST"
    assert fake.calls[0][2]["timeout"] == 2.5


def test_endpoint_for_connects_before_host_override(monkeypatch):
    _module, plugin, _fake = configured_plugin(monkeypatch, [])
    monkeypatch.setenv("TMF915_ENDPOINT_HOST_OVERRIDE", "host.docker.internal")
    plugin.disconnect()

    endpoint = plugin.endpoint_for({
        "serviceCharacteristic": [{"name": "endpoint", "value": "http://localhost:3000/invocations"}],
    })

    assert endpoint == "http://host.docker.internal:3000/invocations"


def test_wait_for_state_raises_on_terminal_failure(monkeypatch):
    module, plugin, _fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "token-1", "expires_in": 300}),
            FakeResponse(json_data={"id": "model-1", "state": "inactive"}),
        ],
    )

    try:
        plugin.wait_for_state("model-1", desired_state="active", poll_seconds=0)
    except module.Tmf915Error as exc:
        assert "terminal state 'inactive'" in str(exc)
    else:
        raise AssertionError("expected Tmf915Error")


def test_expired_token_is_refreshed_once_on_401(monkeypatch):
    """A 401 on a token we believed valid must not surface to the caller."""
    module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "stale", "expires_in": 300}),
            FakeResponse(status_code=401, json_data={}, text="expired", reason="Unauthorized"),
            FakeResponse(json_data={"access_token": "fresh", "expires_in": 300}),
            FakeResponse(json_data=[{"id": "m-1"}]),
        ],
    )

    assert plugin.list_models() == [{"id": "m-1"}]

    methods = [call[0] for call in fake.calls]
    assert methods == ["POST", "GET", "POST", "GET"], methods
    # The retried call carries the new token, not the rejected one.
    assert fake.calls[-1][2]["headers"]["Authorization"] == "Bearer fresh"


def test_a_second_401_is_reported_rather_than_looping(monkeypatch):
    module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "stale", "expires_in": 300}),
            FakeResponse(status_code=401, json_data={}, text="nope", reason="Unauthorized"),
            FakeResponse(json_data={"access_token": "fresh", "expires_in": 300}),
            FakeResponse(status_code=401, json_data={}, text="nope", reason="Unauthorized"),
        ],
    )

    try:
        plugin.list_models()
    except module.Tmf915Error as exc:
        assert "401" in str(exc)
    else:
        raise AssertionError("expected Tmf915Error after a second 401")


def test_reads_retry_on_server_error(monkeypatch):
    module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "token", "expires_in": 300}),
            FakeResponse(status_code=503, json_data={}, text="down", reason="Unavailable"),
            FakeResponse(json_data=[{"id": "m-1"}]),
        ],
    )
    monkeypatch.setenv("TMF915_RETRY_ATTEMPTS", "3")

    assert plugin.list_models() == [{"id": "m-1"}]
    assert [call[0] for call in fake.calls] == ["POST", "GET", "GET"]


def test_writes_are_not_retried_on_server_error(monkeypatch):
    """Replaying a POST could create a second AiModel."""
    module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "token", "expires_in": 300}),
            FakeResponse(status_code=503, json_data={}, text="down", reason="Unavailable"),
        ],
    )
    monkeypatch.setenv("TMF915_RETRY_ATTEMPTS", "3")

    try:
        plugin.create_specification({"name": "spec"})
    except module.Tmf915Error:
        pass
    else:
        raise AssertionError("expected Tmf915Error")

    assert [call[0] for call in fake.calls] == ["POST", "POST"], fake.calls


def test_writes_are_not_retried_after_transport_failure(monkeypatch):
    module, plugin, fake = configured_plugin(
        monkeypatch,
        [FakeResponse(json_data={"access_token": "token", "expires_in": 300})],
    )
    monkeypatch.setenv("TMF915_RETRY_ATTEMPTS", "3")

    original_request = fake.request

    def request(method, url, **kwargs):
        if method == "POST" and url != "http://keycloak.test/token":
            fake.calls.append((method, url, kwargs))
            raise TimeoutError("response timed out at http://tmf.internal/private")
        return original_request(method, url, **kwargs)

    fake.request = request

    try:
        plugin.create_specification({"name": "spec"})
    except module.Tmf915Error as exc:
        assert "network TimeoutError" in str(exc)
        assert "tmf.internal" not in str(exc)
    else:
        raise AssertionError("expected transport failure")

    assert [call[0] for call in fake.calls] == ["POST", "POST"]


def test_redirects_are_not_followed_with_the_bearer_token():
    """urlopen would replay the Authorization header at the new host."""
    module = load_plugin_module()
    handler = module._NoRedirect()

    assert handler.redirect_request(None, None, 302, "Found", {}, "http://elsewhere.test") is None


def test_redirect_response_is_rejected_even_when_empty_success_is_expected(monkeypatch):
    module, plugin, _fake = configured_plugin(monkeypatch, [])
    response = FakeResponse(
        status_code=302,
        reason="Found",
        url="http://tmf.internal/tmf-api/AiM/v4/aiModel/model-1",
    )

    try:
        plugin._handle_response(response, expected_empty=True)
    except module.Tmf915Error as exc:
        assert str(exc) == "302 Found (/tmf-api/AiM/v4/aiModel/model-1)"
    else:
        raise AssertionError("expected redirect rejection")


def test_malformed_json_sets_a_path_only_last_error(monkeypatch):
    module, plugin, _fake = configured_plugin(monkeypatch, [])
    response = FakeResponse(
        status_code=200,
        reason="OK",
        url="http://tmf.internal/private/models?token=secret",
    )

    def malformed_json():
        raise ValueError("body starts with private data")

    response.json = malformed_json

    try:
        plugin._handle_response(response)
    except module.Tmf915Error as exc:
        assert str(exc) == "200 Invalid JSON response (/private/models)"
    else:
        raise AssertionError("expected malformed JSON rejection")
    assert plugin.last_error() == "200 Invalid JSON response (/private/models)"
    assert "tmf.internal" not in plugin.last_error()
    assert "secret" not in plugin.last_error()


def test_invoke_model_refuses_a_bare_url(monkeypatch):
    """The raw-URL form is an SSRF primitive, so it needs its own named API."""
    _module, plugin, _fake = configured_plugin(monkeypatch, [])

    try:
        plugin.invoke_model("http://anywhere.test/invocations", {"x": 1})
    except TypeError as exc:
        assert "invoke_endpoint" in str(exc)
    else:
        raise AssertionError("expected invoke_model to reject a URL string")


def test_invoke_model_uses_the_endpoint_from_the_model_record(monkeypatch):
    _module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"predictions": [0.5]}),
        ],
    )

    model = {
        "id": "m-1",
        "serviceCharacteristic": [
            {"name": "endpoint", "value": "http://serving.test/invocations"},
        ],
    }

    assert plugin.invoke_model(model, {"dataframe_split": {}}) == {"predictions": [0.5]}
    assert fake.calls[0][1] == "http://serving.test/invocations"


def test_error_summary_drops_response_bodies_and_the_host(monkeypatch):
    """last_error() reaches operator status pages and MCP responses."""
    module, plugin, _fake = configured_plugin(monkeypatch, [])

    response = FakeResponse(
        status_code=400,
        text='{"error":"bad grant","password": "hunter2", "client_secret":"s3cr3t"}',
        reason="Bad Request",
        url="http://tmf-internal.lan:13082/tmf-api/AiM/v4/aiModel",
    )

    summary = plugin._error_summary(response)

    assert "hunter2" not in summary
    assert "s3cr3t" not in summary
    assert "<redacted>" not in summary
    # The path stays -- it is what tells you which call failed.
    assert "/tmf-api/AiM/v4/aiModel" in summary
    assert "tmf-internal.lan" not in summary
    assert "400 Bad Request" in summary


def test_error_summary_omits_a_long_body(monkeypatch):
    _module, plugin, _fake = configured_plugin(monkeypatch, [])
    response = FakeResponse(
        status_code=500, text="x" * 5000, reason="Server Error", url="http://t/p"
    )

    summary = plugin._error_summary(response)

    assert summary == "500 Server Error (/p)"


def test_password_file_is_loaded_as_a_secret(monkeypatch, tmp_path):
    _module, plugin, _fake = configured_plugin(monkeypatch, [])
    secret_file = tmp_path / "tmf-password"
    secret_file.write_text("pass\n", encoding="utf-8")
    monkeypatch.delenv("TMF915_PASSWORD")
    monkeypatch.setenv("TMF915_PASSWORD_FILE", str(secret_file))
    plugin.disconnect()
    plugin.connect()
    assert str(plugin._password) == "<redacted>"
    assert plugin._password.reveal() == "pass"


def test_deployment_runtime_descriptor_is_configurable(monkeypatch):
    module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "token", "expires_in": 300}),
            FakeResponse(json_data={"id": "m-1", "state": "reserved"}),
        ],
    )
    monkeypatch.setenv("TMF915_DEPLOY_PLATFORM", "kserve")
    monkeypatch.setenv("TMF915_DEPLOY_SOFTWARE_NAME", "KServe")
    monkeypatch.setenv("TMF915_DEPLOY_SOFTWARE_VERSION", "0.13")

    plugin.start_deployment(specification_id="spec-1")

    payload = fake.calls[-1][2]["json"]
    assert payload["software"][0]["name"] == "KServe"
    assert payload["software"][0]["softwareVersion"] == "0.13"
    characteristics = {c["name"]: c["value"] for c in payload["serviceCharacteristic"]}
    assert characteristics["platform"] == "kserve"


def test_deployment_defaults_to_mlflow(monkeypatch):
    module, plugin, fake = configured_plugin(
        monkeypatch,
        [
            FakeResponse(json_data={"access_token": "token", "expires_in": 300}),
            FakeResponse(json_data={"id": "m-1", "state": "reserved"}),
        ],
    )
    for name in ("TMF915_DEPLOY_PLATFORM", "TMF915_DEPLOY_SOFTWARE_NAME",
                 "TMF915_DEPLOY_SOFTWARE_VERSION", "TMF915_DEPLOY_SOFTWARE_ID"):
        monkeypatch.delenv(name, raising=False)

    plugin.start_deployment(specification_id="spec-1")

    payload = fake.calls[-1][2]["json"]
    assert payload["software"][0]["name"] == "MLflow"
    characteristics = {c["name"]: c["value"] for c in payload["serviceCharacteristic"]}
    assert characteristics["platform"] == "mlflow"
