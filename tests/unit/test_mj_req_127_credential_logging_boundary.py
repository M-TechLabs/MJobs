"""Synthetic proof that application credential routes keep ordinary logs value-free."""

import logging
from unittest.mock import patch

import pytest

from services.credentials.vault import CredentialCipher

CANARY = "synthetic-mj127-provider-secret-4d707d"
HTTP_LOGGER = "httpx2"


def _request_messages(caplog):
    return [record.getMessage() for record in caplog.records if record.name == HTTP_LOGGER]


def _formatted_records(caplog):
    formatter = logging.Formatter()
    return "\n".join(formatter.format(record) for record in caplog.records)


def _assert_request_log(caplog, method, path, status):
    messages = _request_messages(caplog)
    expected = f'HTTP Request: {method} http://testserver{path} "HTTP/1.1 {status}"'
    assert expected in messages
    assert CANARY not in _formatted_records(caplog)


@pytest.fixture
def credential_api():
    from tests.integration.test_provider_credentials_api import (
        ProviderCredentialApiTests,
    )

    api = ProviderCredentialApiTests()
    api.setUp()
    try:
        yield api
    finally:
        api.tearDown()


def test_successful_credential_save_is_persisted_and_absent_from_all_logs(caplog, credential_api):
    from apps.api import main as api_main

    caplog.set_level(logging.DEBUG)
    caplog.clear()
    assert any(
        isinstance(existing, api_main._SuppressHttpAccessLog)
        for existing in logging.getLogger("uvicorn.access").filters
    )
    saved = credential_api.client.put(
        "/profiles/fixture/provider-credentials/openai", json={"secret": CANARY},
    )

    assert saved.status_code == 200
    assert saved.json()["configured"] is True
    assert saved.json()["masked"] == "********"
    assert len(credential_api.store.provider_credentials("fixture")) == 1
    _assert_request_log(
        caplog, "PUT", "/profiles/fixture/provider-credentials/openai", "200 OK",
    )


def test_failed_credential_operation_is_sanitized_and_not_logged(caplog, credential_api):
    caplog.set_level(logging.DEBUG)
    # Negative control: the all-record oracle detects a synthetic application-log leak.
    logging.getLogger("apps.api.credentials").error("synthetic app failure %s", CANARY)
    assert CANARY in _formatted_records(caplog)
    caplog.clear()
    with patch.object(CredentialCipher, "encrypt", side_effect=RuntimeError(CANARY)):
        response = credential_api.client.put(
            "/profiles/fixture/provider-credentials/openai", json={"secret": CANARY},
        )

    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "CREDENTIAL_STORE_UNAVAILABLE"}}
    assert credential_api.store.provider_credentials("fixture") == []
    _assert_request_log(
        caplog, "PUT", "/profiles/fixture/provider-credentials/openai", "503 Service Unavailable",
    )


def test_rotation_restart_probe_and_delete_keep_logs_value_free(caplog, credential_api):
    from fastapi.testclient import TestClient

    from apps.api.main import create_app
    from packages.persistence.store import Store

    api = credential_api
    path = "/profiles/fixture/provider-credentials/openai"
    rotated = CANARY + "-rotated"
    caplog.set_level(logging.DEBUG)
    responses = []
    for count, secret in enumerate((CANARY, rotated)):
        response = api.client.put(path, json={"secret": secret})
        responses.append(response)
        assert response.status_code == 200
        assert response.json()["rotation_count"] == count
        assert response.json()["masked"] == "********"

    api.client.close()
    api.store.engine.dispose()
    api.store = Store(f"sqlite:///{api.database.as_posix()}")
    api.client = TestClient(create_app(
        api.store, "http://127.0.0.1:8090", api.root,
        "redis://127.0.0.1:1/0", operation_mode="PERSONAL"))
    with patch("services.credentials.connection.test_provider_connection",
               return_value={"status": "CONNECTED", "code": None}) as probe:
        tested = api.client.post(path + "/test")
    responses.append(tested)
    assert tested.status_code == 200
    assert tested.json()["status"] == "CONNECTED"
    assert probe.call_count == 1
    assert probe.call_args.args == ("openai", rotated)

    deleted = api.client.delete(path)
    responses.append(deleted)
    assert deleted.status_code == 200
    assert api.client.get("/profiles/fixture/provider-credentials").json()["credentials"] == []
    with patch("services.credentials.connection.test_provider_connection") as probe:
        missing = api.client.post(path + "/test")
    responses.append(missing)
    assert missing.status_code == 404
    probe.assert_not_called()
    for secret in (CANARY, rotated, api.key):
        assert secret not in _formatted_records(caplog)
        assert all(secret not in response.text for response in responses)
        assert secret.encode() not in api.database.read_bytes()
    _assert_request_log(caplog, "DELETE", path, "200 OK")


@pytest.mark.parametrize("operation,method", [
    ("save_provider_credential", "put"),
    ("delete_provider_credential", "delete"),
])
def test_failed_rotation_or_delete_preserves_saved_value_without_logging(
        caplog, credential_api, operation, method):
    api = credential_api
    path = "/profiles/fixture/provider-credentials/openai"
    caplog.set_level(logging.DEBUG)
    assert api.client.put(path, json={"secret": CANARY}).status_code == 200
    before = api.store.encrypted_provider_credential("fixture", "openai")
    with patch.object(api.store, operation, side_effect=RuntimeError(CANARY)):
        kwargs = {"json": {"secret": CANARY + "-replacement"}} if method == "put" else {}
        failed = getattr(api.client, method)(path, **kwargs)
    assert failed.status_code == 503
    assert failed.json() == {"detail": {"code": "CREDENTIAL_STORE_UNAVAILABLE"}}
    assert api.store.encrypted_provider_credential("fixture", "openai") == before
    assert api.store.provider_credentials("fixture")[0]["rotation_count"] == 0
    _assert_request_log(caplog, method.upper(), path, "503 Service Unavailable")
    assert api.key not in _formatted_records(caplog)


def test_failed_provider_diagnostic_keeps_upstream_error_out_of_response_and_logs(
        caplog, credential_api):
    api = credential_api
    path = "/profiles/fixture/provider-credentials/openai"
    caplog.set_level(logging.DEBUG)
    assert api.client.put(path, json={"secret": CANARY}).status_code == 200

    # The connection probe maps transport/provider failures to fixed codes. The
    # API must preserve that boundary and never surface an exception message.
    with patch("services.credentials.connection.test_provider_connection",
               return_value={"status": "FAILED", "code": "CREDENTIAL_PROVIDER_UNAVAILABLE"}) as probe:
        response = api.client.post(path + "/test")

    assert response.status_code == 200
    assert response.json()["status"] == "FAILED"
    assert response.json()["code"] == "CREDENTIAL_PROVIDER_UNAVAILABLE"
    assert probe.call_count == 1
    assert probe.call_args.args == ("openai", CANARY)
    assert CANARY not in response.text
    assert CANARY not in _formatted_records(caplog)
    _assert_request_log(caplog, "POST", path + "/test", "200 OK")


def test_provider_probe_http_logs_contain_no_synthetic_credential(caplog):
    import httpx

    from services.credentials.connection import test_provider_connection

    seen = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"data": []})

    def client_factory(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

    caplog.set_level(logging.DEBUG)
    caplog.clear()
    result = test_provider_connection("openai", CANARY, client_factory=client_factory)

    assert result == {"status": "CONNECTED", "code": None}
    assert seen == ["Bearer " + CANARY]
    assert any(record.name == "httpx" for record in caplog.records)
    assert CANARY not in _formatted_records(caplog)
