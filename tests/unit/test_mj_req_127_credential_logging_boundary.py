"""Synthetic proof that application credential routes keep ordinary logs value-free."""

import logging
from unittest.mock import patch

import pytest

from services.credentials.vault import CredentialCipher


CANARY = "synthetic-mj127-provider-secret-4d707d"


@pytest.fixture
def credential_api():
    from tests.integration.test_provider_credentials_api import ProviderCredentialApiTests

    api = ProviderCredentialApiTests()
    api.setUp()
    try:
        yield api
    finally:
        api.tearDown()


def test_successful_save_and_readback_keep_secret_out_of_ordinary_logs(caplog, credential_api):
    with caplog.at_level(logging.INFO):
        saved = credential_api.client.put(
            "/profiles/fixture/provider-credentials/openai", json={"secret": CANARY},
        )
        readback = credential_api.client.get("/profiles/fixture/provider-credentials")

    assert saved.status_code == 200
    assert saved.json()["configured"] is True
    assert saved.json()["masked"] == "********"
    assert readback.status_code == 200
    assert readback.json()["credentials"][0]["masked"] == "********"
    assert CANARY not in caplog.text


def test_failed_credential_operation_is_sanitized_and_not_logged(caplog, credential_api):
    with caplog.at_level(logging.INFO):
        with patch.object(CredentialCipher, "encrypt", side_effect=RuntimeError(CANARY)):
            response = credential_api.client.put(
                "/profiles/fixture/provider-credentials/openai", json={"secret": CANARY},
            )

    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "CREDENTIAL_STORE_UNAVAILABLE"}}
    assert credential_api.store.provider_credentials("fixture") == []
    assert CANARY not in caplog.text
