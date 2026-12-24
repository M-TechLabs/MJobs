"""Windows notification credential ACL restriction fails closed and value-free."""
import logging
from unittest.mock import patch

import pytest

from services.documents import private_storage
from services.notifications import credential_acl

LOGGER = "services.notifications.credential_acl"


def test_non_windows_never_consults_the_windows_acl():
    with (
        patch.object(credential_acl, "_WINDOWS", False),
        patch.object(
            private_storage, "restrict_file_descriptor_to_current_user",
            side_effect=AssertionError("Windows ACL touched off Windows"),
        ) as restrict,
        patch.object(credential_acl._LOGGER, "warning") as warning,
    ):
        credential_acl.restrict_windows_credential_file(-1, label="token file")
    assert restrict.call_count == 0
    assert warning.call_count == 0


def test_success_passes_the_exact_descriptor_and_is_silent(caplog):
    with (
        patch.object(credential_acl, "_WINDOWS", True),
        patch.object(
            private_storage, "restrict_file_descriptor_to_current_user", return_value=None,
        ) as restrict,
        caplog.at_level(logging.DEBUG, logger=LOGGER),
    ):
        credential_acl.restrict_windows_credential_file(42, label="smtp password file")
    restrict.assert_called_once_with(42)
    assert not caplog.records


@pytest.mark.parametrize("label", ["token file", "smtp password file"])
def test_acl_failure_logs_only_fixed_role_and_raises_value_free(caplog, label):
    canary_path = "C:\\synthetic-private\\SYNTHETIC_TOKEN_FILE"
    canary_secret = "SYNTHETIC_SECRET_DO_NOT_LOG"
    with (
        patch.object(credential_acl, "_WINDOWS", True),
        patch.object(
            private_storage, "restrict_file_descriptor_to_current_user",
            side_effect=OSError(f"{canary_path} {canary_secret}"),
        ) as restrict,
        caplog.at_level(logging.WARNING, logger=LOGGER),
    ):
        with pytest.raises(credential_acl.CredentialFileACLError) as raised:
            credential_acl.restrict_windows_credential_file(7, label=label)
    restrict.assert_called_once_with(7)
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "NOTIFICATION_CREDENTIAL_ACL_FAILED" in message
    assert f"label={label}" in message
    diagnostic = message + " " + str(raised.value)
    for secret in (canary_path, canary_secret, "SYNTHETIC_TOKEN_FILE"):
        assert secret not in diagnostic


def test_acl_failure_message_is_a_stable_nonempty_code():
    with (
        patch.object(credential_acl, "_WINDOWS", True),
        patch.object(
            private_storage, "restrict_file_descriptor_to_current_user",
            side_effect=PermissionError("synthetic"),
        ),
    ):
        with pytest.raises(credential_acl.CredentialFileACLError) as raised:
            credential_acl.restrict_windows_credential_file(1, label="token file")
    assert str(raised.value).startswith("NOTIFICATION_CREDENTIAL_ACL_FAILED:")
    assert "current user account" in str(raised.value)
