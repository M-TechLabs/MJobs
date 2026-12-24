"""Stable private credential reads; only generated fixtures and synthetic POSIX metadata."""
import os
from pathlib import Path
import stat
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from services.notifications import configuration as subject
from services.notifications.contract import NotificationError
from tests.unit.test_notification_credential_file_safety import selected

SECRET = b"synthetic_secret"


def private_fixture(tmp_path):
    path = tmp_path / "generated.secret"
    path.write_bytes(SECRET)
    path.chmod(0o600)
    return path


def metadata(value, **changes):
    fields = {name: getattr(value, name) for name in (
        "st_mode", "st_nlink", "st_dev", "st_ino", "st_size", "st_uid", "st_mtime_ns", "st_ctime_ns")}
    fields["st_file_attributes"] = getattr(value, "st_file_attributes", 0)
    return SimpleNamespace(**{**fields, **changes})



@pytest.mark.parametrize("kind", ["token", "smtp"])
@pytest.mark.parametrize("mutation", ["same_size", "grow", "shrink", "hardlink"])
def test_same_inode_change_during_read_is_rejected_and_handle_closes(tmp_path, kind, mutation):
    path = private_fixture(tmp_path); original = path.stat()
    read = selected(tmp_path, kind, path)
    native_read, native_fstat = os.read, os.fstat
    descriptors = []
    def mutate(data):
        if mutation == "same_size":
            path.write_bytes(b"x" * len(data))
            os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns + 1000000000))
        elif mutation == "grow":
            path.write_bytes(data + b"_extra")
        elif mutation == "shrink":
            path.write_bytes(data[:-1])
        else:
            os.link(path, tmp_path / "generated-linked.secret")
        assert path.stat().st_ino == original.st_ino
    def wrapped(descriptor, count):
        descriptors.append(descriptor)
        data = native_read(descriptor, count)
        mutate(data)
        return data
    with patch.object(subject.os, "read", side_effect=wrapped):
        with pytest.raises(NotificationError, match=r"^NOTIFICATION_CREDENTIAL_UNAVAILABLE$"):
            read()
    assert len(descriptors) == 1
    with pytest.raises(OSError):
        native_fstat(descriptors[0])


@pytest.mark.parametrize("kind", ["token", "smtp"])
@pytest.mark.parametrize("field", ["st_mtime_ns", "st_ctime_ns"])
def test_post_read_timestamp_change_is_not_accepted(tmp_path, kind, field):
    path = private_fixture(tmp_path); read = selected(tmp_path, kind, path)
    native_fstat = os.fstat; descriptors = []
    # Windows re-reads handle metadata after the owner-only ACL restriction,
    # before the credential bytes are read; POSIX keeps its two fstat calls.
    before_read = 2 if os.name == "nt" else 1
    def changed(descriptor):
        current = native_fstat(descriptor); descriptors.append(descriptor)
        return current if len(descriptors) <= before_read else metadata(current, **{field: getattr(current, field) + 1})
    with patch.object(subject.os, "fstat", side_effect=changed):
        with pytest.raises(NotificationError, match=r"^NOTIFICATION_CREDENTIAL_UNAVAILABLE$"):
            read()
    assert len(descriptors) == before_read + 1
    with pytest.raises(OSError):
        native_fstat(descriptors[0])


@pytest.mark.parametrize("kind", ["token", "smtp"])
def test_short_read_cannot_pass_with_unchanged_metadata(tmp_path, kind):
    path = private_fixture(tmp_path); read = selected(tmp_path, kind, path)
    native_fstat = os.fstat; descriptors = []
    def short(descriptor, count):
        descriptors.append(descriptor)
        assert count == 4097
        return b"short"
    with patch.object(subject.os, "read", side_effect=short):
        with pytest.raises(NotificationError, match=r"^NOTIFICATION_CREDENTIAL_UNAVAILABLE$"):
            read()
    assert len(descriptors) == 1
    with pytest.raises(OSError):
        native_fstat(descriptors[0])


def synthetic_posix_read(read, *, stage=None, changes=None, mode=0o600):
    trusted = dict(st_mode=stat.S_IFREG | mode, st_nlink=1, st_dev=7, st_ino=9,
                   st_size=len(SECRET), st_uid=1000, st_file_attributes=0,
                   st_mtime_ns=10, st_ctime_ns=20)
    good = SimpleNamespace(**trusted)
    bad = SimpleNamespace(**{**trusted, **(changes or {})})
    calls = {"open": 0, "fstat": 0, "read": 0, "closed": 0}
    def opened(*_args):
        calls["open"] += 1
        return 12345
    def inspected(_fd):
        calls["fstat"] += 1
        return bad if (stage == "opened" and calls["fstat"] == 1) or (stage == "after" and calls["fstat"] == 2) else good
    def received(_fd, count):
        calls["read"] += 1
        assert count == 4097
        return SECRET
    def closed(_fd): calls["closed"] += 1
    # Fake only this module's OS metadata API. pathlib keeps the real host
    # platform and still validates the original absolute credential selector.
    api = SimpleNamespace(name="posix", environ={}, path=os.path,
        geteuid=lambda: 1000, lstat=lambda _path: bad if stage == "before" else good,
        open=opened, fstat=inspected, read=received, close=closed,
        **{name: getattr(os, name) for name in (
            "O_RDONLY", "O_BINARY", "O_NOFOLLOW", "O_NONBLOCK", "O_NOINHERIT")
           if hasattr(os, name)})
    result = error = None
    with patch.object(subject, "os", api):
        try:
            result = read()
        except NotificationError as exc:
            error = str(exc)
    return result, error, calls


@pytest.mark.parametrize("kind", ["token", "smtp"])
@pytest.mark.parametrize("stage", ["before", "opened", "after"])
@pytest.mark.parametrize("changes", [{"st_mode": stat.S_IFREG | 0o640},
    {"st_mode": stat.S_IFREG | 0o604}, {"st_uid": 1001}])
def test_posix_owner_and_private_mode_are_checked_at_each_boundary(tmp_path, kind, stage, changes):
    read = selected(tmp_path, kind, tmp_path / "synthetic-posix.secret")
    result, error, calls = synthetic_posix_read(read, stage=stage, changes=changes)
    assert result is None and error == "NOTIFICATION_CREDENTIAL_UNAVAILABLE"
    assert calls["open"] == (0 if stage == "before" else 1)
    assert calls["closed"] == calls["open"]
    assert calls["read"] == (1 if stage == "after" else 0)


@pytest.mark.parametrize("kind", ["token", "smtp"])
@pytest.mark.parametrize("mode", [0o400, 0o600])
def test_posix_owner_only_readable_file_remains_supported(tmp_path, kind, mode):
    read = selected(tmp_path, kind, tmp_path / "synthetic-posix.secret")
    result, error, calls = synthetic_posix_read(read, mode=mode)
    assert result == SECRET.decode("ascii") and error is None
    assert calls["open"] == calls["read"] == calls["closed"] == 1


@pytest.mark.skipif(os.name == "nt", reason="Actual POSIX owner/mode enforcement is unavailable on Windows; synthetic metadata cases execute separately")
def test_real_posix_private_mode_rejects_group_readable_generated_file(tmp_path):
    path = private_fixture(tmp_path); read = selected(tmp_path, "token", path)
    assert read() == SECRET.decode("ascii")
    path.chmod(0o640)
    with pytest.raises(NotificationError, match=r"^NOTIFICATION_CREDENTIAL_UNAVAILABLE$"):
        read()
