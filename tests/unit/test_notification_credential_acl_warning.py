"""Warn-only Windows DACL advisory for notification credential files (synthetic data).

No test changes an ACL: the Windows verdict is always patched.
"""
import logging
from unittest.mock import patch

import pytest

from services.documents import private_storage
from services.notifications import configuration as subject
from services.notifications import credential_acl
from tests.unit.test_notification_configuration import config_data, email_config_data

LOGGER = "services.notifications.credential_acl"


REAL_NATIVE_HANDLE = credential_acl._native_handle


@pytest.fixture(autouse=True)
def fresh_reports():
    """Never touch msvcrt: the CRT handle lookup is replaced by a sentinel on every platform."""
    credential_acl._REPORTED.clear()
    with patch.object(credential_acl, "_native_handle", return_value=object()):
        yield
    credential_acl._REPORTED.clear()


def private_file(tmp_path, name="credential", raw=b"synthetic_secret"):
    path = tmp_path / name
    path.write_bytes(raw)
    path.chmod(0o600)
    return path


def open_descriptor(path):
    import os

    return os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))


def test_non_windows_never_consults_the_dacl(tmp_path, caplog):
    path = private_file(tmp_path)
    descriptor = open_descriptor(path)
    try:
        with (
            patch.object(credential_acl, "_WINDOWS", False),
            patch.object(credential_acl, "file_handle_acl_verdict",
                         side_effect=AssertionError("DACL consulted off Windows")) as verdict,
            caplog.at_level(logging.WARNING, logger=LOGGER),
        ):
            credential_acl.warn_if_broad_windows_acl(descriptor, label="token file")
        assert verdict.call_count == 0
        assert not caplog.records
    finally:
        import os

        os.close(descriptor)


@pytest.mark.parametrize("verdict", ["private", "unknown"])
def test_private_or_unknown_verdict_is_silent(tmp_path, caplog, verdict):
    path = private_file(tmp_path)
    descriptor = open_descriptor(path)
    try:
        with (
            patch.object(credential_acl, "_WINDOWS", True),
            patch.object(credential_acl, "file_handle_acl_verdict", return_value=verdict),
            caplog.at_level(logging.WARNING, logger=LOGGER),
        ):
            credential_acl.warn_if_broad_windows_acl(descriptor, label="token file")
        assert not caplog.records
    finally:
        import os

        os.close(descriptor)


def test_broad_verdict_warns_once_without_path_or_secret(tmp_path, caplog):
    path = private_file(tmp_path, raw=b"synthetic_secret")
    descriptor = open_descriptor(path)
    try:
        with (
            patch.object(credential_acl, "_WINDOWS", True),
            patch.object(credential_acl, "file_handle_acl_verdict", return_value="broad"),
            caplog.at_level(logging.WARNING, logger=LOGGER),
        ):
            credential_acl.warn_if_broad_windows_acl(descriptor, label="smtp password file")
            credential_acl.warn_if_broad_windows_acl(descriptor, label="smtp password file")
    finally:
        import os

        os.close(descriptor)
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "NOTIFICATION_CREDENTIAL_ACL_BROAD" in message
    assert "label=smtp password file" in message
    assert str(tmp_path) not in message and path.name not in message
    assert "synthetic_secret" not in message


def test_msvcrt_unavailable_is_swallowed_and_silent(tmp_path, caplog):
    path = private_file(tmp_path)
    descriptor = open_descriptor(path)
    try:
        with (
            patch.dict("sys.modules", {"msvcrt": None}),
            patch.object(credential_acl, "_native_handle", REAL_NATIVE_HANDLE),
            patch.object(credential_acl, "_WINDOWS", True),
            patch.object(credential_acl, "file_handle_acl_verdict",
                         side_effect=AssertionError("verdict reached without a handle")) as verdict,
            caplog.at_level(logging.DEBUG, logger=LOGGER),
        ):
            credential_acl.warn_if_broad_windows_acl(descriptor, label="token file")
        assert verdict.call_count == 0
        assert [r.levelno for r in caplog.records] == [logging.DEBUG]
        assert "NOTIFICATION_CREDENTIAL_ACL_UNCHECKED" in caplog.records[0].getMessage()
    finally:
        import os

        os.close(descriptor)


def test_unknown_verdict_logs_debug_not_warning(tmp_path, caplog):
    path = private_file(tmp_path)
    descriptor = open_descriptor(path)
    try:
        with (
            patch.object(credential_acl, "_WINDOWS", True),
            patch.object(credential_acl, "file_handle_acl_verdict", return_value="unknown"),
            caplog.at_level(logging.DEBUG, logger=LOGGER),
        ):
            credential_acl.warn_if_broad_windows_acl(descriptor, label="token file")
    finally:
        import os

        os.close(descriptor)
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]


def test_check_failure_is_swallowed(caplog):
    with (
        patch.object(credential_acl, "_WINDOWS", True),
        patch.object(credential_acl, "file_handle_acl_verdict", side_effect=RuntimeError("SYNTHETIC")),
        caplog.at_level(logging.WARNING, logger=LOGGER),
    ):
        credential_acl.warn_if_broad_windows_acl(-1, label="token file")
    assert not caplog.records


@pytest.mark.parametrize("kind", ["token", "smtp"])
def test_broad_acl_still_reads_the_credential_and_warns(tmp_path, caplog, kind):
    path = private_file(tmp_path)
    if kind == "token":
        config = subject.parse_config(config_data(tmp_path, token_file=str(path)))
        read = lambda: subject.read_token(config, environ={})
    else:
        config = subject.parse_config(email_config_data(
            tmp_path, smtp_password_env="", smtp_password_file=str(path)))
        read = lambda: subject.read_smtp_password(config, environ={})
    with (
        patch.object(credential_acl, "_WINDOWS", True),
        patch.object(credential_acl, "file_handle_acl_verdict", return_value="broad"),
        caplog.at_level(logging.WARNING, logger=LOGGER),
    ):
        assert read() == "synthetic_secret"
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1 and "NOTIFICATION_CREDENTIAL_ACL_BROAD" in messages[0]
    assert "synthetic_secret" not in messages[0] and str(tmp_path) not in messages[0]


def test_verdict_maps_policy_failure_to_broad_and_other_errors_to_unknown():
    with patch.object(private_storage, "_check_acl",
                      side_effect=private_storage.PrivateStorageError("SYNTHETIC")):
        assert private_storage.file_handle_acl_verdict(object()) == "broad"
    with patch.object(private_storage, "_check_acl", side_effect=OSError("SYNTHETIC")):
        assert private_storage.file_handle_acl_verdict(object()) == "unknown"
    with patch.object(private_storage, "_check_acl", return_value=None):
        assert private_storage.file_handle_acl_verdict(object()) == "private"
