"""Real files and real mode bits: server-side secret files stay owner-only on POSIX."""
import os
import stat

import pytest

from cli.init_env import initialize
from services.notifications.contract import NotificationError
from tests.unit.test_notification_credential_file_safety import private_file, selected

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")


@pytest.mark.parametrize("kind", ["token", "smtp"])
@pytest.mark.parametrize("mode", [0o640, 0o620, 0o610, 0o604, 0o602, 0o601])
def test_credential_file_with_any_group_or_other_bit_is_rejected_unchanged(tmp_path, kind, mode):
    path = private_file(tmp_path)
    read = selected(tmp_path, kind, path)
    path.chmod(mode)
    with pytest.raises(NotificationError, match="^NOTIFICATION_CREDENTIAL_UNAVAILABLE$"):
        read()
    assert stat.S_IMODE(path.stat().st_mode) == mode, "the reader must not repair modes"
    path.chmod(0o600)
    assert read() == "synthetic_secret"


@pytest.mark.parametrize("mask", [0o000, 0o277])
def test_new_env_file_is_exactly_owner_read_write_under_any_umask(tmp_path, mask):
    destination = tmp_path / ".env"
    previous = os.umask(mask)
    try:
        assert initialize(destination)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
