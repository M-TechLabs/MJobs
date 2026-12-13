"""Synthetic proof that application credential routes keep ordinary logs value-free."""

import logging
from unittest.mock import patch

import pytest

from services.credentials.vault import CredentialCipher


CANARY = "synthetic-mj127-provider-secret-4d707d"
HTTP_LOGGER = "httpx2"


def _request_messages(caplog):
    return [record.getMessage() for record in caplog.records if record.name == HTTP_LOGGER]


def _assert_request_log(caplog, method, path, status):
    messages = _request_messages(caplog)
    expected = f'HTTP Request: {method} http://testserver{path} "HTTP/1.1 {status}"'
    assert expected in messages
    assert all(CANARY not in message for message in messages)


@pytest.fixture
def credential_api():
    from tests.integration.test_provider_credentials_api import ProviderCredentialApiTests

    api = ProviderCredentialApiTests()
    api.setUp()
    try:
        yield api
    finally:
        api.tearDown()


def test_credential_readback_request_log_has_positive_control_and_no_secret(caplog, credential_api):
    ciphertext = CredentialCipher.from_key_material(credential_api.key).encrypt(
        "fixture", "openai", CANARY,
    )
    credential_api.store.save_provider_credential("fixture", "openai", ciphertext)

    caplog.set_level(logging.INFO, logger=HTTP_LOGGER)
    caplog.clear()
    readback = credential_api.client.get("/profiles/fixture/provider-credentials")

    assert readback.status_code == 200
    assert readback.json()["credentials"][0]["masked"] == "********"
    _assert_request_log(caplog, "GET", "/profiles/fixture/provider-credentials", "200 OK")


def test_failed_credential_operation_is_sanitized_and_not_logged(caplog, credential_api):
    caplog.set_level(logging.INFO, logger=HTTP_LOGGER)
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
