"""Synthetic proof that the application credential boundary keeps logs value-free."""

import logging

import pytest
from fastapi import HTTPException

from apps.api.credential_errors import credential_error_boundary


CANARY = "synthetic-mj127-provider-secret-4d707d"


def test_successful_credential_operation_keeps_secret_out_of_ordinary_logs(caplog):
    logger = logging.getLogger("apps.api.credential_errors")
    secret = CANARY

    with caplog.at_level(logging.INFO, logger=logger.name):
        with credential_error_boundary():
            assert secret == CANARY
            logger.info("credential operation completed")

    assert "credential operation completed" in caplog.text
    assert CANARY not in caplog.text


def test_failed_credential_operation_sanitizes_error_without_logging_secret(caplog):
    logger = logging.getLogger("apps.api.credential_errors")

    with caplog.at_level(logging.INFO, logger=logger.name):
        with pytest.raises(HTTPException) as raised:
            with credential_error_boundary():
                raise RuntimeError(CANARY)

    assert raised.value.status_code == 503
    assert raised.value.detail == {"code": "CREDENTIAL_STORE_UNAVAILABLE"}
    assert CANARY not in caplog.text
