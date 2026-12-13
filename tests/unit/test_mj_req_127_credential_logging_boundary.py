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
    from tests.integration.test_provider_credentials_api import ProviderCredentialApiTests

    api = ProviderCredentialApiTests()
    api.setUp()
    try:
        yield api
    finally:
        api.tearDown()


def test_successful_credential_save_is_persisted_and_absent_from_all_logs(caplog, credential_api):
    caplog.set_level(logging.DEBUG)
    caplog.clear()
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
